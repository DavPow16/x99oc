# x99oc

A desktop overclocking tool for X99 motherboards on Arch-based Linux: turbo ratios,
core and cache voltage, CPU governor, stress testing and apply-at-boot.

> **Warning:** overclocking can crash your computer, lose unsaved work or damage
> hardware. This tool writes CPU registers directly. Use it at your own risk.

## Tested hardware

Developed and tested on one machine: a Machinist E5-MR9A with a Xeon
E5-1680 v3 (Haswell-EP), running CachyOS with `intel_pstate`.

Tested with BIOSiEngineer's modified BIOS. Stock BIOS behaviour is unknown.

Other unlocked CPUs and boards are allowed after an "experimental" confirmation,
but have never been tried. On CPUs other than Haswell-EP the tool does not guess
how to make new ratios take effect; it applies them, measures the clock and
reverts if the clock is wrong.

On the test machine, at stock voltage, 40x on all cores passed a 2-hour stress
test (60 minutes CPU, then 60 minutes cache and memory). 41x passed 10 minutes but
crashed after 57, and 42x caused a kernel panic. Your chip will differ.

## Features

- Live per-core clocks, temperature, core voltage, turbo ratios and history graph
- All-core or per-active-core turbo ratios, checked by measuring the clock under load
- Core and cache voltage offsets
- Governor, `intel_pstate` mode, turbo, frequency limits and energy bias
- Stress test (CPU, cache and memory, then one or a few cores at a time) that aborts and reverts on high
  temperature, a verification failure or a machine check
- Apply at boot and after resume, with a boot-loop guard
- Auto tune: searches for the highest all-core ratio or the lowest core voltage offset,
  and carries on after crashes (new, never run on real hardware)
- Package power and current limits on Haswell-E (new, never written on real hardware).
  Raising them asks more of the board's voltage regulators, whose temperature the app
  cannot see
- "Revert to stock" restores the values captured before the first change since boot

## Requirements

- An unlocked Xeon or Core CPU on an X99 board
- An Arch-based distribution with systemd and a polkit agent (any major desktop)
- Secure Boot kernel lockdown must be off, or MSR writes are refused

## Install

```sh
git clone https://github.com/DavPow16/x99oc.git
cd x99oc/packaging
makepkg -si
x99oc
```

The app asks for your password once when it opens. Stopping a stress test never
needs one. Run `makepkg` inside `packaging/`, not in the project root.

To remove it: `sudo pacman -R x99oc`. Settings in `/etc/x99oc.conf` and
`/var/lib/x99oc/` are left behind.

## Using it safely

1. Raise the ratio one step at a time and run a stress test after each.
2. Run a 60-minute test before saving a setting for boot. A pass does not
   guarantee stability.
3. If the machine freezes or panics, reboot. Ratios and voltages reset, and the
   app shows what the stress test was running.
4. To skip the saved settings once, add `x99oc.off` to the kernel command line.

The kernel logs `Write to unrecognized MSR 0x150 ... CPU_OUT_OF_SPEC` when the
tool runs. That is expected.

## Auto tune

It raises the ratio (adding voltage offset only after a failure), or lowers the
offset at one ratio, testing each point for 10 minutes per phase and the winner
for 60. A third goal, run after you have an all-core result, raises the ratios for
6, 4 and 2 active cores. It counts a ratio only if the measured clock reached it,
which the test board does only part of the time. You can set the ratio and offset it starts at. A pass counts only if the clock held
the ratio for at least 95% of the all-core load. A point that fails gets more voltage, up to your limit,
before it is given up. It **crashes the computer on purpose**: save your work and close everything.

It carries on by itself after a reboot, without a login, and stops at the latest
after the crash limit (20 by default) or time limit (24 hours). While it runs it sets the kernel to reboot after a
panic and tries to arm the hardware watchdog. A hang may still need the reset button.
Stop it from the app, or boot with `x99oc.off`. While a run is on, the app opens at
login (and asks for your password).

## Configuration

Optional, in `/etc/x99oc.conf`, owned by root and writable only by root:

```ini
[limits]
offset_min_mv = -150
offset_max_mv = 150
volts_min = 0.80
volts_max = 1.35
ratios_above_stock = 5
power_min_w = 70
power_max_w = 250
current_min_a = 100
current_max_a = 220

[voltage]
# Override and adaptive-target voltages are off by default: the unit of that
# field has not been confirmed on hardware.
allow_unverified_target = no
```

The app manages a `[service]` section in the same file.

## What has not been verified

- Auto tune, including whether the hardware watchdog resets a hung machine
- Reapplying after suspend and resume
- Stress test aborts caused by a verification failure or machine check
- Cache voltage offsets, and any override or target voltage
- Any CPU or board other than the one above

Package power from RAPL reads far too low on the test board, so nothing uses it.

## Notes for developers

The GUI runs as your user. A root helper, started through polkit, accepts only
named operations with validated arguments; there is no generic register access.

```sh
uv venv .venv && uv pip install --python .venv/bin/python -e '.[dev,gui]'
.venv/bin/pytest
.venv/bin/ruff check .
PYTHONPATH=src .venv/bin/python -m x99oc.gui --fake   # no root or hardware needed
```

Diagnostic commands for real hardware, run with `sudo python3 -I -m <module>`:

| Module | What it does |
|---|---|
| `x99oc.status` | Prints CPU and driver state; changes no settings |
| `x99oc.trial` | E5-1680 v3 only: writes stock ratios, checks, reverts |
| `x99oc.stress` | Stress test from the command line |

Two behaviours found on real hardware that the code depends on:

- Writing `0` to the OC mailbox max ratio leaves the CPU capped at its stock
  maximum until reboot, so revert never writes it.
- Killing only the `stress-ng` parent leaves its workers running.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE). The voltage offset encoding was checked
against [intel-undervolt](https://github.com/kitsunyan/intel-undervolt).
