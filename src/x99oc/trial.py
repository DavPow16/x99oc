"""Hardware write test: apply ratios, check the clock, then revert.

Writes CPU registers and intel_pstate settings, never a voltage change. By default
it applies the stock ratios; --ratio applies one all-core ratio instead. --reapply
reverts and applies a second time. The mailbox max ratio stays after a revert.
It only runs on an E5-1680 v3 that is at stock.
"""

import argparse

from . import cpu, mailbox, power
from .apply import Request, apply, revert
from .hw import Hardware, LinuxHardware
from .state import Paths, load_stock, locked
from .status import report

STOCK_RATIOS = [38, 38, 36, 35, 35, 35, 35, 35]
HIGHEST_RATIO = 39  # the highest reached by hand on this machine


def snapshot(hw: Hardware, paths: Paths) -> dict[str, object]:
    with locked(paths):
        values: dict[str, object] = {
            f"MSR {reg:#x}": f"{hw.read_msr(0, reg):#018x}" for reg in (0x1AD, 0x1AF)
        }
        for name, domain in (("core", mailbox.CORE), ("cache", mailbox.CACHE)):
            values[f"mailbox {name}"] = f"{mailbox.transact(hw, mailbox.READ, domain):#010x}"
        values["power settings"] = power.snapshot(hw)
    return values


def refusal(hw: Hardware, paths: Paths) -> str | None:
    info = cpu.detect(hw)
    if not info.tested:
        return f"this test is only for the E5-1680 v3, not {info.name}"
    if info.lock_reason:
        return info.lock_reason
    if load_stock(paths):
        return "settings were already changed since boot; reboot first"
    values = snapshot(hw, paths)
    if (
        cpu.read_ratios(hw, info) != STOCK_RATIOS
        or int(values["mailbox core"], 16)
        or int(values["mailbox cache"], 16)
    ):
        return "the CPU is not at stock; reboot first and do not run cpu-oc.sh"
    return None


def run(
    hw: Hardware, paths: Paths = Paths(), ratio: int | None = None, reapply: bool = False
) -> bool:
    ratios = STOCK_RATIOS if ratio is None else [ratio]
    what = "stock ratios" if ratio is None else f"{ratio}x on all cores"
    reason = refusal(hw, paths)
    if reason:
        print(f"Not run: {reason}")
        return False
    print("=== status before ===", report(hw, paths), sep="\n", flush=True)
    before = snapshot(hw, paths)
    passed = False
    try:
        print(f"\n=== apply {what} ===", flush=True)
        measured = apply(hw, Request(ratios=ratios), paths, observe=print)
        print(f"apply OK, clock under load: {measured:.0f} MHz")
        if reapply:
            print("\n=== revert ===", flush=True)
            revert(hw, paths)
            print(f"\n=== apply {what} again ===", flush=True)
            measured = apply(hw, Request(ratios=ratios), paths, observe=print)
            print(f"second apply OK, clock under load: {measured:.0f} MHz")
        for name, value in snapshot(hw, paths).items():
            if name != "power settings":
                print(f"{name}: {value}")
        passed = True
    except Exception as e:
        print(f"apply FAILED: {e}")
    finally:
        print("\n=== revert ===", flush=True)
        try:
            revert(hw, paths)
            after = snapshot(hw, paths)
            # Revert leaves the mailbox max ratio (bits 7:0) on purpose.
            kept = int(after["mailbox core"], 16) & 0xFF
            expected = before | {"mailbox core": f"{kept:#010x}"}
            changed = [name for name in before if expected[name] != after[name]]
            if kept:
                print(f"mailbox max ratio left at {kept}, as intended")
            for name in changed:
                print(f"DIFFERS {name}: before {before[name]}, after {after[name]}")
            if not changed:
                print("revert OK, everything matches the values from before")
            passed = passed and not changed
        except Exception as e:
            print(f"revert FAILED: {e}")
            passed = False
    print("\n=== status after ===", report(hw, paths), sep="\n")
    print(f"\nRESULT: {'PASS' if passed else 'FAIL - reboot to return to stock'}")
    return passed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fake", action="store_true", help="use the fake backend")
    parser.add_argument(
        "--ratio", type=int, choices=range(36, HIGHEST_RATIO + 1), help="all-core ratio to test"
    )
    parser.add_argument("--reapply", action="store_true", help="apply, revert, apply again")
    args = parser.parse_args()
    if args.reapply and not args.ratio:
        parser.error("--reapply needs --ratio")
    if args.fake:
        import tempfile
        from pathlib import Path

        from .fake import FakeHardware

        with tempfile.TemporaryDirectory() as tmp:
            paths = Paths(Path(tmp), Path(tmp))
            return 0 if run(FakeHardware(), paths, args.ratio, args.reapply) else 1
    print(__doc__)
    if args.ratio:
        print(f"This run applies {args.ratio}x to all cores and loads them briefly.")
    if input("Type yes to write to this CPU: ").strip() != "yes":
        print("Nothing was written.")
        return 1
    return 0 if run(LinuxHardware(), ratio=args.ratio, reapply=args.reapply) else 1


if __name__ == "__main__":
    raise SystemExit(main())
