"""Stress test from the command line, until the GUI exists.

Stops and reverts to stock on high temperature, a stress-ng verify failure or a
machine check. A pass does not guarantee stability.
"""

import argparse
import os
import sys
import time

from . import watchdog
from .apply import Request, apply, revert
from .errors import X99Error
from .hw import Hardware, LinuxHardware
from .state import Paths
from .trial import HIGHEST_RATIO


def progress(status: dict) -> str:
    return (
        f"{status.get('elapsed_s', 0):>5} s  {status.get('temp_c')} C "
        f"(peak {status.get('peak_c')} C)  {status.get('avg_mhz')} MHz average"
    )


def summary(status: dict) -> str:
    lines = [f"RESULT: {status['state'].upper()}"]
    if status.get("reason"):
        lines.append(f"reason: {status['reason']}")
    if status.get("revert"):
        lines.append(f"revert: {status['revert']}")
    lines.append(f"ran {status.get('elapsed_s', 0)} s, limit {status.get('limit_c')} C")
    lines.append(f"peak temperature: {status.get('peak_c')} C")
    clock = f"{status['avg_mhz']} MHz" if status.get("avg_mhz") else "not measured"
    if status.get("avg_mhz") or status.get("test") != "light":
        lines.append(f"average clock: {clock}")
    if status.get("light_cpus") and status["state"] != "passed":
        lines.append(f"loaded CPUs: {status['light_cpus']}")
    if status.get("light_mhz"):
        lines.append(f"light load clock: {watchdog.describe_light(status['light_mhz'])}")
    if status.get("settings"):
        lines.append(f"tested: {watchdog.describe_settings(status['settings'])}")
    if low := watchdog.describe_low(status):
        lines.append(f"clock {low}")
    if warning := watchdog.describe_unreached(status):
        lines.append(warning)
    if status["state"] == "passed":
        lines.append("A pass does not guarantee stability.")
    return "\n".join(lines)


def follow(paths: Paths) -> dict:
    """Print progress until the unit ends. Ctrl+C stops the test."""
    shown = 0
    try:
        while watchdog.is_active():
            status = watchdog.read_status(paths) or {}
            if status.get("elapsed_s", 0) >= shown + 10:
                shown = status["elapsed_s"]
                print(progress(status), flush=True)
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nStopping the test...")
        watchdog.stop()
    return watchdog.read_status(paths) or {"state": "aborted", "reason": "no result recorded"}


def test_linux(hw: Hardware, args: argparse.Namespace) -> int:
    paths = Paths()
    if not os.path.exists(watchdog.LinuxSystem.STRESS_NG):
        print("stress-ng is not installed: sudo pacman -S stress-ng")
        return 1
    if watchdog.is_active():
        print("A stress test is already running. Stop it with --stop.")
        return 1
    limit = watchdog.temperature_limit(hw, args.max_temp)
    what = f"{args.ratio}x on all cores" if args.ratio else "the current settings"
    minutes = args.minutes * len(watchdog.TESTS[args.test])
    print(f"This stresses the CPU for {minutes} min at {what}, limit {limit} C.")
    if args.ratio:
        print("It writes CPU registers to apply the ratio first.")
    if input("Type yes to start: ").strip() != "yes":
        print("Nothing was started.")
        return 1
    if args.ratio:
        measured = apply(hw, Request(ratios=[args.ratio]), paths, observe=print)
        print(f"applied, {measured:.0f} MHz under load")
    status: dict = {"state": "aborted"}
    try:
        watchdog.start(hw, args.minutes, limit, paths, args.test)
        status = follow(paths)
        print(summary(status))
    finally:
        # Leave a ratio applied only on request, and never under a test still running.
        if args.ratio and not watchdog.is_active():
            if args.keep and status["state"] == "passed":
                print(f"{args.ratio}x is still applied, until reboot or --revert.")
            else:
                revert(hw, paths)
                print("Reverted to stock.")
    return 0 if status["state"] == "passed" else 1


def test_fake(args: argparse.Namespace) -> int:
    import tempfile
    from pathlib import Path

    from .fake import FakeHardware, FakeSystem

    hw = FakeHardware()
    with tempfile.TemporaryDirectory() as tmp:
        paths = Paths(Path(tmp), Path(tmp))
        if args.ratio:
            apply(hw, Request(ratios=[args.ratio]), paths)
        status = watchdog.run(
            hw, FakeSystem(hw), args.minutes, args.max_temp, paths, test=args.test
        )
        print(summary(status))
    return 0 if status["state"] == "passed" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--minutes", type=int, choices=watchdog.PRESETS_MIN, default=1)
    parser.add_argument(
        "--ratio", type=int, choices=range(36, HIGHEST_RATIO + 1), help="apply this all-core first"
    )
    parser.add_argument("--test", choices=watchdog.TESTS, default="all", help="phases to run")
    parser.add_argument("--keep", action="store_true", help="keep --ratio applied after a pass")
    parser.add_argument("--max-temp", type=int, help="abort temperature in C (default 80)")
    parser.add_argument("--stop", action="store_true", help="stop a running test")
    parser.add_argument("--revert", action="store_true", help="restore stock and exit")
    parser.add_argument("--fake", action="store_true", help="use the fake backend")
    args = parser.parse_args()
    try:
        if args.fake:
            return test_fake(args)
        if args.stop:
            watchdog.stop()
            return 0
        hw = LinuxHardware()
        if args.revert:
            print("Reverted to stock." if revert(hw) else "Nothing had been changed.")
            return 0
        return test_linux(hw, args)
    except X99Error as e:
        print(f"ERROR: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
