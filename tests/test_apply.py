import pytest

from x99oc import cpu, mailbox, power
from x99oc.apply import Request, apply, revert, set_power
from x99oc.errors import ApplyError, StateError, UnsupportedError, ValidationError
from x99oc.fake import STOCK_RATIOS, FakeHardware
from x99oc.limits import VoltageRequest
from x99oc.state import load_stock

GOV = power.cpufreq(0, "scaling_governor")
MAX = power.cpufreq(0, "scaling_max_freq")


def settings(hw):
    return (hw.msr[0x1AD], dict(hw.domains), hw.active_ratios, hw.linux_max, dict(hw.sys))


def with_mailbox_ratio(values, ratio):
    """Revert leaves the last max ratio in the core mailbox."""
    low, domains, *rest = values
    return (low, {**domains, 0: ratio}, *rest)


def test_apply_all_core(hw, paths):
    apply(hw, Request(ratios=[39]), paths)
    assert hw.msr[0x1AD] == 0x2727272727272727
    assert hw.domains[0] & 0xFF == 39
    assert hw.msr[0x1AF] & ~(1 << 63) == 0x2323
    assert hw.active_ratios == [39] * 8
    assert hw.linux_max == 3_900_000
    assert hw.sys[power.PSTATE] == "passive"
    assert hw.sys[GOV] == "schedutil"
    assert hw.sys[MAX] == "3900000"
    assert not hw.loaded


def test_apply_order(hw, paths):
    apply(hw, Request(ratios=[39]), paths)
    events = []
    for w in hw.writes:
        if w[0] == "msr" and w[2] == mailbox.MSR:
            name = "mailbox write" if (w[3] >> 32) & 0xFF == mailbox.WRITE else None
        elif w[0] == "msr":
            name = {0x1AD: "ratios", 0x1AF: "semaphore"}[w[2]]
        else:
            name = "toggle" if w[1] == power.PSTATE else None
        if name and (not events or events[-1] != name):
            events.append(name)
    assert events == ["mailbox write", "ratios", "semaphore", "toggle"]


def test_user_power_settings_survive_the_toggle(hw, paths):
    set_power(
        hw,
        power.PowerRequest(governor="ondemand", max_khz=3_000_000, turbo=False, epb=4),
        paths,
    )
    apply(hw, Request(ratios=[39]), paths)
    assert hw.sys[GOV] == "ondemand"
    assert hw.sys[MAX] == "3000000"
    assert hw.sys[power.NO_TURBO] == "1"
    assert hw.sys[power.epb_path(0)] == "4"


def test_voltage_only_leaves_ratios_alone(hw, paths):
    apply(hw, Request(core=VoltageRequest(offset_mv=-50)), paths)
    assert mailbox.DomainData.decode(hw.domains[0]) == mailbox.DomainData(0, 0, False, -51)
    assert hw.msr[0x1AD] == STOCK_RATIOS
    assert all(w[2] == mailbox.MSR for w in hw.writes)


def test_revert_restores_first_capture(hw, paths):
    original = settings(hw)
    apply(hw, Request(ratios=[39], core=VoltageRequest(offset_mv=20)), paths)
    apply(hw, Request(ratios=[40], cache=VoltageRequest(offset_mv=20)), paths)
    set_power(hw, power.PowerRequest(governor="performance", mode="active"), paths)
    assert revert(hw, paths)
    assert settings(hw) == with_mailbox_ratio(original, 40)


def test_apply_after_revert_reaches_the_new_clock(hw, paths):
    apply(hw, Request(ratios=[39]), paths)
    revert(hw, paths)
    assert apply(hw, Request(ratios=[39]), paths) == 3900
    assert not hw.capped


def test_revert_restores_a_nonzero_mailbox_ratio(hw, paths):
    hw.domains[0] = 38
    apply(hw, Request(ratios=[39]), paths)
    revert(hw, paths)
    assert hw.domains[0] == 38


def test_revert_without_changes_writes_nothing(hw, paths):
    assert revert(hw, paths) is False
    assert hw.writes == []


@pytest.mark.parametrize(
    "fault, step",
    [
        (0x1AD, "turbo ratios"),
        (0x1AF, "semaphore"),
        (power.PSTATE, "driver reload"),
    ],
)
def test_failed_step_is_named(hw, paths, fault, step):
    hw.fail_writes.add(fault)
    with pytest.raises(ApplyError) as e:
        apply(hw, Request(ratios=[39]), paths)
    assert e.value.step == step
    assert hw.msr[0x1AD] == STOCK_RATIOS
    assert not hw.capped
    assert hw.active_ratios[0] == 38


def test_unchanged_clock_is_caught_and_reverted(hw, paths):
    original = settings(hw)
    hw.ignore_new_ratios = True
    with pytest.raises(ApplyError) as e:
        apply(hw, Request(ratios=[39]), paths)
    assert e.value.step == "verify"
    assert not e.value.revert_errors
    assert settings(hw) == with_mailbox_ratio(original, 39)


def test_incomplete_revert_is_reported(hw, paths):
    hw.fail_writes.add(0x1AD)
    with pytest.raises(ApplyError, match="REVERT INCOMPLETE"):
        apply(hw, Request(ratios=[39]), paths)


def test_interrupt_reverts(hw, paths, monkeypatch):
    def interrupted():
        raise KeyboardInterrupt

    monkeypatch.setattr(hw, "load", interrupted)
    with pytest.raises(KeyboardInterrupt):
        apply(hw, Request(ratios=[39]), paths)
    assert hw.msr[0x1AD] == STOCK_RATIOS


def test_locked_cpu(hw, paths):
    hw.msr[0x194] |= 1 << 20
    with pytest.raises(UnsupportedError, match="locked"):
        apply(hw, Request(ratios=[39]), paths)
    assert hw.writes == []
    set_power(hw, power.PowerRequest(governor="performance"), paths)
    assert hw.sys[GOV] == "performance"
    assert revert(hw, paths)
    assert hw.sys[GOV] == "schedutil"


def test_invalid_request_changes_nothing(hw, paths):
    original = settings(hw)
    with pytest.raises(ValidationError):
        apply(hw, Request(ratios=[39], core=VoltageRequest(offset_mv=500)), paths)
    assert settings(hw) == original


def test_ratio_limit_does_not_ratchet(hw, paths):
    apply(hw, Request(ratios=[43]), paths)
    with pytest.raises(ValidationError):
        apply(hw, Request(ratios=[44]), paths)


def test_dead_mailbox_disables_voltage_only(hw, paths):
    hw.mailbox_status = 1
    with pytest.raises(UnsupportedError, match="mailbox"):
        apply(hw, Request(core=VoltageRequest(offset_mv=-10)), paths)
    apply(hw, Request(ratios=[39]), paths)
    assert hw.active_ratios == [39] * 8


def test_unknown_model_gets_no_semaphore(paths):
    hw = FakeHardware(model=0x4F)
    with pytest.raises(ApplyError) as e:
        apply(hw, Request(ratios=[39]), paths)
    assert e.value.step == "verify"
    assert not any(w[0] == "msr" and w[2] in (0x1AF, 0x1AC) for w in hw.writes)


def test_twelve_cores(paths):
    hw = FakeHardware(cores=12)
    apply(hw, Request(ratios=[39]), paths)
    assert cpu.unpack_ratios(hw.msr[0x1AD], hw.msr[0x1AE], 12) == [39] * 12


def test_damaged_stock_file_blocks_writes(hw, paths):
    paths.run.mkdir()
    paths.stock.write_text("{")
    with pytest.raises(StateError):
        apply(hw, Request(ratios=[39]), paths)
    assert hw.writes == []


def test_failed_capture_writes_no_settings(hw, paths, monkeypatch):
    def fail(*_):
        raise OSError("disk full")

    monkeypatch.setattr("x99oc.state.write_durably", fail)
    with pytest.raises(OSError):
        apply(hw, Request(ratios=[39]), paths)
    assert hw.msr[0x1AD] == STOCK_RATIOS
    assert load_stock(paths) is None


def test_governor_controls_work_under_lockdown(hw, paths):
    hw.lockdown = True
    set_power(hw, power.PowerRequest(governor="performance"), paths)
    assert hw.sys[GOV] == "performance"
    assert revert(hw, paths)
    assert hw.sys[GOV] == "schedutil"
    with pytest.raises(ApplyError, match="lockdown.*reverted to stock"):
        apply(hw, Request(ratios=[39]), paths)


def test_minimum_above_current_maximum_raises_the_maximum(hw, paths):
    set_power(hw, power.PowerRequest(max_khz=2_000_000), paths)
    set_power(hw, power.PowerRequest(min_khz=3_000_000), paths)
    assert hw.sys[MAX] == "3000000"
    assert hw.sys[power.cpufreq(0, "scaling_min_freq")] == "3000000"


@pytest.mark.parametrize("works", [True, False])
def test_state_under_load_is_reported(hw, paths, monkeypatch, works):
    if not works:  # as seen on the X99: the maximum reads 39x but the clock is 38x
        monkeypatch.setattr("x99oc.apply.measure_mhz", lambda *_: {0: 3800.0})
    seen = []
    if works:
        apply(hw, Request(ratios=[39]), paths, observe=seen.append)
    else:
        with pytest.raises(ApplyError, match="3800 MHz, expected 3900"):
            apply(hw, Request(ratios=[39]), paths, observe=seen.append)
    assert "turbo ratios (0x1AD): 0x2727272727272727" in seen[0]
    assert "max_perf_pct: unreadable" in seen[0]


@pytest.mark.parametrize("low_samples, passes", [(1, True), (2, True), (3, False)])
def test_a_brief_low_clock_is_measured_again(hw, paths, monkeypatch, low_samples, passes):
    samples = iter([3800.0] * low_samples + [3900.0] * 3)
    monkeypatch.setattr("x99oc.apply.measure_mhz", lambda *_: {0: next(samples)})
    if passes:
        assert apply(hw, Request(ratios=[39]), paths) == 3900
    else:
        with pytest.raises(ApplyError, match="3800 MHz"):
            apply(hw, Request(ratios=[39]), paths)
