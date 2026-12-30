"""Argument validation. The helper relies on this, not on checks in the GUI."""

from dataclasses import dataclass

from .errors import ValidationError
from .mailbox import DomainData, mv_to_units, volts_to_units


@dataclass(frozen=True)
class Limits:
    offset_min_mv: float = -150
    offset_max_mv: float = 150
    volts_min: float = 0.80
    volts_max: float = 1.35
    ratios_above_stock: int = 5  # highest ratio = stock single-core ratio + this
    # Package power and current limits, Haswell-E. The E5-1680 v3 stock is 140/168 W, 175 A.
    power_min_w: int = 70
    power_max_w: int = 250
    current_min_a: int = 100
    current_max_a: int = 220


@dataclass(frozen=True)
class VoltageRequest:
    """Fields left as None keep their current value."""

    override: bool | None = None
    volts: float | None = None  # the voltage target; 0 means the CPU default (adaptive only)
    offset_mv: float | None = None


def check_ratios(
    ratios: list[int], cores: int, base: int, stock_max: int, limits: Limits
) -> list[int]:
    """Accept one all-core ratio or one per active-core count. Return one per count."""
    if len(ratios) == 1:
        ratios = ratios * cores
    if len(ratios) != cores:
        raise ValidationError(f"give 1 or {cores} ratios")
    top = min(stock_max + limits.ratios_above_stock, 0xFF)
    for r in ratios:
        if type(r) is not int or not base <= r <= top:
            raise ValidationError(f"ratio must be a whole number from {base} to {top}")
    return list(ratios)


def merge_voltage(current: DomainData, req: VoltageRequest, limits: Limits) -> DomainData:
    """Change only the requested fields and check the combined result."""
    override = current.override if req.override is None else req.override
    target = current.target
    offset = current.offset
    if req.volts is not None:
        if req.volts != 0 and not limits.volts_min <= req.volts <= limits.volts_max:
            raise ValidationError(f"voltage must be {limits.volts_min} to {limits.volts_max} V")
        target = volts_to_units(req.volts)
    if req.offset_mv is not None:
        if not limits.offset_min_mv <= req.offset_mv <= limits.offset_max_mv:
            raise ValidationError(
                f"offset must be {limits.offset_min_mv} to {limits.offset_max_mv} mV"
            )
        offset = mv_to_units(req.offset_mv)
    if override and not target:
        raise ValidationError("override mode needs a voltage")
    if target and (req.volts is not None or req.offset_mv is not None or req.override is not None):
        total = (target + offset) / 1024
        if not limits.volts_min - 0.001 <= total <= limits.volts_max + 0.001:
            raise ValidationError(f"voltage plus offset is {total:.3f} V, outside the limits")
    return DomainData(current.max_ratio, target, override, offset)
