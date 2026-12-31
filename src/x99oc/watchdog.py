"""Stress test with automatic abort and revert.

Runs as root in a transient systemd unit, so it does not depend on the GUI or a
terminal. `run` monitors stress-ng. `post` is the unit's ExecStopPost and reverts
if `run` ended without recording a result.
"""

import argparse
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from statistics import mean, median
from typing import Protocol

from . import cpu, mailbox, powerlimit
from .apply import APERF, MPERF, revert
from .errors import ValidationError, X99Error
from .guard import BOOT_ID
from .hw import Hardware, LinuxHardware
from .state import Paths, load_stock, locked, write_durably

UNIT = "x99oc-stress"
TUNE_UNIT = "x99oc-tune"  # runs `run` in its own process
PRESETS_MIN = (1, 10, 60)
# Each phase runs for the whole preset. Only stressors that check their results are used:
# stress-ng's --cache does not, and --memcpy stays inside L1. stream's arrays exceed L3,
# so it exercises the ring, L3 and RAM.
PHASES = {
    "cpu": ["--cpu", "0", "--cpu-method", "matrixprod"],
    "cache": ["--stream", "0"],
    # One or two threads at a time, pinned, to reach the turbo ratios for few active cores.
    "light": ["--cpu-method", "matrixprod"],
}
TESTS = {
    "all": ("cpu", "cache", "light"),
    "both": ("cpu", "cache"),
    "cpu": ("cpu",),
    "cache": ("cache",),
    "light": ("light",),
}
MIN_SLOT_S = 3
DEFAULT_LIMIT_C = 80
HIGHEST_LIMIT_C = 90
TJMAX_MARGIN_C = 5
DOMAINS = (("core", mailbox.CORE), ("cache", mailbox.CACHE))
TEMPERATURE_TARGET = 0x1A2
THERM_STATUS = 0x19C
PACKAGE_THERM_STATUS = 0x1B1
UNFINISHED = ("starting", "running")
WARMUP_S = 5
CLOCK_TOLERANCE_MHZ = 50  # half a ratio step
LOW_CLOCK_SHARE = 0.05  # more than this much of an all-core load below the ratio: not held
MACHINE_CHECK = re.compile(
    r"\[Hardware Error\]|machine check events logged|machine check exception", re.IGNORECASE
)


class Unstable(X99Error):
    """The settings under test failed, as opposed to the test itself."""


class Process(Protocol):
    def poll(self) -> int | None: ...
    def kill(self) -> None: ...


class System(Protocol):
    """What the watchdog needs besides the hardware."""

    def start_stress(
        self, phase: str, seconds: int, log: Path, cpus: list[int] | None = None
    ) -> Process:
        """`cpus`: load only these, one thread each."""
        ...

    def kernel_mark(self) -> str:
        """A position in the kernel log."""
        ...

    def kernel_lines(self, mark: str) -> list[str]:
        """Kernel messages after the mark."""
        ...


def kill_unit_processes(
    membership: Path = Path("/proc/self/cgroup"), root: Path = Path("/sys/fs/cgroup")
) -> None:
    """Kill every other process in the watchdog or tuner unit. Does nothing outside them."""
    path = membership.read_text().strip().rpartition("::")[2]
    for name in (UNIT, TUNE_UNIT):
        unit, found, _ = path.partition(f"/{name}.service")
        if found:
            break
    else:
        return
    for procs in (root / f"{unit}/{name}.service".lstrip("/")).rglob("cgroup.procs"):
        for pid in map(int, procs.read_text().split()):
            if pid != os.getpid():
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


class LinuxProcess:
    def __init__(self, popen: subprocess.Popen):
        self.popen = popen

    def poll(self) -> int | None:
        return self.popen.poll()

    def kill(self) -> None:
        """End stress-ng and its workers, which outlive a killed parent."""
        try:
            os.killpg(self.popen.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        kill_unit_processes()
        self.popen.wait()


class LinuxSystem:
    STRESS_NG = "/usr/bin/stress-ng"
    JOURNALCTL = "/usr/bin/journalctl"

    def start_stress(
        self, phase: str, seconds: int, log: Path, cpus: list[int] | None = None
    ) -> Process:
        command = [self.STRESS_NG, *PHASES[phase], "--verify"]
        if cpus:
            command += ["--cpu", str(len(cpus)), "--taskset", ",".join(map(str, cpus))]
        command += ["--metrics-brief", "--timeout", f"{seconds}s"]
        with open(log, "w") as out:
            popen = subprocess.Popen(
                command,
                stdout=out,
                stderr=subprocess.STDOUT,
                cwd=log.parent,
                start_new_session=True,
            )
        return LinuxProcess(popen)

    def kernel_mark(self) -> str:
        out = self._journal("-n", "0", "--show-cursor")
        _, found, cursor = out.partition("-- cursor: ")
        if not found:
            raise X99Error("cannot read the kernel log, so machine checks cannot be detected")
        return cursor.strip()

    def kernel_lines(self, mark: str) -> list[str]:
        return self._journal(f"--after-cursor={mark}", "-o", "cat").splitlines()

    def _journal(self, *args: str) -> str:
        command = [self.JOURNALCTL, "-k", "-q", "--no-pager", *args]
        return subprocess.run(
            command, capture_output=True, text=True, check=True, timeout=10
        ).stdout


def status_file(paths: Paths) -> Path:
    return paths.state / "stress.json"  # on disk, so that it outlives a panic


def read_status(paths: Paths, boot_id: str | None = None) -> dict | None:
    """With `boot_id`, a test left unfinished by another boot reads as crashed."""
    try:
        status = json.loads(status_file(paths).read_text())
    except (FileNotFoundError, ValueError):
        return None
    if boot_id and status.get("boot_id") != boot_id and status.get("state") in UNFINISHED:
        status |= {"state": "crashed", "reason": "the computer went down during this test"}
    return status


def write_status(paths: Paths, status: dict) -> None:
    write_durably(status_file(paths), json.dumps(status))


def describe_light(clocks: dict) -> str:
    """Measured clocks under light load, to show whether the higher ratios were reached."""
    return ", ".join(f"{n} active: {mhz} MHz" for n, mhz in clocks.items())


def unreached(ratios: list[int], light_mhz: dict) -> list[int]:
    """Active-core counts whose higher ratio the measured clock never showed."""
    return [
        n
        for n, ratio in enumerate(ratios, 1)
        if ratio > ratios[-1] and light_mhz.get(str(n), 0) < ratio * 100 - CLOCK_TOLERANCE_MHZ
    ]


def describe_unreached(status: dict) -> str | None:
    """Warning for a light load that ran below the ratios it was meant to test."""
    if status.get("state") != "passed" or status.get("test") not in ("all", "light"):
        return None
    ratios = status["settings"]["ratios"]
    missed = unreached(ratios, status.get("light_mhz") or {})
    if not missed:
        return None
    cases = ", ".join(f"{ratios[n - 1]}x with {n} active" for n in missed)
    return f"NOT tested, the clock stayed below: {cases}"


def describe_settings(settings: dict) -> str:
    """What was under test, in words."""
    ratios = settings["ratios"]
    if len(set(ratios)) == 1:
        parts = [f"{ratios[0]}x on all cores"]
    else:
        parts = ["ratios " + " ".join(f"{r}x" for r in ratios)]
    for (name, _), raw in zip(DOMAINS, settings.get("mailbox") or [], strict=False):
        data = mailbox.DomainData.decode(raw)
        if data.target:
            mode = "override" if data.override else "adaptive"
            parts.append(f"{name} {mode} {data.target / 1024:.3f} V")
        if data.offset:
            parts.append(f"{name} offset {data.offset / 1.024:.0f} mV")
    if limits := settings.get("limits"):
        parts.append(f"limits {limits['long_w']}/{limits['short_w']} W, {limits['current_a']} A")
    return ", ".join(parts)


def clock_held(status: dict) -> bool:
    """Whether the all-core ratio was what ran, apart from brief dips."""
    return status.get("low_s", 0) <= LOW_CLOCK_SHARE * status.get("sampled_s", 0)


def describe_low(status: dict) -> str | None:
    """How long the all-core load ran below the ratio set."""
    if not status.get("low_s"):
        return None
    ratio = status["settings"]["ratios"][-1]
    text = f"below {ratio * 100} MHz for {status['low_s']} of {status['sampled_s']} s"
    return text if clock_held(status) else f"{text}: {ratio}x was NOT held"


def tjmax(hw: Hardware) -> int:
    value = (hw.read_msr(0, TEMPERATURE_TARGET) >> 16) & 0xFF
    if not value:
        raise X99Error("TjMax reads as 0, so temperatures cannot be monitored")
    return value


def temperature_limit(hw: Hardware, requested: int | None = None) -> int:
    highest = min(HIGHEST_LIMIT_C, tjmax(hw) - TJMAX_MARGIN_C)
    if requested is None:
        return min(DEFAULT_LIMIT_C, highest)
    if not 30 <= requested <= highest:
        raise ValidationError(f"temperature limit must be 30 to {highest} C")
    return requested


def temperature(hw: Hardware) -> int:
    """The hottest of the package and every core."""
    top = tjmax(hw)
    below = [(hw.read_msr(c, THERM_STATUS) >> 16) & 0x7F for c in hw.cpus()]
    below.append((hw.read_msr(0, PACKAGE_THERM_STATUS) >> 16) & 0x7F)
    return top - min(below)


def physical_cpus(hw: Hardware) -> list[int]:
    """One logical CPU for each physical core."""
    cores: dict[tuple[int, int], int] = {}
    for c in hw.cpus():
        topology = f"/sys/devices/system/cpu/cpu{c}/topology"
        package = int(hw.read(f"{topology}/physical_package_id"))
        cores.setdefault((package, int(hw.read(f"{topology}/core_id"))), c)
    return [cores[key] for key in sorted(cores)]


def light_slots(
    cpus: list[int], ratios: list[int], counts: tuple[int, ...] | None = None
) -> list[list[int]]:
    """Which CPUs to load, in turn, so that every core runs at each higher ratio.

    `counts`: how many cores to load at once. By default those with a ratio above
    the all-core one, or else 1 and 2.
    """
    cores = len(cpus)
    counts = counts or [n for n in range(1, cores) if ratios[n - 1] > ratios[-1]]
    counts = counts or [n for n in (1, 2) if n < cores] or [1]
    return [
        [cpus[(start + i) % cores] for i in range(n)]
        for n in counts
        for start in range(0, cores, n)
    ]


def _counters(hw: Hardware, cpus: list[int] | None = None) -> dict[int, tuple[int, int]]:
    cpus = cpus or hw.cpus()
    return {c: (hw.read_msr(c, MPERF), hw.read_msr(c, APERF)) for c in cpus}


def _busy_mhz(base_ratio: int, old: dict, new: dict) -> float:
    clocks = []
    for c, (m0, a0) in old.items():
        dm = (new[c][0] - m0) % (1 << 64)
        if dm:
            clocks.append(base_ratio * 100 * ((new[c][1] - a0) % (1 << 64)) / dm)
    return median(clocks) if clocks else 0.0


def _settings(hw: Hardware, paths: Paths, info: cpu.CpuInfo) -> dict:
    """What is being tested, so that a saved ratio can be shown as tested or not."""
    with locked(paths):
        settings: dict = {"ratios": cpu.read_ratios(hw, info)}
        try:
            settings["mailbox"] = [mailbox.transact(hw, mailbox.READ, d) for _, d in DOMAINS]
        except X99Error:
            settings["mailbox"] = None
        stock = load_stock(paths)
        if stock and stock.limits:
            now = powerlimit.read_raw(hw)
            if now != stock.limits:  # worth saying only when raised or lowered
                settings["limits"] = powerlimit.describe(hw, now)
    return settings


def run(
    hw: Hardware,
    system: System,
    minutes: int,
    max_temp: int | None = None,
    paths: Paths = Paths(),
    heartbeat: Callable[[], None] = lambda: None,
    stop_requested: Callable[[], bool] = lambda: False,
    test: str = "cpu",
    counts: tuple[int, ...] | None = None,
) -> dict:
    status: dict = {"state": "running", "minutes": minutes, "elapsed_s": 0, "test": test}
    status |= {"temp_c": None, "peak_c": None, "avg_mhz": None, "reason": None, "revert": None}
    process = None
    try:
        status["boot_id"] = hw.read(BOOT_ID)
        write_status(paths, status)
        if minutes not in PRESETS_MIN:
            raise ValidationError(f"duration must be one of {PRESETS_MIN} minutes")
        limit = status["limit_c"] = temperature_limit(hw, max_temp)
        info = cpu.detect(hw)
        status["settings"] = _settings(hw, paths, info)
        mark = system.kernel_mark()
        status["temp_c"] = status["peak_c"] = temperature(hw)
        if status["temp_c"] >= limit:
            raise X99Error(f"already {status['temp_c']} C before starting (limit {limit} C)")
        if test not in TESTS:
            raise ValidationError(f"test must be one of {tuple(TESTS)}")
        seconds = minutes * 60
        clocks: list[tuple[float, float]] = []
        total = 0.0
        light: dict[int, list[float]] = {}  # clock samples per number of loaded cores
        slots: list[tuple[str, list[int] | None, int]] = []
        for phase in TESTS[test]:
            if phase != "light":
                slots.append((phase, None, seconds))
                continue
            groups = light_slots(physical_cpus(hw), status["settings"]["ratios"], counts)
            each = max(MIN_SLOT_S, seconds // len(groups))
            slots += [(phase, group, each) for group in groups]
        for phase, loaded, duration in slots:
            status["phase"] = phase
            status["light_cpus"] = loaded
            log = paths.run / f"stress-{phase}.log"
            write_status(paths, status)  # before the load: it may be what crashes
            start = hw.monotonic()
            process = system.start_stress(phase, duration, log, loaded)
            counters = _counters(hw, loaded)
            while True:
                heartbeat()
                hw.sleep(1)
                if stop_requested():
                    status["state"] = "stopped"
                    break
                elapsed = hw.monotonic() - start
                now = temperature(hw)
                status |= {"elapsed_s": round(total + elapsed), "temp_c": now}
                status["peak_c"] = max(status["peak_c"], now)
                if now >= limit:
                    raise Unstable(f"temperature reached {now} C (limit {limit} C)")
                code = process.poll()
                # Sample the clock only while the load is still running.
                if code is None:
                    new = _counters(hw, loaded)
                    mhz = _busy_mhz(info.base_ratio, counters, new)
                    counters = new
                    if loaded:
                        light.setdefault(len(loaded), []).append(mhz)
                        status["light_mhz"] = {str(n): round(mean(v)) for n, v in light.items()}
                    else:
                        if elapsed > WARMUP_S:
                            floor = status["settings"]["ratios"][-1] * 100 - CLOCK_TOLERANCE_MHZ
                            status["sampled_s"] = status.get("sampled_s", 0) + 1
                            status["low_s"] = status.get("low_s", 0) + (mhz < floor)
                        # The average is of the first phase alone.
                        if phase == TESTS[test][0]:
                            clocks.append((elapsed, mhz))
                            steady = [m for t, m in clocks if t > WARMUP_S]
                            status["avg_mhz"] = round(mean(steady or [m for _, m in clocks]))
                errors = [x for x in system.kernel_lines(mark) if MACHINE_CHECK.search(x)]
                if errors:
                    raise Unstable(f"machine check: {errors[0]}")
                output = log.read_text(errors="replace") if log.exists() else ""
                if "fail:" in output:
                    line = next(x for x in output.splitlines() if "fail:" in x)
                    raise Unstable(f"stress-ng reported a failure: {line.strip()}")
                if code is not None:
                    if stop_requested():
                        status["state"] = "stopped"
                    elif code != 0:
                        raise Unstable(f"stress-ng failed with exit code {code}")
                    elif elapsed < duration - min(5, duration / 2):
                        raise Unstable(f"stress-ng ended early, after {elapsed:.0f} s")
                    break
                if elapsed > duration + 60:
                    raise Unstable("stress-ng did not stop on time")
                write_status(paths, status)
            process.kill()  # also ends workers that outlived the parent
            total += hw.monotonic() - start
            if status["state"] == "stopped":
                break
        if status["state"] == "running":
            status["state"] = "passed"
    except Exception as e:
        # Remove the load before anything else, then restore stock.
        if process:
            process.kill()
        status |= {"state": "aborted", "reason": str(e), "revert": _try_revert(hw, paths)}
        status["unstable"] = isinstance(e, Unstable)
    finally:
        if process:
            process.kill()
    write_status(paths, status)
    return status


def post(hw: Hardware, paths: Paths = Paths()) -> None:
    try:
        status = read_status(paths)
    except OSError:
        status = None
    if status is None and status_file(paths).exists():
        status = {"state": "running"}  # unreadable: assume the worst
    if status is None or status.get("state") not in UNFINISHED:
        return
    status |= {"state": "aborted", "reason": "the watchdog ended without recording a result"}
    status["revert"] = _try_revert(hw, paths)
    write_status(paths, status)


def post_unit(hw: Hardware, paths: Paths = Paths()) -> None:
    """The load goes first: systemd may run this while stress-ng is still alive."""
    kill_unit_processes()
    post(hw, paths)


def _try_revert(hw: Hardware, paths: Paths) -> str:
    try:
        return "reverted to stock" if revert(hw, paths) else "nothing had been changed"
    except Exception as e:
        return f"REVERT FAILED, reboot: {e}"


def unit_command(run_args: list[str], post_args: list[str], user: bool = False) -> list[str]:
    """systemd-run arguments for the watchdog unit. `user` is for testing without root."""
    source = str(Path(__file__).resolve().parent.parent)
    properties = [
        "KillMode=mixed",  # stop signals the watchdog only, which then ends stress-ng
        "WatchdogSec=30",  # a hung watchdog is killed, and ExecStopPost reverts
        "NotifyAccess=main",
        "ExecStopPost=" + shlex.join(post_args),
    ]
    if not user:
        properties.append("Nice=-10")
    command = ["/usr/bin/systemd-run", f"--unit={UNIT}", "--collect", "--service-type=exec"]
    command += ["--user"] if user else []
    command += [f"--setenv=PYTHONPATH={source}"]
    command += [f"--property={p}" for p in properties]
    return command + run_args


def is_active() -> bool:
    """True until the unit has finished, including its ExecStopPost."""
    command = ["/usr/bin/systemctl", "show", "--property=ActiveState", "--value", UNIT]
    state = subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()
    return state not in ("inactive", "failed")


def stop() -> None:
    subprocess.run(["/usr/bin/systemctl", "stop", UNIT], check=True)


def start(
    hw: Hardware,
    minutes: int,
    max_temp: int | None = None,
    paths: Paths = Paths(),
    test: str = "all",
) -> None:
    if test not in TESTS:
        raise ValidationError(f"test must be one of {tuple(TESTS)}")
    if minutes not in PRESETS_MIN:
        raise ValidationError(f"duration must be one of {PRESETS_MIN} minutes")
    limit = temperature_limit(hw, max_temp)
    if is_active():
        raise X99Error("a stress test is already running")
    # Written before launch, so that `post` reverts even if `run` dies at once.
    write_status(paths, {"state": "starting", "boot_id": hw.read(BOOT_ID)})
    module = [sys.executable, "-B", "-P", "-m", "x99oc.watchdog"]
    run_args = module + ["run", "--minutes", str(minutes), "--max-temp", str(limit)]
    run_args += ["--test", test]
    try:
        subprocess.run(unit_command(run_args, module + ["post"]), check=True)
    except (OSError, subprocess.CalledProcessError) as e:
        write_status(paths, {"state": "aborted", "reason": f"could not start the unit: {e}"})
        raise X99Error(f"could not start the stress test: {e}") from e


def notify_systemd() -> None:
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(b"WATCHDOG=1", address)


def serve(
    hw: Hardware, system: System, minutes: int, max_temp: int | None, paths: Paths, test: str
) -> dict:
    """`run` with systemd's heartbeat and stop signal."""
    stopping: list[int] = []
    signal.signal(signal.SIGTERM, lambda number, frame: stopping.append(number))
    return run(hw, system, minutes, max_temp, paths, notify_systemd, lambda: bool(stopping), test)


def main() -> None:
    parser = argparse.ArgumentParser(description="Internal: run by the systemd unit.")
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run")
    runner.add_argument("--minutes", type=int, required=True)
    runner.add_argument("--max-temp", type=int)
    runner.add_argument("--test", choices=TESTS, default="all")
    commands.add_parser("post")
    args = parser.parse_args()
    if args.command == "post":
        post_unit(LinuxHardware())
    else:
        serve(LinuxHardware(), LinuxSystem(), args.minutes, args.max_temp, Paths(), args.test)


if __name__ == "__main__":
    main()
