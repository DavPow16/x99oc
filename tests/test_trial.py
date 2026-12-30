import pytest

from x99oc.trial import run


def test_passes_and_leaves_stock(hw, paths, capsys):
    assert run(hw, paths)
    out = capsys.readouterr().out
    assert "clock under load: 3500 MHz" in out
    assert "mailbox core: 0x00000026" in out
    assert "revert OK" in out
    assert "mailbox max ratio left at 38" in out
    assert hw.domains == {0: 38, 2: 0}


def test_failed_apply_is_reported(hw, paths, capsys):
    hw.fail_writes.add(0x1AF)
    assert not run(hw, paths)
    assert "apply FAILED: step 'semaphore'" in capsys.readouterr().out


@pytest.mark.parametrize("change", ["ratios", "mailbox"])
def test_refuses_when_not_at_stock(hw, paths, change):
    if change == "ratios":
        hw.msr[0x1AD] = 0x2727272727272727
    else:
        hw.domains[0] = 39
    assert not run(hw, paths)
    assert all(w[2] == 0x150 and (w[3] >> 32) & 0xFF == 0x10 for w in hw.writes)


def test_refuses_a_second_run(hw, paths):
    assert run(hw, paths)
    assert not run(hw, paths)


def test_higher_ratio_takes_effect_and_is_reverted(hw, paths, capsys):
    assert run(hw, paths, ratio=39)
    out = capsys.readouterr().out
    assert "clock under load: 3900 MHz" in out
    assert "MSR 0x1ad: 0x2727272727272727" in out
    assert hw.active_ratios[-1] == 35


def test_ratio_without_effect_fails(hw, paths, capsys):
    hw.ignore_new_ratios = True
    assert not run(hw, paths, ratio=39)
    assert "step 'verify'" in capsys.readouterr().out


def test_reapply_reaches_the_clock_both_times(hw, paths, capsys):
    assert run(hw, paths, ratio=39, reapply=True)
    assert "second apply OK, clock under load: 3900 MHz" in capsys.readouterr().out
    assert not hw.capped
