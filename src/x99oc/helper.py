"""The root helper: named operations with validated arguments, one JSON line each.

The GUI starts it once through pkexec and writes requests to its stdin. It has no
generic MSR or file access, and nothing from a request is used as a path or command.
"""

import json
import subprocess
import sys
import traceback
from collections.abc import Callable
from dataclasses import asdict
from typing import IO, Protocol

from . import config, cpu, mailbox, power, powerlimit, service, tuner, watchdog
from .apply import APERF, MPERF, Request, apply, revert, set_power
from .errors import UnsupportedError, ValidationError, X99Error
from .guard import BOOT_ID
from .hw import Hardware, LinuxHardware
from .limits import VoltageRequest
from .state import Paths, load_stock, locked

PROTOCOL = 1
MAX_LINE = 4096
CONFLICTING_SERVICES = ("power-profiles-daemon", "tuned", "auto-cpufreq", "tlp")


class Stress(Protocol):
    def start(self, minutes: int, max_temp: int | None, test: str) -> None: ...
    def stop(self) -> None: ...
    def active(self) -> bool: ...
    def status(self) -> dict | None: ...


class SystemdStress:
    def __init__(self, hw: Hardware, paths: Paths):
        self.hw = hw
        self.paths = paths

    def start(self, minutes: int, max_temp: int | None, test: str) -> None:
        watchdog.start(self.hw, minutes, max_temp, self.paths, test)

    def stop(self) -> None:
        watchdog.stop()

    def active(self) -> bool:
        return watchdog.is_active()

    def status(self) -> dict | None:
        return watchdog.read_status(self.paths, self.hw.read(BOOT_ID))


class Tuning(Protocol):
    def start(self, plan: tuner.Plan) -> None: ...
    def cancel(self) -> None: ...


def running_services() -> list[str]:
    found = []
    for name in CONFLICTING_SERVICES:
        command = ["/usr/bin/systemctl", "is-active", "--quiet", f"{name}.service"]
        if subprocess.run(command).returncode == 0:
            found.append(name)
    return found


def _number(args: dict, name: str, kind: type) -> int | float | None:
    value = args.get(name)
    if value is None:
        return None
    allowed = (int,) if kind is int else (int, float)
    if type(value) not in allowed or value != value or abs(value) > 10**9:
        raise ValidationError(f"{name} must be a{'n integer' if kind is int else ' number'}")
    return value


def _flag(args: dict, name: str) -> bool | None:
    value = args.get(name)
    if value is not None and type(value) is not bool:
        raise ValidationError(f"{name} must be true or false")
    return value


def _text(args: dict, name: str) -> str | None:
    value = args.get(name)
    if value is not None and not (type(value) is str and value.isascii() and value.isalpha()):
        raise ValidationError(f"{name} must be a word")
    return value


def _only(args: object, *names: str) -> dict:
    if type(args) is not dict:
        raise ValidationError("arguments must be an object")
    unknown = set(args) - set(names)
    if unknown:
        raise ValidationError(f"unknown argument: {', '.join(sorted(unknown))}")
    return args


class Helper:
    def __init__(
        self,
        hw: Hardware,
        paths: Paths = Paths(),
        stress: Stress | None = None,
        services: Callable[[], list[str]] = running_services,
        load_config: Callable[[], config.Config] = config.load,
        boot_service: service.Service | None = None,
        tuning: Tuning | None = None,
    ):
        self.hw = hw
        self.paths = paths
        self.stress = stress or SystemdStress(hw, paths)
        self.services = services
        self.load_config = load_config
        self.service = boot_service or service.Service(hw, paths, service.SystemdUnits())
        self.tuning = tuning or tuner.Tuner(
            hw, watchdog.LinuxSystem(), tuner.SystemdControl(), self.service, paths, load_config
        )
        self._counters: dict[int, tuple[int, int]] = {}
        self.operations = {
            "status": self.status,
            "apply": self.apply,
            "set-power": self.set_power,
            "revert": self.revert,
            "stress-start": self.stress_start,
            "stress-stop": self.stress_stop,
            "install-service": self.install_service,
            "remove-service": self.remove_service,
            "tune-start": self.tune_start,
        }

    def call(self, op: object, args: object) -> object:
        if type(op) is not str or op not in self.operations:
            raise ValidationError(f"unknown operation: {op!r}")
        return self.operations[op](args)

    # Reading

    def status(self, args: object) -> dict:
        """`full` adds what changes only on request and needs mailbox reads."""
        args = _only(args, "full")
        result: dict = {"protocol": PROTOCOL, "telemetry": self._telemetry()}
        last = self.stress.status()
        if last and last.get("settings"):
            last = last | {
                "tested": watchdog.describe_settings(last["settings"]),
                "unreached": watchdog.describe_unreached(last),
                "low": watchdog.describe_low(last),
            }
        result["stress"] = {"active": self.stress.active(), "last": last}
        try:
            record, damaged = tuner.load(self.paths), None
        except X99Error as e:
            record, damaged = None, str(e)
        result["tune"] = {"active": tuner.active(self.paths), "record": record, "error": damaged}
        if _flag(args, "full"):
            result["system"] = self._system()
        return result

    def _telemetry(self) -> dict:
        hw = self.hw
        info = cpu.detect(hw)
        if not self._counters:
            self._counters = self._read_counters()
            hw.sleep(0.2)
        new = self._read_counters()
        mhz = []
        for c, (m0, a0) in self._counters.items():
            dm = (new[c][0] - m0) % (1 << 64)
            da = (new[c][1] - a0) % (1 << 64)
            mhz.append(round(info.base_ratio * 100 * da / dm) if dm else 0)
        self._counters = new
        result: dict = {"busy_mhz": mhz, "temperature_c": None, "limit_reasons": None}
        result["core_volts"] = cpu.core_volts(hw)
        try:
            result["temperature_c"] = watchdog.temperature(hw)
            result["limit_reasons"] = f"{hw.read_msr(0, 0x690):#010x}"
        except (X99Error, OSError, KeyError):
            pass  # not every supported CPU has these
        return result

    def _read_counters(self) -> dict[int, tuple[int, int]]:
        return {c: (self.hw.read_msr(c, MPERF), self.hw.read_msr(c, APERF)) for c in self.hw.cpus()}

    def _system(self) -> dict:
        hw = self.hw
        info = cpu.detect(hw)
        try:
            cfg, config_error = self.load_config(), None
        except ValidationError as e:
            cfg, config_error = config.Config(), str(e)
        with locked(self.paths):
            stock = load_stock(self.paths)
            ratios = cpu.read_ratios(hw, info)
            domains = {}
            for name, domain in (("core", mailbox.CORE), ("cache", mailbox.CACHE)):
                try:
                    data = mailbox.DomainData.decode(mailbox.transact(hw, mailbox.READ, domain))
                    domains[name] = {
                        "max_ratio": data.max_ratio,
                        "override": data.override,
                        "volts": round(data.target / 1024, 4),
                        "offset_mv": round(data.offset / 1.024, 1),
                    }
                except X99Error:
                    domains[name] = None
        stock_ratios = (
            cpu.unpack_ratios(stock.ratio_low, stock.ratio_high or 0, info.cores)
            if stock
            else ratios
        )
        snapshot = power.snapshot(hw)
        first = next(iter(snapshot.cpus.values()), None)
        described = self.service.describe()
        cpu0 = hw.cpus()[0]
        lockdown = "/sys/kernel/security/lockdown"
        driver = power.cpufreq(cpu0, "scaling_driver")
        return {
            "cpu": asdict(info) | {"tested": info.tested},
            "driver": hw.read(driver) if hw.exists(driver) else None,
            "lockdown": hw.read(lockdown) if hw.exists(lockdown) else None,
            "ratios": ratios,
            "stock_ratios": stock_ratios,
            "changed_since_boot": stock is not None,
            "mailbox": domains,
            "power_limits": powerlimit.describe(hw, powerlimit.read_raw(hw))
            if powerlimit.supported(info)
            else None,
            "power": {
                "mode": snapshot.mode,
                "turbo": None if snapshot.no_turbo is None else not snapshot.no_turbo,
                "governor": first and first.governor,
                "min_khz": first and first.min_khz,
                "max_khz": first and first.max_khz,
                "epb": first and first.epb,
                "governors": power.available_governors(hw, cpu0) if first else [],
                "lowest_khz": first and int(hw.read(power.cpufreq(cpu0, "cpuinfo_min_freq"))),
                "highest_khz": first and first.hw_max_khz,
            },
            "limits": asdict(cfg.limits),
            "voltage_target_allowed": cfg.allow_unverified_voltage_target,
            "config_error": config_error,
            "conflicting_services": self.services(),
            "service": described,
        }

    # Changing

    def _refuse_during_stress(self) -> None:
        if tuner.active(self.paths):
            raise X99Error("auto tuning is running; stop it first")
        if self.stress.active():
            raise X99Error("a stress test is running; stop it first")

    def apply(self, args: object) -> dict:
        args = _only(args, "ratios", "core", "cache", "power_limits", "experimental_ok")
        self._refuse_during_stress()
        info = cpu.detect(self.hw)
        if not info.tested and not _flag(args, "experimental_ok"):
            raise UnsupportedError("untested hardware: confirm that this is experimental")
        cfg = self.load_config()
        ratios = args.get("ratios")
        if ratios is not None and (
            type(ratios) is not list or not ratios or any(type(r) is not int for r in ratios)
        ):
            raise ValidationError("ratios must be a list of integers")
        voltages = {}
        for name in ("core", "cache"):
            if args.get(name) is None:
                continue
            wanted = _only(args[name], "override", "volts", "offset_mv")
            request = VoltageRequest(
                _flag(wanted, "override"),
                _number(wanted, "volts", float),
                _number(wanted, "offset_mv", float),
            )
            if (request.override or request.volts) and not cfg.allow_unverified_voltage_target:
                raise ValidationError(
                    "voltage targets are disabled: their unit is unconfirmed "
                    "(see [voltage] in /etc/x99oc.conf)"
                )
            voltages[name] = request
        wanted_limits = None
        if args.get("power_limits") is not None:
            given = _only(args["power_limits"], *powerlimit.FIELDS)
            wanted_limits = powerlimit.LimitRequest(
                **{name: _number(given, name, int) for name in powerlimit.FIELDS}
            )
        if ratios is None and not voltages and not wanted_limits:
            raise ValidationError("nothing to apply")
        request = Request(ratios, **voltages, power_limits=wanted_limits)
        measured = apply(self.hw, request, self.paths, cfg.limits)
        return {"measured_mhz": None if measured is None else round(measured)}

    def set_power(self, args: object) -> dict:
        args = _only(args, "governor", "mode", "turbo", "min_khz", "max_khz", "epb")
        self._refuse_during_stress()
        request = power.PowerRequest(
            governor=_text(args, "governor"),
            mode=_text(args, "mode"),
            turbo=_flag(args, "turbo"),
            min_khz=_number(args, "min_khz", int),
            max_khz=_number(args, "max_khz", int),
            epb=_number(args, "epb", int),
        )
        set_power(self.hw, request, self.paths)
        return {}

    def revert(self, args: object) -> dict:
        _only(args)
        self.tuning.cancel()
        if self.stress.active():
            self.stress.stop()
        return {"reverted": revert(self.hw, self.paths)}

    def stress_start(self, args: object) -> dict:
        args = _only(args, "minutes", "max_temp", "test")
        minutes = _number(args, "minutes", int)
        if minutes not in watchdog.PRESETS_MIN:
            raise ValidationError(f"minutes must be one of {watchdog.PRESETS_MIN}")
        test = _text(args, "test") or "all"
        if test not in watchdog.TESTS:
            raise ValidationError(f"test must be one of {tuple(watchdog.TESTS)}")
        if tuner.active(self.paths):
            raise X99Error("auto tuning is running; stop it first")
        self.stress.start(minutes, _number(args, "max_temp", int), test)
        return {}

    def stress_stop(self, args: object) -> dict:
        _only(args)
        self.tuning.cancel()
        if self.stress.active():
            self.stress.stop()
        return {}

    def install_service(self, args: object) -> dict:
        args = _only(args, "experimental_ok")
        self._refuse_during_stress()
        if not cpu.detect(self.hw).tested and not _flag(args, "experimental_ok"):
            raise UnsupportedError("untested hardware: confirm that this is experimental")
        self.service.install()
        return {}

    def tune_start(self, args: object) -> dict:
        numbers = ("ratio", "max_ratio", "offset_limit_mv", "start_offset_mv", "max_temp")
        numbers += ("max_hours", "max_crashes")
        args = _only(args, "goal", *numbers, *powerlimit.FIELDS, "save", "experimental_ok")
        self._refuse_during_stress()
        if not cpu.detect(self.hw).tested and not _flag(args, "experimental_ok"):
            raise UnsupportedError("untested hardware: confirm that this is experimental")
        values = {name: _number(args, name, int) for name in numbers}
        missing = [name for name, value in values.items() if value is None]
        if missing:
            raise ValidationError(f"missing: {', '.join(missing)}")
        for name in powerlimit.FIELDS:
            values[name] = _number(args, name, int) or 0
        plan = tuner.Plan(_text(args, "goal"), save=bool(_flag(args, "save")), **values)
        self.tuning.start(plan)
        return {}

    def remove_service(self, args: object) -> dict:
        _only(args)
        self.service.remove()
        return {}


def handle(helper: Helper, line: str) -> dict:
    ident = None
    try:
        if len(line) > MAX_LINE:
            raise ValidationError("request is too long")
        try:
            request = json.loads(line)
            ident = request["id"]
            op, args = request["op"], request.get("args", {})
        except (ValueError, KeyError, TypeError, RecursionError) as e:
            raise ValidationError("malformed request") from e
        return {"id": ident, "ok": True, "result": helper.call(op, args)}
    except X99Error as e:
        return {"id": ident, "ok": False, "error": str(e)}
    except Exception as e:
        traceback.print_exc()
        return {"id": ident, "ok": False, "error": f"{type(e).__name__}: {e}"}


def serve(helper: Helper, requests: IO[str], replies: IO[str]) -> None:
    """Until stdin closes, which happens when the GUI exits."""
    while line := requests.readline(MAX_LINE + 2):
        try:
            replies.write(json.dumps(handle(helper, line)) + "\n")
            replies.flush()
        except BrokenPipeError:
            return


def main() -> None:
    serve(Helper(LinuxHardware()), sys.stdin, sys.stdout)


def stop_main() -> None:
    """Ends a tuning run or stress test and does nothing else. Arguments are ignored."""
    try:
        tuner.linux_tuner(LinuxHardware()).cancel()
    finally:
        if watchdog.is_active():
            watchdog.stop()


if __name__ == "__main__":
    main()
