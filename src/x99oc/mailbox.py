"""OC mailbox (MSR 0x150)."""

from dataclasses import dataclass

from .errors import MailboxError
from .hw import Hardware

MSR = 0x150
CORE = 0
CACHE = 2
READ = 0x10
WRITE = 0x11
BUSY = 1 << 63
TIMEOUT_S = 0.1


@dataclass(frozen=True)
class DomainData:
    max_ratio: int  # bits 7:0
    target: int  # bits 19:8, 1/1024 V (not yet confirmed from a second source)
    override: bool  # bit 20
    offset: int  # bits 31:21, signed, 1/1024 V (as in intel-undervolt)

    @classmethod
    def decode(cls, raw: int) -> "DomainData":
        offset = (raw >> 21) & 0x7FF
        if offset & 0x400:
            offset -= 0x800
        return cls(raw & 0xFF, (raw >> 8) & 0xFFF, bool(raw & (1 << 20)), offset)

    def encode(self) -> int:
        if not (0 <= self.max_ratio <= 0xFF and 0 <= self.target <= 0xFFF):
            raise ValueError("mailbox field out of range")
        if not -0x400 <= self.offset <= 0x3FF:
            raise ValueError("voltage offset out of range")
        return (
            self.max_ratio
            | self.target << 8
            | int(self.override) << 20
            | (self.offset & 0x7FF) << 21
        )


def volts_to_units(volts: float) -> int:
    return round(volts * 1024)


def mv_to_units(mv: float) -> int:
    return round(mv * 1.024)


def request(command: int, domain: int, data: int = 0) -> int:
    return BUSY | (domain & 0xFF) << 40 | (command & 0xFF) << 32 | (data & 0xFFFFFFFF)


def transact(hw: Hardware, command: int, domain: int, data: int = 0) -> int:
    """Send one command and return the 32-bit reply. The caller holds the state lock."""
    _wait(hw)
    hw.write_msr(0, MSR, request(command, domain, data))
    reply = _wait(hw)
    status = (reply >> 32) & 0xFF
    if status:
        raise MailboxError(f"OC mailbox error {status:#x} (domain {domain})")
    return reply & 0xFFFFFFFF


def _wait(hw: Hardware) -> int:
    deadline = hw.monotonic() + TIMEOUT_S
    while True:
        value = hw.read_msr(0, MSR)
        if not value & BUSY:
            return value
        if hw.monotonic() >= deadline:
            raise MailboxError("OC mailbox stayed busy")
        hw.sleep(0.001)
