"""The only module that touches /dev/cpu, /sys and /proc."""

import os
import struct
import subprocess
import sys
import time
from contextlib import AbstractContextManager, contextmanager
from typing import Protocol

from .errors import UnsupportedError


class Hardware(Protocol):
    def cpus(self) -> list[int]: ...
    def read_msr(self, cpu: int, reg: int) -> int: ...
    def write_msr(self, cpu: int, reg: int, value: int) -> None: ...
    def read(self, path: str) -> str: ...
    def write(self, path: str, value: str) -> None: ...
    def exists(self, path: str) -> bool: ...
    def sleep(self, seconds: float) -> None: ...
    def monotonic(self) -> float: ...
    def load(self) -> AbstractContextManager[None]:
        """Keep every logical CPU busy while the context is open."""
        ...


_LOCKDOWN = (
    "MSR write refused. With Secure Boot, kernel lockdown blocks MSR writes; "
    "also check that this is running as root."
)


class LinuxHardware:
    def __init__(self) -> None:
        if not os.path.exists("/dev/cpu/0/msr"):
            subprocess.run(["/usr/bin/modprobe", "msr"], check=True)

    def cpus(self) -> list[int]:
        return sorted(os.sched_getaffinity(0))

    def read_msr(self, cpu: int, reg: int) -> int:
        fd = os.open(f"/dev/cpu/{cpu}/msr", os.O_RDONLY)
        try:
            return struct.unpack("<Q", os.pread(fd, 8, reg))[0]
        finally:
            os.close(fd)

    def write_msr(self, cpu: int, reg: int, value: int) -> None:
        try:
            fd = os.open(f"/dev/cpu/{cpu}/msr", os.O_WRONLY)
            try:
                os.pwrite(fd, struct.pack("<Q", value), reg)
            finally:
                os.close(fd)
        except PermissionError as e:
            raise UnsupportedError(_LOCKDOWN) from e

    def read(self, path: str) -> str:
        with open(path) as f:
            return f.read().strip()

    def write(self, path: str, value: str) -> None:
        with open(path, "w") as f:
            f.write(value)

    def exists(self, path: str) -> bool:
        return os.path.exists(path)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def monotonic(self) -> float:
        return time.monotonic()

    @contextmanager
    def load(self):
        # The spinners end by themselves in case this process is killed.
        spin = "import time\nend=time.monotonic()+10\nwhile time.monotonic()<end: pass"
        procs = []
        try:
            for cpu in self.cpus():
                proc = subprocess.Popen([sys.executable, "-I", "-c", spin])
                procs.append(proc)
                os.sched_setaffinity(proc.pid, {cpu})
            yield
        finally:
            for proc in procs:
                proc.kill()
            for proc in procs:
                proc.wait()
