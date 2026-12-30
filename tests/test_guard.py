import shutil

import pytest

from x99oc import guard
from x99oc.apply import Request, apply
from x99oc.errors import ApplyError

REQ = Request(ratios=[39])


def boot(hw, paths):
    return guard.guarded(hw, lambda: apply(hw, REQ, paths), paths)


def reboot(hw, paths, boot_id):
    hw.reboot(boot_id)
    shutil.rmtree(paths.run, ignore_errors=True)


def test_clean_shutdown_or_timer_keeps_the_overclock(hw, paths):
    assert boot(hw, paths)
    guard.confirm(hw, paths)
    reboot(hw, paths, "boot-2")
    assert boot(hw, paths)


def test_crash_skips_until_cleared(hw, paths):
    boot(hw, paths)
    for boot_id in ("boot-2", "boot-3"):
        reboot(hw, paths, boot_id)
        assert not boot(hw, paths)
        assert hw.writes == []
        guard.confirm(hw, paths)  # clean shutdown of a skipped boot keeps the marker
    guard.clear(paths)
    assert boot(hw, paths)


def test_reapply_after_resume_in_the_same_boot(hw, paths):
    boot(hw, paths)
    assert boot(hw, paths)


def test_marker_is_written_before_any_hardware_write(hw, paths):
    def check():
        assert paths.pending.exists()
        assert hw.writes == []

    guard.guarded(hw, check, paths)


def test_failed_apply_leaves_the_marker(hw, paths):
    hw.ignore_new_ratios = True
    with pytest.raises(ApplyError):
        boot(hw, paths)
    assert paths.pending.exists()


def test_damaged_marker_skips(hw, paths):
    paths.state.mkdir()
    paths.pending.write_text("")
    assert guard.should_skip(hw, paths)
