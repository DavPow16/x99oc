"""Lock, atomic files and the once-per-boot stock capture."""

import fcntl
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import cpu, mailbox, power, powerlimit
from .errors import MailboxError, StateError, UnsupportedError
from .hw import Hardware


@dataclass(frozen=True)
class Paths:
    run: Path = Path("/run/x99oc")  # cleared by a reboot
    state: Path = Path("/var/lib/x99oc")  # survives a reboot

    @property
    def stock(self) -> Path:
        return self.run / "stock.json"

    @property
    def pending(self) -> Path:
        return self.state / "pending"


@contextmanager
def locked(paths: Paths):
    """Serialise the helper, the service and the watchdog. Not reentrant."""
    paths.run.mkdir(mode=0o755, parents=True, exist_ok=True)
    with open(paths.run / "lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def write_durably(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    sync_dir(path.parent)


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass
class Stock:
    ratio_low: int
    ratio_high: int | None
    domains: dict[int, int] | None  # raw mailbox data; None if the mailbox does not answer
    power: power.Snapshot
    limits: dict[int, int] | None = None  # raw power and current limit registers


def load_stock(paths: Paths) -> Stock | None:
    try:
        text = paths.stock.read_text()
    except FileNotFoundError:
        return None
    try:
        d = json.loads(text)
        domains = d["domains"]
        return Stock(
            d["ratio_low"],
            d["ratio_high"],
            None if domains is None else {int(k): v for k, v in domains.items()},
            power.Snapshot.from_dict(d["power"]),
            # Absent in a capture made by an earlier version during this boot.
            None if d.get("limits") is None else {int(k): v for k, v in d["limits"].items()},
        )
    except (ValueError, KeyError, TypeError) as e:
        raise StateError(f"{paths.stock} is damaged; reboot before changing settings") from e


def capture_stock(hw: Hardware, info: cpu.CpuInfo, paths: Paths) -> Stock:
    """Return the stock values, saving them first if this boot has none. Caller holds the lock."""
    existing = load_stock(paths)
    if existing:
        # A version that did not capture the limits never wrote them either.
        if existing.limits is None and powerlimit.supported(info):
            existing.limits = powerlimit.read_raw(hw)
            _save_stock(existing, paths)
        return existing
    try:
        domains = {d: mailbox.transact(hw, mailbox.READ, d) for d in (mailbox.CORE, mailbox.CACHE)}
    except (MailboxError, UnsupportedError):  # UnsupportedError: kernel lockdown
        domains = None
    stock = Stock(
        ratio_low=hw.read_msr(0, cpu.TURBO_RATIO),
        ratio_high=hw.read_msr(0, cpu.TURBO_RATIO_HIGH) if info.cores > 8 else None,
        domains=domains,
        power=power.snapshot(hw),
        limits=powerlimit.read_raw(hw) if powerlimit.supported(info) else None,
    )
    _save_stock(stock, paths)
    return stock


def _save_stock(stock: Stock, paths: Paths) -> None:
    write_durably(
        paths.stock,
        json.dumps(
            {
                "ratio_low": stock.ratio_low,
                "ratio_high": stock.ratio_high,
                "domains": stock.domains,
                "power": stock.power.to_dict(),
                "limits": stock.limits,
            }
        ),
    )
