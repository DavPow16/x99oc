"""Apply, revert and power changes. Every write to the hardware goes through here."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from statistics import median

from . import cpu, mailbox, power, powerlimit
from .errors import ApplyError, UnsupportedError, VerifyError
from .hw import Hardware
from .limits import Limits, VoltageRequest, check_ratios, merge_voltage
from .state import Paths, Stock, capture_stock, load_stock, locked

MPERF = 0xE7
APERF = 0xE8
SEMAPHORE_BIT = 1 << 63
CLOCK_TOLERANCE_MHZ = 50
CLOCK_SAMPLES = 3


@dataclass(frozen=True)
class Request:
    ratios: list[int] | None = None  # one all-core value or one per active-core count
    core: VoltageRequest | None = None
    cache: VoltageRequest | None = None
    power_limits: powerlimit.LimitRequest | None = None


def apply(
    hw: Hardware,
    req: Request,
    paths: Paths = Paths(),
    limits: Limits = Limits(),
    observe: Callable[[str], None] = lambda text: None,
) -> float | None:
    """Return the clock measured under load in MHz, or None if no ratios were requested.

    `observe` receives a description of the state under load, whether or not it passes.
    """
    with locked(paths):
        info = cpu.detect(hw)
        info.require_unlocked()
        stock = capture_stock(hw, info, paths)
        ratios, domains = _plan(hw, info, stock, req, limits)
        registers: dict[int, int] = {}
        if req.power_limits:
            if not powerlimit.supported(info):
                raise UnsupportedError("power limits can only be changed on Haswell-E")
            current = powerlimit.read_raw(hw)
            registers = powerlimit.merge(hw, current, req.power_limits, limits)
        step = "start"
        try:
            step = "mailbox"
            for domain, data in domains.items():
                _write_domain(hw, domain, data)
            step = "power limits"
            powerlimit.write(hw, registers)
            if ratios is None:
                return
            step = "turbo ratios"
            high = hw.read_msr(0, cpu.TURBO_RATIO_HIGH) if info.cores > 8 else 0
            low, high = cpu.pack_ratios(ratios, hw.read_msr(0, cpu.TURBO_RATIO), high)
            _write_ratios(hw, info, low, high)
            step = "semaphore"
            _signal(hw, info)
            step = "driver reload"
            before = power.snapshot(hw)
            power.reload_driver(hw, before.mode)
            power.restore(hw, before)
            step = "verify"
            return _verify(hw, info, ratios, before, observe)
        except BaseException as e:
            errors = _revert(hw, info, stock)
            if not isinstance(e, Exception):
                raise
            raise ApplyError(step, e, errors) from e


def revert(hw: Hardware, paths: Paths = Paths()) -> bool:
    """Restore the stock values. Return False if nothing was changed since boot."""
    with locked(paths):
        stock = load_stock(paths)
        if stock is None:
            return False
        errors = _revert(hw, cpu.detect(hw), stock)
        if errors:
            raise ApplyError("revert", UnsupportedError("could not restore stock"), errors)
        return True


def set_power(hw: Hardware, req: power.PowerRequest, paths: Paths = Paths()) -> None:
    """Works on locked CPUs too."""
    with locked(paths):
        power.validate(hw, req)
        capture_stock(hw, cpu.detect(hw), paths)
        before = power.snapshot(hw)
        try:
            power.change(hw, req)
        except BaseException as e:
            errors = _collect([("power settings", lambda: power.restore(hw, before))])
            if not isinstance(e, Exception):
                raise
            raise ApplyError("power settings", e, errors) from e


def measure_mhz(hw: Hardware, base_ratio: int, seconds: float = 1.0) -> dict[int, float]:
    """Busy clock per logical CPU, from APERF/MPERF."""
    start = {c: (hw.read_msr(c, MPERF), hw.read_msr(c, APERF)) for c in hw.cpus()}
    hw.sleep(seconds)
    result = {}
    for c, (m0, a0) in start.items():
        dm = (hw.read_msr(c, MPERF) - m0) % (1 << 64)
        da = (hw.read_msr(c, APERF) - a0) % (1 << 64)
        result[c] = base_ratio * 100 * da / dm if dm else 0.0
    return result


def _plan(hw, info, stock: Stock, req: Request, limits: Limits):
    """Validate the whole request before anything is changed."""
    ratios = None
    if req.ratios is not None:
        stock_max = max(cpu.unpack_ratios(stock.ratio_low, stock.ratio_high or 0, info.cores))
        ratios = check_ratios(req.ratios, info.cores, info.base_ratio, stock_max, limits)
    domains: dict[int, mailbox.DomainData] = {}
    voltage = {mailbox.CORE: req.core, mailbox.CACHE: req.cache}
    if stock.domains is None:
        if req.core or req.cache:
            raise UnsupportedError("the OC mailbox does not answer; voltage cannot be changed")
        return ratios, domains
    for domain, wanted in voltage.items():
        set_ratio = domain == mailbox.CORE and ratios is not None
        if not (wanted or set_ratio):
            continue
        data = mailbox.DomainData.decode(mailbox.transact(hw, mailbox.READ, domain))
        if wanted:
            data = merge_voltage(data, wanted, limits)
        if set_ratio:
            data = replace(data, max_ratio=max(ratios))
        domains[domain] = data
    return ratios, domains


def _write_domain(hw: Hardware, domain: int, data: mailbox.DomainData) -> None:
    raw = data.encode()
    mailbox.transact(hw, mailbox.WRITE, domain, raw)
    back = mailbox.transact(hw, mailbox.READ, domain)
    if back != raw:
        raise VerifyError(f"mailbox domain {domain} read back {back:#010x}, wrote {raw:#010x}")


def _write_ratios(hw: Hardware, info: cpu.CpuInfo, low: int, high: int) -> None:
    registers = [(cpu.TURBO_RATIO, low)]
    if info.cores > 8:
        registers.append((cpu.TURBO_RATIO_HIGH, high))
    for reg, value in registers:
        for c in hw.cpus():
            hw.write_msr(c, reg, value)
        if hw.read_msr(0, reg) != value:
            raise VerifyError(f"MSR {reg:#x} did not take the new value")


def _signal(hw: Hardware, info: cpu.CpuInfo) -> None:
    if info.semaphore is None:
        return
    value = hw.read_msr(0, info.semaphore) | SEMAPHORE_BIT
    for c in hw.cpus():
        hw.write_msr(c, info.semaphore, value)


def _verify(
    hw: Hardware, info: cpu.CpuInfo, ratios: list[int], before: power.Snapshot, observe
) -> float:
    # Governor, turbo and frequency limits could hide the result, so lift them briefly.
    try:
        if before.no_turbo is not None:
            hw.write(power.NO_TURBO, "0")
        for c in before.cpus:
            hw.write(power.cpufreq(c, "scaling_governor"), "performance")
            top = int(hw.read(power.cpufreq(c, "cpuinfo_max_freq")))
            power.set_limits(hw, c, top, top)
            if before.mode is not None and top != max(ratios) * 100_000:
                raise VerifyError(f"cpuinfo_max_freq is {top} kHz, expected {max(ratios)}x")
        with hw.load():
            hw.sleep(0.5)
            expected = ratios[-1] * 100  # every core is loaded
            # One low sample has been seen on a good apply, so a miss is measured again.
            for _ in range(CLOCK_SAMPLES):
                clocks = measure_mhz(hw, info.base_ratio)
                measured = median(clocks.values())
                if abs(measured - expected) <= CLOCK_TOLERANCE_MHZ:
                    break
            observe(_load_details(hw, clocks))
        if abs(measured - expected) > CLOCK_TOLERANCE_MHZ:
            raise VerifyError(f"clock under load is {measured:.0f} MHz, expected {expected}")
        return measured
    finally:
        power.restore(hw, before)


def _load_details(hw: Hardware, clocks: dict[int, float]) -> str:
    """For diagnosing a wrong clock. Never fails; unreadable values show the error."""

    def ratios(reg):
        return sorted({(hw.read_msr(c, reg) >> 8) & 0xFF for c in hw.cpus()})

    def each(name):
        return sorted({int(hw.read(power.cpufreq(c, name))) for c in hw.cpus()})

    items = {
        "clock min/max MHz": lambda: f"{min(clocks.values()):.0f}/{max(clocks.values()):.0f}",
        "ratio requested (0x199)": lambda: ratios(0x199),
        "ratio current (0x198)": lambda: ratios(0x198),
        "limit reasons (0x690)": lambda: f"{hw.read_msr(0, 0x690):#010x}",
        "turbo ratios (0x1AD)": lambda: f"{hw.read_msr(0, cpu.TURBO_RATIO):#018x}",
        "mailbox core": lambda: f"{mailbox.transact(hw, mailbox.READ, mailbox.CORE):#010x}",
        "scaling_max_freq": lambda: each("scaling_max_freq"),
        "scaling_cur_freq": lambda: each("scaling_cur_freq"),
    }
    for name in ("max_perf_pct", "min_perf_pct", "turbo_pct", "num_pstates", "no_turbo"):
        items[name] = lambda name=name: hw.read(f"{power.CPU_DIR}/intel_pstate/{name}")
    lines = []
    for label, get in items.items():
        try:
            lines.append(f"  {label}: {get()}")
        except Exception as e:
            lines.append(f"  {label}: unreadable ({type(e).__name__})")
    return "under load:\n" + "\n".join(lines)


def _revert(hw: Hardware, info: cpu.CpuInfo, stock: Stock) -> list[str]:
    """Try every step even if an earlier one fails. Return the failures."""
    steps: list[tuple[str, Callable[[], None]]] = []
    # With no mailbox and unchanged ratios there is nothing to undo (e.g. kernel lockdown).
    untouched = stock.domains is None and cpu.read_ratios(hw, info) == cpu.unpack_ratios(
        stock.ratio_low, stock.ratio_high or 0, info.cores
    )
    if info.lock_reason is None and not untouched:
        for domain, raw in (stock.domains or {}).items():
            steps.append((f"mailbox domain {domain}", _restore_domain(hw, domain, raw)))
        steps += [
            (
                "turbo ratios",
                lambda: _write_ratios(hw, info, stock.ratio_low, stock.ratio_high or 0),
            ),
            ("semaphore", lambda: _signal(hw, info)),
            ("driver reload", lambda: power.reload_driver(hw, power.pstate_mode(hw))),
        ]
    for reg, value in (stock.limits or {}).items():
        steps.append((f"limit MSR {reg:#x}", _restore_limit(hw, reg, value)))
    steps.append(("power settings", lambda: power.restore(hw, stock.power)))
    return _collect(steps)


def _restore_domain(hw: Hardware, domain: int, raw: int) -> Callable[[], None]:
    def run() -> None:
        current = mailbox.transact(hw, mailbox.READ, domain)
        wanted = mailbox.DomainData.decode(raw)
        if not wanted.max_ratio:
            # Writing 0 is not the same as never having written: on the E5-1680 v3 the
            # CPU then stays at the stock maximum until reboot. 0x1AD sets the clock.
            wanted = replace(wanted, max_ratio=mailbox.DomainData.decode(current).max_ratio)
        if current != wanted.encode():
            _write_domain(hw, domain, wanted)

    return run


def _collect(steps) -> list[str]:
    errors = []
    for name, action in steps:
        try:
            action()
        except Exception as e:
            errors.append(f"{name}: {e}")
    return errors


def _restore_limit(hw: Hardware, reg: int, value: int) -> Callable[[], None]:
    def restore() -> None:
        # Unchanged registers, locked ones included, are not written.
        if hw.read_msr(0, reg) != value:
            powerlimit.write(hw, {reg: value})

    return restore
