"""What the hardware is and whether it can be overclocked."""

from dataclasses import dataclass

from .errors import UnsupportedError
from .hw import Hardware

PLATFORM_INFO = 0xCE
FLEX_RATIO = 0x194
TURBO_RATIO = 0x1AD
TURBO_RATIO_HIGH = 0x1AE
TURBO_SEMAPHORE_HSW = 0x1AF
PERF_STATUS = 0x198

# Only registers confirmed on real hardware. Never guess one for another model.
SEMAPHORES = {0x3F: TURBO_SEMAPHORE_HSW}
MAX_CORES = 16


@dataclass(frozen=True)
class CpuInfo:
    name: str
    family: int
    model: int
    cores: int
    packages: int
    base_ratio: int
    lock_reason: str | None

    @property
    def semaphore(self) -> int | None:
        return SEMAPHORES.get(self.model) if self.family == 6 else None

    @property
    def tested(self) -> bool:
        return self.family == 6 and self.model == 0x3F and "E5-1680 v3" in self.name

    def require_unlocked(self) -> None:
        if self.lock_reason:
            raise UnsupportedError(self.lock_reason)


def detect(hw: Hardware) -> CpuInfo:
    fields: dict[str, str] = {}
    packages = set()
    for line in hw.read("/proc/cpuinfo").splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fields.setdefault(key.strip(), value.strip())
            if key.strip() == "physical id":
                packages.add(value.strip())
    info = hw.read_msr(0, PLATFORM_INFO)
    cores = int(fields["cpu cores"])
    reason = None
    if fields.get("vendor_id") != "GenuineIntel":
        reason = "Not an Intel CPU"
    elif not info & (1 << 28):
        reason = "Turbo ratios are not programmable (MSR 0xCE bit 28 is clear)"
    elif hw.read_msr(0, FLEX_RATIO) & (1 << 20):
        reason = "Overclocking is locked (MSR 0x194 bit 20 is set)"
    elif len(packages) > 1:
        reason = "Multi-socket systems are not supported"
    elif cores > MAX_CORES:
        reason = f"More than {MAX_CORES} cores is not supported"
    return CpuInfo(
        name=fields.get("model name", "unknown"),
        family=int(fields["cpu family"]),
        model=int(fields["model"]),
        cores=cores,
        packages=len(packages) or 1,
        base_ratio=(info >> 8) & 0xFF,
        lock_reason=reason,
    )


def core_volts(hw: Hardware) -> float | None:
    """The highest core voltage the CPU reports now (0x198 bits 47:32, 1/8192 V)."""
    try:
        top = max((hw.read_msr(c, PERF_STATUS) >> 32) & 0xFFFF for c in hw.cpus())
    except (OSError, KeyError):
        return None
    return top / 8192 if top else None


def unpack_ratios(low: int, high: int, cores: int) -> list[int]:
    """Ratios indexed by active cores - 1."""
    both = low | high << 64
    return [(both >> (8 * i)) & 0xFF for i in range(cores)]


def pack_ratios(ratios: list[int], low: int, high: int) -> tuple[int, int]:
    """Replace one byte per core and keep the other bytes."""
    both = low | high << 64
    for i, ratio in enumerate(ratios):
        both = both & ~(0xFF << (8 * i)) | ratio << (8 * i)
    mask = (1 << 64) - 1
    return both & mask, both >> 64


def read_ratios(hw: Hardware, info: CpuInfo) -> list[int]:
    high = hw.read_msr(0, TURBO_RATIO_HIGH) if info.cores > 8 else 0
    return unpack_ratios(hw.read_msr(0, TURBO_RATIO), high, info.cores)
