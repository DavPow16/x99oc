"""Boot-loop guard for the service.

The marker records which boot wrote it. The same boot removes it, either after
5 stable minutes or on a clean shutdown. A marker left by an earlier boot means
that boot hung or crashed, so nothing is applied until the user reinstalls.
"""

import json
from collections.abc import Callable

from .hw import Hardware
from .state import Paths, sync_dir, write_durably

BOOT_ID = "/proc/sys/kernel/random/boot_id"


def should_skip(hw: Hardware, paths: Paths = Paths()) -> bool:
    if not paths.pending.exists():
        return False
    return _marker_boot(paths) != hw.read(BOOT_ID)


def confirm(hw: Hardware, paths: Paths = Paths()) -> None:
    """For the 5 minute timer and the unit's ExecStop (clean shutdown)."""
    if _marker_boot(paths) == hw.read(BOOT_ID):
        clear(paths)


def clear(paths: Paths = Paths()) -> None:
    """Unconditional. For installing the service again."""
    if paths.pending.exists():
        paths.pending.unlink()
        sync_dir(paths.state)


def guarded(hw: Hardware, action: Callable[[], None], paths: Paths = Paths()) -> bool:
    """Run `action` under the marker, at boot and after resume. Return False if skipped."""
    if should_skip(hw, paths):
        return False
    write_durably(paths.pending, json.dumps({"boot_id": hw.read(BOOT_ID)}))
    action()
    return True


def _marker_boot(paths: Paths) -> str | None:
    try:
        return json.loads(paths.pending.read_text())["boot_id"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
