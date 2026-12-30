"""cpufreq, intel_pstate and energy/performance bias settings."""

from dataclasses import asdict, dataclass

from .errors import ValidationError
from .hw import Hardware

CPU_DIR = "/sys/devices/system/cpu"
PSTATE = f"{CPU_DIR}/intel_pstate/status"
NO_TURBO = f"{CPU_DIR}/intel_pstate/no_turbo"
MODES = ("active", "passive")


def cpufreq(cpu: int, name: str) -> str:
    return f"{CPU_DIR}/cpu{cpu}/cpufreq/{name}"


def epb_path(cpu: int) -> str:
    return f"{CPU_DIR}/cpu{cpu}/power/energy_perf_bias"


@dataclass
class CpuPower:
    governor: str
    min_khz: int
    max_khz: int
    hw_max_khz: int
    epb: int | None


@dataclass
class Snapshot:
    mode: str | None
    no_turbo: int | None
    cpus: dict[int, CpuPower]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Snapshot":
        cpus = {int(k): CpuPower(**v) for k, v in data["cpus"].items()}
        return cls(data["mode"], data["no_turbo"], cpus)


@dataclass(frozen=True)
class PowerRequest:
    """Fields left as None are not changed."""

    governor: str | None = None
    mode: str | None = None
    turbo: bool | None = None
    min_khz: int | None = None
    max_khz: int | None = None
    epb: int | None = None


def pstate_mode(hw: Hardware) -> str | None:
    if not hw.exists(PSTATE):
        return None
    mode = hw.read(PSTATE)
    return mode if mode in MODES else None


def snapshot(hw: Hardware) -> Snapshot:
    cpus = {}
    for cpu in hw.cpus():
        if not hw.exists(cpufreq(cpu, "scaling_governor")):
            continue
        cpus[cpu] = CpuPower(
            governor=hw.read(cpufreq(cpu, "scaling_governor")),
            min_khz=int(hw.read(cpufreq(cpu, "scaling_min_freq"))),
            max_khz=int(hw.read(cpufreq(cpu, "scaling_max_freq"))),
            hw_max_khz=int(hw.read(cpufreq(cpu, "cpuinfo_max_freq"))),
            epb=int(hw.read(epb_path(cpu))) if hw.exists(epb_path(cpu)) else None,
        )
    no_turbo = int(hw.read(NO_TURBO)) if hw.exists(NO_TURBO) else None
    return Snapshot(pstate_mode(hw), no_turbo, cpus)


def reload_driver(hw: Hardware, mode: str | None) -> None:
    """Switch intel_pstate away and back so that it rereads the turbo maximum."""
    if mode is None:
        return
    other = "active" if mode == "passive" else "passive"
    hw.write(PSTATE, other)
    hw.write(PSTATE, mode)


def set_limits(hw: Hardware, cpu: int, min_khz: int, max_khz: int) -> None:
    # Drop the minimum first so that no intermediate state has min > max.
    hw.write(cpufreq(cpu, "scaling_min_freq"), hw.read(cpufreq(cpu, "cpuinfo_min_freq")))
    hw.write(cpufreq(cpu, "scaling_max_freq"), str(max_khz))
    hw.write(cpufreq(cpu, "scaling_min_freq"), str(min_khz))


def restore(hw: Hardware, saved: Snapshot) -> None:
    if saved.mode and pstate_mode(hw) != saved.mode:
        hw.write(PSTATE, saved.mode)
    if saved.no_turbo is not None:
        hw.write(NO_TURBO, str(saved.no_turbo))
    for cpu, s in saved.cpus.items():
        hw.write(cpufreq(cpu, "scaling_governor"), s.governor)
        new_hw_max = int(hw.read(cpufreq(cpu, "cpuinfo_max_freq")))
        # A limit at the old hardware maximum means "no limit", so follow the new one.
        max_khz = new_hw_max if s.max_khz >= s.hw_max_khz else min(s.max_khz, new_hw_max)
        set_limits(hw, cpu, min(s.min_khz, max_khz), max_khz)
        if s.epb is not None:
            hw.write(epb_path(cpu), str(s.epb))


def validate(hw: Hardware, req: PowerRequest) -> None:
    if req.mode is not None:
        if req.mode not in MODES:
            raise ValidationError(f"mode must be one of {MODES}")
        if pstate_mode(hw) is None:
            raise ValidationError("intel_pstate is not in use")
    if req.turbo is not None and not hw.exists(NO_TURBO):
        raise ValidationError("turbo control is not available")
    if req.epb is not None and not 0 <= req.epb <= 15:
        raise ValidationError("energy/performance bias must be 0 to 15")
    cpu = hw.cpus()[0]
    low = int(hw.read(cpufreq(cpu, "cpuinfo_min_freq")))
    high = int(hw.read(cpufreq(cpu, "cpuinfo_max_freq")))
    for value in (req.min_khz, req.max_khz):
        if value is not None and not low <= value <= high:
            raise ValidationError(f"frequency must be {low} to {high} kHz")
    if req.min_khz is not None and req.max_khz is not None and req.min_khz > req.max_khz:
        raise ValidationError("minimum frequency is above the maximum")


def available_governors(hw: Hardware, cpu: int) -> list[str]:
    return hw.read(cpufreq(cpu, "scaling_available_governors")).split()


def change(hw: Hardware, req: PowerRequest) -> None:
    """Apply a validated request. The mode goes first because it resets the rest."""
    before = snapshot(hw)
    if req.mode is not None and req.mode != before.mode:
        hw.write(PSTATE, req.mode)
        for cpu, s in before.cpus.items():
            if s.governor not in available_governors(hw, cpu):
                s.governor = hw.read(cpufreq(cpu, "scaling_governor"))
        before.mode = req.mode
        restore(hw, before)
    if req.governor is not None:
        for cpu in before.cpus:
            if req.governor not in available_governors(hw, cpu):
                raise ValidationError(f"governor {req.governor!r} is not available")
    if req.turbo is not None:
        hw.write(NO_TURBO, "0" if req.turbo else "1")
    for cpu in before.cpus:
        if req.governor is not None:
            hw.write(cpufreq(cpu, "scaling_governor"), req.governor)
        if req.min_khz is not None or req.max_khz is not None:
            low = req.min_khz or int(hw.read(cpufreq(cpu, "scaling_min_freq")))
            high = req.max_khz or int(hw.read(cpufreq(cpu, "scaling_max_freq")))
            if req.max_khz is None:
                high = max(low, high)
            set_limits(hw, cpu, min(low, high), high)
        if req.epb is not None and hw.exists(epb_path(cpu)):
            hw.write(epb_path(cpu), str(req.epb))
