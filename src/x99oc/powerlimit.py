"""Package power limits (MSR 0x610) and the current limit (MSR 0x601), Haswell-E only.

0x610 is in Intel's manual (volume 4). 0x601 is not listed there for this model;
its layout (bits 12:0 in 1/8 A, lock in bit 31) is the one Intel gives for later
processors, and the value read on an E5-1680 v3 fits it. In the app these are the
"limits"; the governor and frequency settings are in power.py.
"""

from dataclasses import dataclass

from . import cpu
from .errors import UnsupportedError, ValidationError, VerifyError
from .hw import Hardware
from .limits import Limits

UNITS = 0x606
PACKAGE = 0x610
CURRENT = 0x601
MODELS = {0x3F}


@dataclass(frozen=True)
class LimitRequest:
    """Fields left as None keep their current value."""

    long_w: int | None = None
    short_w: int | None = None
    current_a: int | None = None

    def __bool__(self) -> bool:
        return any(v is not None for v in (self.long_w, self.short_w, self.current_a))


# name: register, lowest bit, width, lock bit
FIELDS = {
    "long_w": (PACKAGE, 0, 15, 63),
    "short_w": (PACKAGE, 32, 15, 63),
    "current_a": (CURRENT, 0, 13, 31),
}
CURRENT_PER_AMP = 8


def supported(info: cpu.CpuInfo) -> bool:
    return info.family == 6 and info.model in MODELS


def read_raw(hw: Hardware) -> dict[int, int]:
    return {reg: hw.read_msr(0, reg) for reg in (PACKAGE, CURRENT)}


def _per_unit(hw: Hardware, name: str) -> int:
    """How many register units make one watt or ampere."""
    return CURRENT_PER_AMP if name == "current_a" else 1 << (hw.read_msr(0, UNITS) & 0xF)


def describe(hw: Hardware, raw: dict[int, int]) -> dict:
    result: dict = {}
    for name, (reg, shift, width, lock) in FIELDS.items():
        result[name] = round((raw[reg] >> shift & (1 << width) - 1) / _per_unit(hw, name))
        result[f"{name}_locked"] = bool(raw[reg] >> lock & 1)
    return result


def merge(hw: Hardware, raw: dict[int, int], req: LimitRequest, limits: Limits) -> dict[int, int]:
    """The register values that change. Every bit not asked for is kept."""
    changed = dict(raw)
    for name, (reg, shift, width, lock) in FIELDS.items():
        value = getattr(req, name)
        if value is None:
            continue
        unit = "current" if name == "current_a" else "power"
        suffix = "a" if unit == "current" else "w"
        low = getattr(limits, f"{unit}_min_{suffix}")
        high = getattr(limits, f"{unit}_max_{suffix}")
        if type(value) is not int or not low <= value <= high:
            raise ValidationError(f"{name} must be a whole number from {low} to {high}")
        mask = (1 << width) - 1
        units = value * _per_unit(hw, name)
        if units > mask:
            raise ValidationError(f"{name} is too large for the register")
        new = changed[reg] & ~(mask << shift) | units << shift
        if new != changed[reg] and changed[reg] >> lock & 1:
            raise UnsupportedError(f"MSR {reg:#x} is locked by the BIOS")
        changed[reg] = new
    return {reg: value for reg, value in changed.items() if value != raw[reg]}


def write(hw: Hardware, values: dict[int, int]) -> None:
    """Package registers, on a single socket: one CPU is enough."""
    for reg, value in values.items():
        hw.write_msr(hw.cpus()[0], reg, value)
        if hw.read_msr(0, reg) != value:
            raise VerifyError(f"MSR {reg:#x} did not take the new value")
