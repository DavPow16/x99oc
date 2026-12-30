"""Report the CPU and driver state. Changes no settings.

The only MSR writes are the mailbox read requests to 0x150.
"""

import argparse
from collections import Counter

from . import cpu, mailbox, power, watchdog
from .apply import measure_mhz
from .guard import BOOT_ID
from .hw import Hardware, LinuxHardware
from .state import Paths, load_stock, locked


def report(hw: Hardware, paths: Paths = Paths()) -> str:
    lines: list[str] = []

    def item(label, get):
        # One unreadable value must not hide the rest.
        try:
            lines.append(f"{label}: {get()}")
        except Exception as e:
            lines.append(f"{label}: ERROR {type(e).__name__}: {e}")

    def msr(reg):
        return lambda: f"{hw.read_msr(0, reg):#018x}"

    def domain(number):
        raw = mailbox.transact(hw, mailbox.READ, number)
        d = mailbox.DomainData.decode(raw)
        mode = "override" if d.override else "adaptive"
        return (
            f"{raw:#010x} (max ratio {d.max_ratio}, {mode}, "
            f"target {d.target}/1024 V, offset {d.offset}/1024 V)"
        )

    def temperature(reg):
        tjmax = (hw.read_msr(0, 0x1A2) >> 16) & 0xFF
        return f"{tjmax - ((hw.read_msr(0, reg) >> 16) & 0x7F)} C (TjMax {tjmax})"

    def distinct(values):
        return ", ".join(f"{value} x{count}" for value, count in Counter(values).items())

    with locked(paths):
        item("kernel", lambda: hw.read("/proc/sys/kernel/osrelease"))
        item("lockdown", lambda: hw.read("/sys/kernel/security/lockdown"))
        info = None
        try:
            info = cpu.detect(hw)
        except Exception as e:
            lines.append(f"cpu: ERROR {type(e).__name__}: {e}")
        if info:
            lines.append(
                f"cpu: {info.name} (family {info.family}, model {info.model:#x}, "
                f"{info.cores} cores, base {info.base_ratio}x)"
            )
            lines.append(f"overclocking: {info.lock_reason or 'unlocked'}")
            item("ratios by active cores", lambda: cpu.read_ratios(hw, info))
        for reg in (0xCE, 0x194, 0x1AD, 0x1AE, 0x1AF, 0x690, 0x606, 0x610, 0x601):
            item(f"MSR {reg:#x}", msr(reg))
        item("mailbox core", lambda: domain(mailbox.CORE))
        item("mailbox cache", lambda: domain(mailbox.CACHE))
        item("core voltage", lambda: f"{cpu.core_volts(hw) or 0:.3f} V")
        item("core 0 temperature", lambda: temperature(0x19C))
        item("package temperature", lambda: temperature(0x1B1))
        item("intel_pstate mode", lambda: power.pstate_mode(hw))
        item("no_turbo", lambda: hw.read(power.NO_TURBO))
        item("available governors", lambda: power.available_governors(hw, hw.cpus()[0]))
        try:
            cpus = power.snapshot(hw).cpus.values()
            for name in ("governor", "min_khz", "max_khz", "hw_max_khz", "epb"):
                lines.append(f"{name}: {distinct(getattr(c, name) for c in cpus)}")
        except Exception as e:
            lines.append(f"cpufreq: ERROR {type(e).__name__}: {e}")
        if info:
            item(
                "busy MHz per logical CPU",
                lambda: [round(v) for v in measure_mhz(hw, info.base_ratio).values()],
            )

        def last_test():
            last = watchdog.read_status(paths, hw.read(BOOT_ID))
            if not last:
                return "none recorded"
            tested = last.get("settings") and watchdog.describe_settings(last["settings"])
            return (
                f"{last['state']}: {tested}, phase {last.get('phase')}, "
                f"{last.get('elapsed_s')} s, peak {last.get('peak_c')} C"
            )

        item("last stress test", last_test)
        item("stock captured this boot", lambda: "yes" if load_stock(paths) else "no")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fake", action="store_true", help="use the fake backend")
    args = parser.parse_args()
    if args.fake:
        import tempfile
        from pathlib import Path

        from .fake import FakeHardware

        with tempfile.TemporaryDirectory() as tmp:
            print(report(FakeHardware(), Paths(Path(tmp), Path(tmp))))
    else:
        print(report(LinuxHardware()))


if __name__ == "__main__":
    main()
