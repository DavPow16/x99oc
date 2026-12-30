"""An in-memory E5-1680 v3 for tests and for running the GUI without root.

It models behaviour seen on an E5-1680 v3: new ratios need the 0x1AF semaphore,
Linux rereads the maximum only on an intel_pstate mode change, and that change
resets the power settings. It is a model, not evidence about real hardware.
"""

import time
from contextlib import contextmanager

from . import cpu, mailbox, power
from .errors import UnsupportedError
from .limits import Limits

STOCK_RATIOS = 0x2323232323242626
BOOT_ID = "/proc/sys/kernel/random/boot_id"


class FakeHardware:
    def __init__(self, cores: int = 8, model: int = 0x3F, mode: str = "passive"):
        self.cores = cores
        self.model = model
        self.threads = cores * 2
        self.base = 32
        self.msr = {
            0xCE: 1 << 28 | self.base << 8,
            0x194: 0xE0000,
            0x1AD: STOCK_RATIOS,
            0x1AE: 0x2323232323232323,
            0x1AF: 0x2323,
            0x19C: 50 << 16,  # temperatures read TjMax - 50
            0x1B1: 48 << 16,
            0x1A2: 89 << 16,
            0x690: 0,
            # As read on the X99: 1/8 W units, 140/168 W, 175 A, nothing locked.
            0x606: 0xA0E03,
            0x610: 0x0007854000158460,
            0x601: 0x10141400000578,
        }
        self.domains = {mailbox.CORE: 0, mailbox.CACHE: 0}  # as read on the X99 at stock
        self.mailbox_reply = 0
        self.mailbox_status = 0  # set non-zero to make the mailbox fail
        self.mailbox_stuck = False
        self.lockdown = False
        self.ignore_new_ratios = False
        self.capped = False  # set by writing max ratio 0 over a non-zero one
        self.fail_writes: set = set()  # MSR numbers or sysfs paths
        self.writes: list[tuple] = []  # ("msr", cpu, reg, value) or ("sysfs", path, value)
        self.active_ratios = self._ratio_bytes()
        self.linux_max = max(self.active_ratios) * 100_000
        self.clock = 0.0
        self.counters = {c: [0, 0] for c in range(self.threads)}  # MPERF, APERF
        self.loaded = False
        self.load_cores: int | None = None  # None: a load uses every core
        self.boot_id = "boot-1"
        self.sys: dict[str, str] = {power.PSTATE: mode, power.NO_TURBO: "0"}
        self._reset_power()

    def reboot(self, boot_id: str) -> None:
        """Hardware settings return to stock; files on disk are the caller's business."""
        mode = self.sys[power.PSTATE]
        self.__init__(self.cores, self.model, mode)
        self.boot_id = boot_id

    def cpus(self) -> list[int]:
        return list(range(self.threads))

    def read_msr(self, cpu_: int, reg: int) -> int:
        if reg == mailbox.MSR:
            return mailbox.BUSY if self.mailbox_stuck else self.mailbox_reply
        if reg == 0x199:
            return max(self.active_ratios) << 8
        if reg == 0x198:
            # 1.120 V plus the core offset, as measured on the X99 under load.
            offset = mailbox.DomainData.decode(self.domains[mailbox.CORE]).offset
            volts = round((1.120 + offset / 1024) * 8192)
            return volts << 32 | max(self.active_ratios) << 8
        if reg in (0xE7, 0xE8):
            return self.counters[cpu_][reg - 0xE7]
        return self.msr[reg]

    def write_msr(self, cpu_: int, reg: int, value: int) -> None:
        if self.lockdown:
            raise UnsupportedError("MSR write refused (kernel lockdown)")
        if reg in self.fail_writes:
            raise OSError(f"injected failure writing MSR {reg:#x}")
        self.writes.append(("msr", cpu_, reg, value))
        if reg == mailbox.MSR:
            self._mailbox(value)
        elif reg == cpu.TURBO_SEMAPHORE_HSW:
            if value & (1 << 63) and not self.ignore_new_ratios:
                self.active_ratios = self._ratio_bytes()
            self.msr[reg] = value & ~(1 << 63)
        else:
            self.msr[reg] = value

    def read(self, path: str) -> str:
        if path == "/proc/cpuinfo":
            return "".join(
                f"processor\t: {c}\nvendor_id\t: GenuineIntel\ncpu family\t: 6\n"
                f"model\t\t: {self.model}\nmodel name\t: Intel(R) Xeon(R) CPU E5-1680 v3\n"
                f"physical id\t: 0\ncpu cores\t: {self.cores}\n\n"
                for c in self.cpus()
            )
        if path == "/proc/cmdline":
            return "quiet"
        if path == BOOT_ID:
            return self.boot_id
        if path.endswith("cpuinfo_max_freq"):
            return str(self.linux_max)
        if path.endswith("topology/physical_package_id"):
            return "0"
        if path.endswith("topology/core_id"):
            return str(int(path.split("/")[-3].removeprefix("cpu")) % self.cores)
        return self.sys[path]

    def write(self, path: str, value: str) -> None:
        if path in self.fail_writes:
            raise OSError(f"injected failure writing {path}")
        if path not in self.sys:
            raise FileNotFoundError(path)
        self.writes.append(("sysfs", path, value))
        if path == power.PSTATE:
            if value != self.sys[path]:
                self.sys[path] = value
                self.linux_max = max(self.active_ratios) * 100_000
                self._reset_power()
            return
        if path.endswith("scaling_governor"):
            available = self.sys[path.replace("scaling_governor", "scaling_available_governors")]
            if value not in available.split():
                raise OSError(f"invalid governor {value}")
        self.sys[path] = value

    def exists(self, path: str) -> bool:
        return path in self.sys or path.endswith("cpuinfo_max_freq")

    def sleep(self, seconds: float) -> None:
        self.clock += seconds
        ratio = self.base
        if self.sys[power.NO_TURBO] == "0":
            ratio = self.active_ratios[(self.load_cores or self.cores) - 1 if self.loaded else 0]
            limit = mailbox.DomainData.decode(self.domains[mailbox.CORE]).max_ratio
            ratio = min(ratio, limit or ratio)
            if self.capped:
                ratio = min(ratio, max(cpu.unpack_ratios(STOCK_RATIOS, 0, 8)))
        ticks = int(seconds * self.base * 100_000_000)
        for counter in self.counters.values():
            counter[0] += ticks
            counter[1] += ticks * ratio // self.base

    def monotonic(self) -> float:
        return self.clock

    @contextmanager
    def load(self):
        self.loaded, self.load_cores = True, None
        try:
            yield
        finally:
            self.loaded = False

    def _ratio_bytes(self) -> list[int]:
        high = self.msr[0x1AE] if self.cores > 8 else 0
        return cpu.unpack_ratios(self.msr[0x1AD], high, self.cores)

    def _reset_power(self) -> None:
        active = self.sys[power.PSTATE] == "active"
        governors = "performance powersave" + ("" if active else " schedutil ondemand")
        self.sys[power.NO_TURBO] = "0"
        for c in range(self.threads):
            values = {
                "scaling_governor": "powersave" if active else "schedutil",
                "scaling_available_governors": governors,
                "scaling_driver": "intel_pstate" if active else "intel_cpufreq",
                "scaling_min_freq": "1200000",
                "scaling_max_freq": str(self.linux_max),
                "cpuinfo_min_freq": "1200000",
            }
            for name, value in values.items():
                self.sys[power.cpufreq(c, name)] = value
            self.sys[power.epb_path(c)] = "6"

    def _mailbox(self, value: int) -> None:
        command = (value >> 32) & 0xFF
        domain = (value >> 40) & 0xFF
        if self.mailbox_status or domain not in self.domains:
            self.mailbox_reply = (self.mailbox_status or 1) << 32
            return
        if command == mailbox.WRITE:
            if domain == mailbox.CORE and self.domains[domain] & 0xFF and not value & 0xFF:
                self.capped = True  # as seen on the X99
            self.domains[domain] = value & 0xFFFFFFFF
        self.mailbox_reply = self.domains[domain]


class FakeProcess:
    def __init__(self, hw: FakeHardware, seconds: float, exit_code: int, cores: int | None):
        self.hw = hw
        self.end = hw.clock + seconds
        self.exit_code = exit_code
        self.killed = False
        hw.loaded = True
        hw.load_cores = cores

    def poll(self) -> int | None:
        if self.killed or self.hw.clock >= self.end:
            self.hw.loaded = False
            return -9 if self.killed else self.exit_code
        return None

    def kill(self) -> None:
        self.killed = True
        self.hw.loaded = False


class FakeSystem:
    """Stands in for stress-ng and the kernel log."""

    def __init__(self, hw: FakeHardware):
        self.hw = hw
        self.exit_code = 0
        self.duration: float | None = None  # set to end before the requested time
        self.output = ""
        self.kernel: list[str] = []
        self.process: FakeProcess | None = None
        self.phases: list[str] = []
        self.loads: list[list[int] | None] = []

    def start_stress(self, phase, seconds, log, cpus=None):
        self.phases.append(phase)
        self.loads.append(cpus)
        log.write_text(self.output)
        duration = seconds if self.duration is None else self.duration
        self.process = FakeProcess(self.hw, duration, self.exit_code, cpus and len(cpus))
        return self.process

    def kernel_mark(self) -> str:
        return str(len(self.kernel))

    def kernel_lines(self, mark: str) -> list[str]:
        return self.kernel[int(mark) :]


class FakeStress:
    """A stress test that advances with the helper's status calls."""

    def __init__(self):
        self.result: dict | None = None
        self.started: float | None = None

    def start(self, minutes: int, max_temp: int | None, test: str) -> None:
        self.started = time.monotonic()
        self.result = {"state": "running", "minutes": minutes, "test": test}
        self.result["limit_c"] = max_temp or 80

    def stop(self) -> None:
        if self.started is not None:
            self.result = self.status() | {"state": "stopped"}
            self.started = None

    def active(self) -> bool:
        self.status()
        return self.started is not None

    def status(self) -> dict | None:
        if self.started is not None and self.result:
            elapsed = time.monotonic() - self.started
            self.result |= {
                "elapsed_s": round(elapsed),
                "temp_c": 55,
                "peak_c": 57,
                "avg_mhz": 3500,
            }
            if elapsed >= self.result["minutes"] * 60:
                self.result["state"] = "passed"
                self.started = None
        return self.result


class FakeUnits:
    def __init__(self, boot):
        self.boot = boot
        self.is_enabled = False

    def enabled(self) -> bool:
        return self.is_enabled

    def enable(self) -> None:
        self.is_enabled = True
        self.boot()

    def disable(self) -> None:
        self.is_enabled = False


class FakeControl:
    """Stands in for systemd during auto tuning."""

    def __init__(self):
        self.enabled = False
        self.stopping = False  # the computer is shutting down
        self.recovery = False

    def enable(self) -> None:
        self.enabled = True

    def disable(self) -> None:
        self.enabled = False

    def stop_unit(self) -> None:
        pass

    def shutting_down(self) -> bool:
        return self.stopping

    def prepare_recovery(self) -> str:
        self.recovery = True
        return "fake recovery"

    def restore_recovery(self) -> None:
        self.recovery = False


class FakeTuning:
    """For the GUI: the real search, with one made-up result every few seconds.

    Ratios above 40 need 10 mV of offset for each step, and undervolts below -40 mV fail.
    """

    STEP_S = 3

    def __init__(self, hw: FakeHardware, paths):
        self.hw = hw
        self.paths = paths
        self.since = 0.0

    def start(self, plan) -> None:
        from . import tuner

        tuner.validate(plan, self.hw, Limits(), self.paths)
        tuner.save(self.paths, tuner.new_record(self.hw, plan, time.time()))
        self.since = time.monotonic()

    def cancel(self) -> None:
        from . import tuner

        if tuner.active(self.paths):
            record = tuner.load(self.paths)
            record |= {"state": "stopped", "reason": "stopped by the user"}
            tuner.save(self.paths, record)

    def advance(self) -> None:
        from . import tuner

        if not tuner.active(self.paths) or time.monotonic() - self.since < self.STEP_S:
            return
        self.since = time.monotonic()
        record = tuner.load(self.paths)
        history = record["history"]
        if history and history[-1]["result"] == "running":
            entry = history[-1]
            needed = max((entry["ratio"] - 40) * 10, -40)
            entry["result"] = "pass" if entry["offset_mv"] >= needed else "fail"
        step = tuner.next_step(tuner.Plan(**record["plan"]), history, record["cores"])
        if isinstance(step, tuner.Done):
            record |= {"state": "done", "reason": step.reason, "result": step.result}
        else:
            entry = {key: value for key, value in vars(step).items() if value is not None}
            history.append(entry | {"result": "running", "reason": None})
        tuner.save(self.paths, record)


def fake_service(hw: FakeHardware, paths):
    from . import service

    path = paths.state / "x99oc.conf"
    units = FakeUnits(lambda: service.boot(hw, paths, path, require_root_owned=False))
    return service.Service(hw, paths, units, path, require_root_owned=False)
