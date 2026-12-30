"""The saved settings and the unit that applies them at boot and after resume."""

import configparser
import subprocess
import sys
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Protocol

from . import config, cpu, guard, mailbox, power, powerlimit, watchdog
from .apply import Request, apply, revert, set_power
from .errors import ApplyError, UnsupportedError, X99Error
from .hw import Hardware, LinuxHardware
from .limits import VoltageRequest
from .state import Paths, load_stock, locked, write_durably

UNIT = "x99oc.service"
RESUME_UNIT = "x99oc-resume.service"
ATTEMPTS = 3
RETRY_SECONDS = 10
DOMAINS = (("core", mailbox.CORE), ("cache", mailbox.CACHE))


@dataclass
class Saved:
    """What the [service] section holds. None means: leave it alone at boot."""

    cpu: str
    cores: int
    ratios: list[int] | None = None
    core_offset_mv: float | None = None
    core_override: bool | None = None
    core_volts: float | None = None
    cache_offset_mv: float | None = None
    cache_override: bool | None = None
    cache_volts: float | None = None
    governor: str | None = None
    mode: str | None = None
    turbo: bool | None = None
    min_khz: int | None = None
    max_khz: int | None = None
    epb: int | None = None
    long_w: int | None = None
    short_w: int | None = None
    current_a: int | None = None
    tested_minutes: int = 0  # longest stress pass of these values since boot

    def voltage(self, name: str) -> VoltageRequest | None:
        values = [getattr(self, f"{name}_{key}") for key in ("override", "volts", "offset_mv")]
        return None if all(v is None for v in values) else VoltageRequest(*values)

    def limit_request(self) -> powerlimit.LimitRequest:
        return powerlimit.LimitRequest(self.long_w, self.short_w, self.current_a)

    def power(self) -> power.PowerRequest:
        names = [f.name for f in fields(power.PowerRequest)]
        return power.PowerRequest(**{n: getattr(self, n) for n in names})


def _voltage_parts(raw: int) -> tuple:
    d = mailbox.DomainData.decode(raw)
    return d.override, d.target, d.offset


def current(hw: Hardware, paths: Paths = Paths()) -> Saved:
    """The settings in effect now, as they would be saved."""
    info = cpu.detect(hw)
    result = Saved(info.name, info.cores)
    with locked(paths):
        stock = load_stock(paths)
        ratios = cpu.read_ratios(hw, info)
        domains: dict[str, int] = {}
        for name, domain in DOMAINS:
            try:
                domains[name] = mailbox.transact(hw, mailbox.READ, domain)
            except X99Error:
                pass
        snapshot = power.snapshot(hw)
        limits = powerlimit.read_raw(hw) if powerlimit.supported(info) else None
    if stock:
        if limits and stock.limits:
            now_set = powerlimit.describe(hw, limits)
            before = powerlimit.describe(hw, stock.limits)
            for name in powerlimit.FIELDS:
                if now_set[name] != before[name]:
                    setattr(result, name, now_set[name])
        if ratios != cpu.unpack_ratios(stock.ratio_low, stock.ratio_high or 0, info.cores):
            result.ratios = ratios
        for name, domain in DOMAINS:
            if name not in domains or stock.domains is None:
                continue
            now = _voltage_parts(domains[name])
            if now != _voltage_parts(stock.domains[domain]):
                override, target, offset = now
                # Rounded so that a value entered at a limit still passes it at boot.
                setattr(result, f"{name}_offset_mv", float(round(offset / 1.024)))
                if override or target:
                    setattr(result, f"{name}_override", override)
                    setattr(result, f"{name}_volts", round(target / 1024, 3))
    first = next(iter(snapshot.cpus.values()), None)
    if first:
        lowest = int(hw.read(power.cpufreq(hw.cpus()[0], "cpuinfo_min_freq")))
        result.governor = first.governor
        result.mode = snapshot.mode
        result.turbo = None if snapshot.no_turbo is None else not snapshot.no_turbo
        # A limit at the hardware's own bound means "no limit".
        result.min_khz = first.min_khz if first.min_khz > lowest else None
        result.max_khz = first.max_khz if first.max_khz < first.hw_max_khz else None
        result.epb = first.epb
    result.tested_minutes = _tested(paths, hw.read(guard.BOOT_ID), ratios, domains)
    return result


def _tested(paths: Paths, boot_id: str, ratios: list[int], domains: dict[str, int]) -> int:
    try:
        last = watchdog.read_status(paths)
    except OSError:
        return 0
    passed = last and last.get("state") == "passed" and last.get("test") not in ("cache", "light")
    # Ratios that differ by active cores are only tested if the light load ran too.
    if passed and len(set(ratios)) > 1:
        light = last.get("light_mhz") or {}
        if last.get("test") != "all" or watchdog.unreached(ratios, light):
            return 0
    # Only this boot's passes count.
    if not passed or last.get("boot_id") != boot_id or last["settings"]["ratios"] != ratios:
        return 0
    tested = last["settings"]["mailbox"]
    now = [domains.get(name) for name, _ in DOMAINS]
    if tested and None not in now:
        if [_voltage_parts(v) for v in tested] != [_voltage_parts(v) for v in now]:
            return 0
    return last["minutes"]


def read(path: Path = config.CONFIG, require_root_owned: bool = True) -> Saved | None:
    config.load(path, require_root_owned)  # checks ownership and the other sections
    parser = configparser.ConfigParser(interpolation=None)
    if not path.exists():
        return None
    parser.read_string(path.read_text())
    if not parser.has_section("service"):
        return None
    section = parser["service"]
    try:
        values: dict = {"cpu": section["cpu"], "cores": section.getint("cores")}
        for name in ("ratios",):
            if name in section:
                values[name] = [int(r) for r in section[name].split()]
        for f in fields(Saved):
            if f.name in values or f.name not in section:
                continue
            if f.name.endswith(("_override", "turbo")):
                values[f.name] = section.getboolean(f.name)
            elif f.name.endswith(("_mv", "_volts")):
                values[f.name] = section.getfloat(f.name)
            elif f.name in ("governor", "mode"):
                values[f.name] = section[f.name]
            else:
                values[f.name] = section.getint(f.name)
    except (KeyError, ValueError) as e:
        raise X99Error(f"{path}: the [service] section is damaged: {e}") from e
    return Saved(**values)


def _without_section(text: str) -> str:
    """Drop [service] and keep everything else, comments included."""
    kept, inside = [], False
    for line in text.splitlines():
        if line.strip().startswith("["):
            inside = line.strip() == "[service]"
        if not inside:
            kept.append(line)
    return "\n".join(kept).strip()


def write(saved: Saved | None, path: Path = config.CONFIG) -> None:
    text = _without_section(path.read_text()) if path.exists() else ""
    if saved:
        lines = ["[service]"]
        for f in fields(Saved):
            value = getattr(saved, f.name)
            if value is None:
                continue
            if isinstance(value, list):
                value = " ".join(map(str, value))
            lines.append(f"{f.name} = {value}")
        text = f"{text}\n\n" + "\n".join(lines) if text else "\n".join(lines)
    write_durably(path, text + "\n" if text else "")
    path.chmod(0o644)


def boot(
    hw: Hardware,
    paths: Paths = Paths(),
    path: Path = config.CONFIG,
    require_root_owned: bool = True,
) -> str:
    """Apply the saved settings. Return what happened, for the journal."""
    from . import tuner  # which imports this module

    if tuner.active(paths):
        return "a tuning run is active; nothing applied"
    saved = read(path, require_root_owned)
    if saved is None:
        return "no saved settings"
    info = cpu.detect(hw)
    if (info.name, info.cores) != (saved.cpu, saved.cores):
        raise UnsupportedError(f"the settings were saved for another CPU: {saved.cpu}")
    cfg = config.load(path, require_root_owned)
    voltages = {name: saved.voltage(name) for name, _ in DOMAINS}
    for request in voltages.values():
        wants_target = request and (request.override or request.volts)
        if wants_target and not cfg.allow_unverified_voltage_target:
            raise UnsupportedError("voltage targets are disabled in the config file")

    def action() -> None:
        try:
            wanted = saved.limit_request()
            if saved.ratios or any(voltages.values()) or wanted:
                request = Request(saved.ratios, **voltages, power_limits=wanted)
                apply(hw, request, paths, cfg.limits, observe=print)  # for the journal
            set_power(hw, saved.power(), paths)
        except Exception:
            revert(hw, paths)
            # The machine stayed up and is back at stock, so the next boot may try again.
            # If the revert fails too, the marker stays.
            guard.clear(paths)
            raise

    for attempt in range(1, ATTEMPTS + 1):
        try:
            if not guard.guarded(hw, action, paths):
                return "NOT applied: an earlier boot with these settings did not stay up"
            break
        except ApplyError as e:
            # Seen once after a cold boot: the CPU held 38x, and a later apply reached 40x.
            if attempt == ATTEMPTS or e.step != "verify" or e.revert_errors:
                raise
            print(f"attempt {attempt} of {ATTEMPTS}: {e}; trying again in {RETRY_SECONDS} s")
            hw.sleep(RETRY_SECONDS)
    return "applied"


class Units(Protocol):
    def enabled(self) -> bool: ...
    def enable(self) -> None:
        """Enable both units and apply now, so a bad setting shows at once."""
        ...

    def disable(self) -> None: ...


class SystemdUnits:
    def _run(self, *args: str, check: bool = True) -> int:
        command = ["/usr/bin/systemctl", *args]
        result = subprocess.run(command, capture_output=True, text=True)
        if check and result.returncode:
            raise X99Error(f"systemctl {args[0]} failed: {result.stderr.strip()}")
        return result.returncode

    def enabled(self) -> bool:
        return self._run("is-enabled", "--quiet", UNIT, check=False) == 0

    def enable(self) -> None:
        self._run("enable", UNIT, RESUME_UNIT)
        self._run("restart", UNIT)

    def disable(self) -> None:
        self._run("disable", "--now", UNIT, RESUME_UNIT)


class Service:
    def __init__(
        self,
        hw: Hardware,
        paths: Paths,
        units: Units,
        path: Path = config.CONFIG,
        require_root_owned: bool = True,
    ):
        self.hw = hw
        self.paths = paths
        self.units = units
        self.path = path
        self.require_root_owned = require_root_owned

    def describe(self) -> dict:
        try:
            saved, error = read(self.path, self.require_root_owned), None
        except X99Error as e:
            saved, error = None, str(e)
        return {
            "installed": self.units.enabled(),
            "saved": saved and vars(saved),
            "current": vars(current(self.hw, self.paths)),
            "skipped": guard.should_skip(self.hw, self.paths),
            "error": error,
        }

    def install(self) -> None:
        saved = current(self.hw, self.paths)
        config.load(self.path, self.require_root_owned)  # refuse to edit a bad file
        write(saved, self.path)
        guard.clear(self.paths)
        try:
            self.units.enable()
        except Exception as e:
            self.remove()
            raise X99Error(f"not installed, the settings did not apply at once: {e}") from e

    def remove(self) -> None:
        self.units.disable()
        write(None, self.path)
        guard.clear(self.paths)


def main() -> int:
    command = sys.argv[1:]
    hw = LinuxHardware()
    if command == ["confirm"]:
        guard.confirm(hw)
        return 0
    if command != ["apply"]:
        print("usage: x99oc-boot apply|confirm")
        return 2
    if watchdog.is_active():
        print("a stress test is running; nothing applied")
        return 0
    try:
        print(boot(hw))
    except X99Error as e:
        print(f"ERROR: {e}")
        return 1
    return 0
