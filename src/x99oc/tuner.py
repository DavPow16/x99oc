"""Auto tuning: search for the highest ratios or the lowest core voltage, across crashes.

The plan and the history of tried points are written to disk before each point is
applied, and the next point is worked out from them alone, so that a run carries
on after a crash. Voltages are offsets only.
"""

import argparse
import json
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from . import config, cpu, guard, powerlimit, service, watchdog
from .apply import Request, apply, revert, set_power
from .errors import ApplyError, ValidationError, X99Error
from .hw import Hardware, LinuxHardware
from .limits import Limits, VoltageRequest, check_ratios
from .state import Paths, load_stock, write_durably

UNIT = watchdog.TUNE_UNIT
GOALS = ("ratio", "undervolt", "cores")
TIERS = (6, 4, 2)  # "cores" goal: active-core counts, tuned in this order
STEP_MV = 10
MARGIN_MV = 10  # undervolt: stay this far above the lowest offset that passed a screen
SCREEN_MIN = 10
VALIDATE_MIN = 60
TEST = "both"  # CPU, then cache and memory
BOOT_WAIT_S = 120
APPLY_ATTEMPTS = service.ATTEMPTS
CMDLINE = "/proc/cmdline"
BOARD = "/sys/class/dmi/id/board_name"


@dataclass
class Plan:
    goal: str
    ratio: int  # ratio goal: the start. undervolt: the fixed ratio. cores: the all-core ratio
    max_ratio: int  # ratio and cores goals
    offset_limit_mv: int  # undervolt goal: lowest offset to try. Else: highest to add
    max_temp: int
    max_hours: int = 24
    max_crashes: int = 20
    save: bool = False  # apply at boot if the run finds a result
    start_offset_mv: int = 0  # voltage offset of the first point tested
    long_w: int = 0  # power and current limits for every point; 0 leaves stock
    short_w: int = 0
    current_a: int = 0

    def limit_request(self) -> powerlimit.LimitRequest:
        values = (self.long_w, self.short_w, self.current_a)
        return powerlimit.LimitRequest(*(v or None for v in values))


@dataclass(frozen=True)
class Step:
    stage: str  # "baseline", "screen" or "validate"
    ratio: int
    offset_mv: int
    ratios: list[int] | None = None  # "cores" goal: one per active-core count
    cores: int | None = None  # "cores" goal: the tier being screened

    @property
    def minutes(self) -> int:
        return VALIDATE_MIN if self.stage == "validate" else SCREEN_MIN


@dataclass(frozen=True)
class Done:
    result: tuple[int | list[int], int] | None  # ratio or ratios, offset
    reason: str


def next_step(plan: Plan, history: list[dict], cores: int = 8) -> Step | Done:
    """What to try next. Entries stopped by the user or the clock say nothing about a point."""
    tried = [h for h in history if h["result"] in ("pass", "fail", "crash", "unreached")]
    failed = [(h["ratio"], h["offset_mv"]) for h in tried if h["result"] != "pass"]
    passed = [h for h in tried if h["result"] == "pass"]
    screened = [(h["ratio"], h["offset_mv"]) for h in passed if h["stage"] != "validate"]

    def bad(ratio: int, offset: int) -> bool:
        """A failure also rules out higher ratios at the same or a lower voltage.

        A clock that did not hold rules them out at any voltage: more draws more.
        """
        return any(ratio >= r and offset <= o for r, o in failed) or any(
            ratio >= h["ratio"] for h in tried if h["result"] == "unreached"
        )

    ratio_goal = plan.goal == "ratio"
    ceiling = 0 if plan.goal == "undervolt" else plan.offset_limit_mv
    if not screened:  # the starting point, with more voltage each time it fails
        for offset in range(plan.start_offset_mv, ceiling + 1, STEP_MV):
            if not bad(plan.ratio, offset):
                return Step("baseline", plan.ratio, offset)
        if any(h["result"] == "unreached" for h in tried):
            return Done(None, "the clock did not hold the starting ratio under load")
        return Done(None, "the starting point failed at every voltage allowed")
    if plan.goal == "cores":
        return _next_tier(plan, tried, cores)
    for h in passed:
        if h["stage"] == "validate":
            return Done((h["ratio"], h["offset_mv"]), "passed validation")

    validating = any(h["stage"] == "validate" for h in tried)
    if ratio_goal:
        if not validating:
            best_ratio, best_offset = max(screened)
            if best_ratio < plan.max_ratio:
                for offset in range(best_offset, ceiling + 1, STEP_MV):
                    if not bad(best_ratio + 1, offset):
                        return Step("screen", best_ratio + 1, offset)
        # Best ratio first, with all the voltage allowed before giving it up.
        for ratio in sorted({r for r, _ in screened}, reverse=True):
            lowest = min(o for r, o in screened if r == ratio)
            for offset in range(lowest, ceiling + 1, STEP_MV):
                if not bad(ratio, offset):
                    return Step("validate", ratio, offset)
    else:
        lowest = min(offset for _, offset in screened)
        if not validating:
            offset = lowest - STEP_MV
            if offset >= plan.offset_limit_mv and not bad(plan.ratio, offset):
                return Step("screen", plan.ratio, offset)
        for offset in range(min(lowest + MARGIN_MV, 0), 1, STEP_MV):
            if not bad(plan.ratio, offset):
                return Step("validate", plan.ratio, offset)
    return Done(None, "no point passed validation")


def _next_tier(plan: Plan, tried: list[dict], cores: int) -> Step | Done:
    """Raise the ratio for 6 active cores, then 4, then 2, and validate the whole table.

    Voltage only goes up during a run, so what passed earlier still holds.
    """
    offset = max(h["offset_mv"] for h in tried if h["result"] == "pass")
    tiers = [k for k in TIERS if k < cores]
    held: dict[int, int] = {}

    def table(values: dict[int, int]) -> list[int]:
        ratios = [plan.ratio] * cores
        for k in tiers:  # largest first, so that fewer cores override
            if k in values:
                ratios[:k] = [values[k]] * k
        return ratios

    floor = plan.ratio
    for k in tiers:
        mine = [h for h in tried if h.get("cores") == k]
        floor = max([floor] + [h["ratio"] for h in mine if h["result"] == "pass"])
        held[k] = floor
        # A clock that never got there says nothing, and a higher ratio will not either.
        if any(h["result"] == "unreached" for h in mine) or floor >= plan.max_ratio:
            continue
        ratio = floor + 1
        for extra in range(offset, plan.offset_limit_mv + 1, STEP_MV):
            if not any(
                h["result"] != "pass" and ratio >= h["ratio"] and extra <= h["offset_mv"]
                for h in mine
            ):
                return Step("screen", ratio, extra, table(held | {k: ratio}), k)

    validations = [h for h in tried if h["stage"] == "validate"]
    for h in validations:
        if h["result"] == "pass":
            return Done((h["ratios"], h["offset_mv"]), "passed validation")
    # More voltage first, then one ratio less on every tier.
    for drop in range(plan.max_ratio - plan.ratio):
        ratios = table({k: max(plan.ratio, r - drop) for k, r in held.items()})
        if max(ratios) == plan.ratio:
            break
        for extra in range(offset, plan.offset_limit_mv + 1, STEP_MV):
            if not any(
                h["ratios"] == ratios and (h["result"] == "unreached" or extra <= h["offset_mv"])
                for h in validations
            ):
                return Step("validate", max(ratios), extra, ratios)
    return Done(None, "nothing above the all-core ratio passed for fewer cores")


def validate(plan: Plan, hw: Hardware, limits: Limits, paths: Paths) -> None:
    info = cpu.detect(hw)
    info.require_unlocked()
    if plan.goal not in GOALS:
        raise ValidationError(f"goal must be one of {GOALS}")
    stock = load_stock(paths)
    stock_ratios = (
        cpu.unpack_ratios(stock.ratio_low, stock.ratio_high or 0, info.cores)
        if stock
        else cpu.read_ratios(hw, info)
    )
    for ratio in (plan.ratio, plan.max_ratio):
        check_ratios([ratio], info.cores, info.base_ratio, max(stock_ratios), limits)
    if plan.offset_limit_mv % STEP_MV:
        raise ValidationError(f"the offset limit must be a multiple of {STEP_MV} mV")
    if plan.goal != "undervolt":
        if plan.max_ratio < plan.ratio:
            raise ValidationError("the highest ratio must not be below the starting ratio")
        if plan.goal == "cores" and plan.max_ratio == plan.ratio:
            raise ValidationError("the highest ratio must be above the all-core ratio")
        if plan.goal == "cores" and info.cores <= min(TIERS):
            raise ValidationError(f"needs more than {min(TIERS)} cores")
        if not 0 <= plan.offset_limit_mv <= limits.offset_max_mv:
            raise ValidationError(f"the offset limit must be 0 to {limits.offset_max_mv} mV")
    elif not limits.offset_min_mv <= plan.offset_limit_mv < 0:
        raise ValidationError(f"the offset limit must be {limits.offset_min_mv} mV up to below 0")
    low, high = sorted((0, plan.offset_limit_mv))
    if plan.start_offset_mv % STEP_MV or not low <= plan.start_offset_mv <= high:
        raise ValidationError(
            f"the starting offset must be {low} to {high} mV in steps of {STEP_MV}"
        )
    watchdog.temperature_limit(hw, plan.max_temp)
    if plan.limit_request():
        if not powerlimit.supported(info):
            raise ValidationError("power limits can only be changed on Haswell-E")
        powerlimit.merge(hw, powerlimit.read_raw(hw), plan.limit_request(), limits)
    if not 1 <= plan.max_hours <= 72:
        raise ValidationError("the time limit must be 1 to 72 hours")
    if not 1 <= plan.max_crashes <= 20:
        raise ValidationError("the crash limit must be 1 to 20")


# The record on disk


def record_file(paths: Paths) -> Path:
    return paths.state / "tune.json"


def load(paths: Paths) -> dict | None:
    """Raise X99Error if the record is damaged."""
    try:
        text = record_file(paths).read_text()
    except FileNotFoundError:
        return None
    try:
        record = json.loads(text)
        Plan(**record["plan"])
        record["state"], record["history"], record["boot_id"], record["started"]
    except (ValueError, KeyError, TypeError) as e:
        raise X99Error(f"{record_file(paths)} is damaged") from e
    return record


def save(paths: Paths, record: dict) -> None:
    write_durably(record_file(paths), json.dumps(record))
    record_file(paths).chmod(0o644)


def active(paths: Paths) -> bool:
    """A damaged record counts, so that nothing else is applied until it is dealt with."""
    try:
        record = load(paths)
    except X99Error:
        return True
    return record is not None and record["state"] == "running"


def new_record(hw: Hardware, plan: Plan, now: float) -> dict:
    info = cpu.detect(hw)
    return {
        "state": "running",
        "plan": asdict(plan),
        "history": [],
        "boot_id": hw.read(guard.BOOT_ID),
        "started": now,
        "cpu": info.name,
        "cores": info.cores,
        "board": hw.read(BOARD) if hw.exists(BOARD) else None,
        "result": None,
        "reason": None,
        "recovery": None,
    }


# Running


class Control(Protocol):
    """What the tuner asks of the operating system."""

    def enable(self) -> None: ...
    def disable(self) -> None: ...
    def stop_unit(self) -> None: ...
    def shutting_down(self) -> bool: ...
    def prepare_recovery(self) -> str:
        """Make a crash or hang reboot by itself. Describe what is in place."""
        ...

    def restore_recovery(self) -> None: ...


class SystemdControl:
    SYSTEMCTL = "/usr/bin/systemctl"
    BUSCTL = "/usr/bin/busctl"
    PANIC = Path("/proc/sys/kernel/panic")
    MANAGER = [
        "org.freedesktop.systemd1",
        "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager",
        "RuntimeWatchdogUSec",
    ]
    PREVIOUS = Path("/run/x99oc/recovery.json")

    def _run(self, *command: str, timeout: int = 20) -> str:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        if result.returncode:
            raise X99Error(f"{' '.join(command[:2])} failed: {result.stderr.strip()}")
        return result.stdout.strip()

    def enable(self) -> None:
        self._run(self.SYSTEMCTL, "enable", UNIT)
        self._run(self.SYSTEMCTL, "start", "--no-block", UNIT)

    def disable(self) -> None:
        self._run(self.SYSTEMCTL, "disable", UNIT)

    def stop_unit(self) -> None:
        # Waits for the tuner, which may be in the middle of applying a point.
        self._run(self.SYSTEMCTL, "stop", UNIT, timeout=120)

    def shutting_down(self) -> bool:
        command = [self.SYSTEMCTL, "is-system-running"]
        return subprocess.run(command, capture_output=True, text=True).stdout.strip() == "stopping"

    def prepare_recovery(self) -> str:
        try:
            if not self.PREVIOUS.exists():
                watchdog_usec = self._run(self.BUSCTL, "get-property", *self.MANAGER).split()[-1]
                previous = {"panic": self.PANIC.read_text().strip(), "usec": int(watchdog_usec)}
                write_durably(self.PREVIOUS, json.dumps(previous))
            self.PANIC.write_text("10")
        except (OSError, ValueError, X99Error, subprocess.TimeoutExpired) as e:
            return f"could not set up automatic reboot: {e}"
        try:
            # CachyOS blacklists this driver; loading it by name still works.
            self._run("/usr/bin/modprobe", "iTCO_wdt")
            self._run(self.BUSCTL, "set-property", *self.MANAGER, "t", "60000000")
            if not Path("/dev/watchdog").exists():
                raise X99Error("no /dev/watchdog")
        except (OSError, X99Error, subprocess.TimeoutExpired) as e:
            return f"reboots after a panic; a hang waits for a manual reset ({e})"
        return "reboots after a panic; hardware watchdog armed (never seen to reset a hang)"

    def restore_recovery(self) -> None:
        try:
            previous = json.loads(self.PREVIOUS.read_text())
            self.PANIC.write_text(str(previous["panic"]))
            self._run(self.BUSCTL, "set-property", *self.MANAGER, "t", str(previous["usec"]))
            self.PREVIOUS.unlink()
        except (OSError, ValueError, KeyError, X99Error, subprocess.TimeoutExpired):
            pass  # a reboot restores both


class Tuner:
    def __init__(
        self,
        hw: Hardware,
        system: watchdog.System,
        control: Control,
        boot_service: service.Service,
        paths: Paths = Paths(),
        load_config: Callable[[], config.Config] = config.load,
        now: Callable[[], float] = time.time,
        heartbeat: Callable[[], None] = lambda: None,
        stop_requested: Callable[[], bool] = lambda: False,
    ):
        self.hw = hw
        self.system = system
        self.control = control
        self.service = boot_service
        self.paths = paths
        self.load_config = load_config
        self.now = now
        self.heartbeat = heartbeat
        self.stop_requested = stop_requested

    # Asked for by the user

    def start(self, plan: Plan) -> None:
        if active(self.paths):
            raise X99Error("a tuning run is already active")
        validate(plan, self.hw, self.load_config().limits, self.paths)
        # A crash from here on is the tuner's doing, not the saved boot settings'.
        guard.confirm(self.hw, self.paths)
        record = new_record(self.hw, plan, self.now())
        save(self.paths, record)
        try:
            self.control.enable()
        except X99Error as e:
            self._close(record, "error", f"could not start: {e}")
            raise

    def cancel(self) -> None:
        """Stop a run, whether or not its process is alive."""
        if not active(self.paths):
            return
        self.control.stop_unit()  # the running tuner records the stop itself
        if not active(self.paths):
            return
        try:
            record = load(self.paths)
        except X99Error:
            record = None
        revert(self.hw, self.paths)
        self._close(record, "stopped", "stopped by the user")

    # Inside the unit

    def run(self) -> None:
        try:
            record = load(self.paths)
        except X99Error as e:
            self._fail(None, str(e))
            return
        if record is None or record["state"] != "running":
            self.control.disable()
            return
        try:
            self._run(record, Plan(**record["plan"]))
        except Exception as e:
            self._fail(record, str(e))

    def post(self) -> None:
        """The unit ended. If it left a run open outside a shutdown, close it."""
        if self.control.shutting_down() or not active(self.paths):
            return
        try:
            record = load(self.paths)
        except X99Error:
            record = None
        self._fail(record, "the tuner ended without recording a result")

    def _run(self, record: dict, plan: Plan) -> None:
        hw = self.hw
        if "x99oc.off" in hw.read(CMDLINE).split():
            return self._end(record, "stopped", "x99oc.off is on the kernel command line")
        info = cpu.detect(hw)
        board = hw.read(BOARD) if hw.exists(BOARD) else None
        if (info.name, info.cores, board) != (record["cpu"], record["cores"], record["board"]):
            return self._end(record, "error", "the CPU or board is not the one the run began on")
        boot_id = hw.read(guard.BOOT_ID)
        rebooted = record["boot_id"] != boot_id
        history = record["history"]
        if history and history[-1]["result"] == "running":
            if not rebooted:
                return self._end(record, "error", "the tuner stopped in the middle of a test")
            history[-1]["result"] = "crash"
        record["boot_id"] = boot_id
        record["recovery"] = self.control.prepare_recovery()
        print(record["recovery"])
        save(self.paths, record)
        if rebooted and not self._wait(BOOT_WAIT_S):
            return self._interrupted(record)
        deadline = record["started"] + plan.max_hours * 3600
        while True:
            crashes = [h for h in history if h["result"] == "crash"]
            if len(crashes) >= plan.max_crashes:
                return self._end(record, "stopped", f"reached {plan.max_crashes} crashes")
            step = next_step(plan, history, info.cores)
            if isinstance(step, Done):
                return self._end(record, "done", step.reason, step.result)
            if self.now() >= deadline:
                return self._end(record, "stopped", "reached the time limit")
            if self.stop_requested():
                return self._interrupted(record)
            entry = {key: value for key, value in asdict(step).items() if value is not None}
            entry |= {"result": "running", "reason": None}
            history.append(entry)
            save(self.paths, record)  # before applying: it may be what crashes
            what = " ".join(f"{r}x" for r in step.ratios) if step.ratios else f"{step.ratio}x"
            print(f"{step.stage}: {what}, offset {step.offset_mv} mV")
            result, reason, clocks = self._try(step, plan, deadline)
            if result == "stopped" and self.control.shutting_down():
                return  # the entry stays "running": a reboot mid-test counts as a crash
            entry |= {"result": result, "reason": reason}
            if clocks:
                entry["light_mhz"] = clocks
            save(self.paths, record)
            print(f"{result}: {reason or ''}")
            if result == "stopped":
                if self.now() >= deadline:
                    return self._end(record, "stopped", "reached the time limit")
                return self._end(record, "stopped", "stopped by the user")

    def _try(self, step: Step, plan: Plan, deadline: float) -> tuple[str, str | None, dict | None]:
        """Apply one point, test it and go back to stock. Raise if the run cannot go on."""

        # A tier is screened by loading that many cores, and one fewer, and nothing else.
        test, counts = TEST, None
        if step.cores:
            test, counts = "light", (step.cores - 1, step.cores)
        elif step.ratios:
            test = "all"

        def interrupted() -> bool:
            return self.stop_requested() or self.now() >= deadline

        try:
            revert(self.hw, self.paths)  # nothing set earlier may be part of the test
            problem = self._apply(step.ratios or step.ratio, step.offset_mv, plan)
            if problem:
                return "fail", problem, None
            status = watchdog.run(
                self.hw,
                self.system,
                step.minutes,
                plan.max_temp,
                self.paths,
                self.heartbeat,
                interrupted,
                test,
                counts,
            )
        finally:
            revert(self.hw, self.paths)
        clocks = status.get("light_mhz")
        if status["state"] == "passed":
            if step.cores:
                floor = step.ratio * 100 - watchdog.CLOCK_TOLERANCE_MHZ
                low = [n for n in counts if (clocks or {}).get(str(n), 0) < floor]
                if low:
                    cases = " and ".join(map(str, low))
                    return "unreached", f"clock too low with {cases} cores loaded", clocks
            else:
                # A CPU that holds itself back under all-core load was not tested at
                # this ratio, however long it survived.
                ratio = step.ratios[-1] if step.ratios else step.ratio
                mhz = status["avg_mhz"]
                if mhz < ratio * 100 - watchdog.CLOCK_TOLERANCE_MHZ:
                    return "unreached", f"ran at {mhz} MHz on average, not {ratio}x", clocks
            return "pass", None, clocks
        if status["state"] == "stopped":
            return "stopped", None, clocks
        if not status.get("unstable"):
            raise X99Error(f"the stress test could not run: {status['reason']}")
        return "fail", status["reason"], clocks

    def _apply(self, ratios: int | list[int], offset_mv: int, plan: Plan) -> str | None:
        """Return why the CPU would not take the point, or None once it has."""
        ratios = [ratios] if isinstance(ratios, int) else ratios
        request = Request(
            ratios,
            core=VoltageRequest(offset_mv=offset_mv),
            power_limits=plan.limit_request(),
        )
        for attempt in range(1, APPLY_ATTEMPTS + 1):
            self.heartbeat()
            try:
                apply(self.hw, request, self.paths, self.load_config().limits)
                return None
            except ApplyError as e:
                if e.step != "verify" or e.revert_errors:
                    raise
                if attempt == APPLY_ATTEMPTS:
                    return str(e)
                self._wait(service.RETRY_SECONDS)

    def _wait(self, seconds: int) -> bool:
        """Return False if asked to stop."""
        for _ in range(seconds):
            if self.stop_requested():
                return False
            self.heartbeat()
            self.hw.sleep(1)
        return True

    def _interrupted(self, record: dict) -> None:
        if not self.control.shutting_down():
            self._end(record, "stopped", "stopped by the user")

    def _close(
        self, record: dict | None, state: str, reason: str, result: tuple[int, int] | None = None
    ) -> None:
        if record is None:  # damaged: replace it
            record = new_record(self.hw, Plan("ratio", 0, 0, 0, 0), self.now())
        for entry in record["history"]:
            if entry["result"] == "running":
                entry["result"] = "stopped"
        record |= {"state": state, "reason": reason, "result": result}
        try:
            save(self.paths, record)
        finally:  # even with an unwritable record, do not leave the unit enabled
            self.control.restore_recovery()
            self.control.disable()

    def _end(
        self, record: dict, state: str, reason: str, result: tuple[int, int] | None = None
    ) -> None:
        revert(self.hw, self.paths)
        self._close(record, state, reason, result)
        print(f"tuning {state}: {reason}")
        if result and record["plan"]["save"]:
            self._save_for_boot(record, result)

    def _save_for_boot(self, record: dict, result: tuple[int, int]) -> None:
        try:
            problem = self._apply(*result, Plan(**record["plan"]))
            if problem:
                raise X99Error(problem)
            # Tuning went back to stock power settings; keep the ones saved earlier.
            saved = service.read(self.service.path, self.service.require_root_owned)
            if saved:
                set_power(self.hw, saved.power(), self.paths)
            self.heartbeat()
            self.service.install()
            record["reason"] += "; saved for boot"
        except Exception as e:
            revert(self.hw, self.paths)
            record["reason"] += f"; NOT saved for boot: {e}"
        save(self.paths, record)

    def _fail(self, record: dict | None, reason: str) -> None:
        try:
            revert(self.hw, self.paths)
        except Exception as e:
            reason += f"; REVERT FAILED, reboot: {e}"
        self._close(record, "error", reason)
        print(f"tuning error: {reason}")


def linux_tuner(hw: Hardware, **kwargs) -> Tuner:
    paths = Paths()
    boot = service.Service(hw, paths, service.SystemdUnits())
    return Tuner(hw, watchdog.LinuxSystem(), SystemdControl(), boot, paths, **kwargs)


def main() -> int:
    parser = argparse.ArgumentParser(description="Internal: run by the systemd unit.")
    parser.add_argument("command", choices=("run", "post"))
    args = parser.parse_args()
    if args.command == "post":
        watchdog.kill_unit_processes()
        linux_tuner(LinuxHardware()).post()
        return 0
    stopping: list[int] = []
    signal.signal(signal.SIGTERM, lambda number, frame: stopping.append(number))
    tuner = linux_tuner(
        LinuxHardware(),
        heartbeat=watchdog.notify_systemd,
        stop_requested=lambda: bool(stopping),
    )
    sys.stdout.reconfigure(line_buffering=True)  # for the journal
    tuner.run()
    return 0
