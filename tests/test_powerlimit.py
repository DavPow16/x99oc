import json

import pytest

from x99oc import guard, service, tuner
from x99oc.apply import Request, apply, revert
from x99oc.errors import ApplyError, UnsupportedError, ValidationError
from x99oc.fake import FakeHardware, FakeStress, fake_service
from x99oc.gui import confirm
from x99oc.helper import Helper, handle
from x99oc.powerlimit import LimitRequest, describe, read_raw
from x99oc.state import load_stock

PACKAGE, CURRENT = 0x610, 0x601
STOCK_PACKAGE, STOCK_CURRENT = 0x0007854000158460, 0x10141400000578
RAISED = LimitRequest(long_w=200, short_w=240, current_a=200)


def test_the_readings_from_the_x99_decode(hw):
    assert describe(hw, read_raw(hw)) == {
        "long_w": 140,
        "short_w": 168,
        "current_a": 175,
        "long_w_locked": False,
        "short_w_locked": False,
        "current_a_locked": False,
    }


def test_apply_changes_only_the_limit_fields_and_revert_restores(hw, paths):
    apply(hw, Request(power_limits=RAISED), paths)
    assert hw.msr[PACKAGE] == 0x0007878000158640
    assert hw.msr[CURRENT] == 0x10141400000640
    revert(hw, paths)
    assert (hw.msr[PACKAGE], hw.msr[CURRENT]) == (STOCK_PACKAGE, STOCK_CURRENT)


def test_one_limit_alone(hw, paths):
    apply(hw, Request(power_limits=LimitRequest(current_a=190)), paths)
    assert hw.msr[PACKAGE] == STOCK_PACKAGE and describe(hw, read_raw(hw))["current_a"] == 190


@pytest.mark.parametrize(
    "request_", [LimitRequest(long_w=251), LimitRequest(short_w=60), LimitRequest(current_a=221)]
)
def test_out_of_range_is_refused_before_any_write(hw, paths, request_):
    with pytest.raises(ValidationError):
        apply(hw, Request(power_limits=request_), paths)
    assert not [w for w in hw.writes if w[2] in (PACKAGE, CURRENT)]


@pytest.mark.parametrize("reg, bit, name", [(PACKAGE, 63, "long_w"), (CURRENT, 31, "current_a")])
def test_a_locked_register_is_refused(hw, paths, reg, bit, name):
    hw.msr[reg] |= 1 << bit
    with pytest.raises(UnsupportedError, match="locked"):
        apply(hw, Request(power_limits=LimitRequest(**{name: 190})), paths)
    assert not [w for w in hw.writes if w[2] == reg]
    revert(hw, paths)  # nothing to restore, so the locked register is left alone
    assert not [w for w in hw.writes if w[2] == reg]


def test_a_failed_write_reverts(hw, paths):
    hw.fail_writes.add(CURRENT)
    with pytest.raises(ApplyError, match="power limits"):
        apply(hw, Request([39], power_limits=RAISED), paths)
    assert hw.msr[PACKAGE] == STOCK_PACKAGE


def test_other_models_are_refused(paths):
    hw = FakeHardware(model=0x4F)
    with pytest.raises(UnsupportedError, match="Haswell-E"):
        apply(hw, Request(power_limits=RAISED), paths)


def test_a_capture_from_an_earlier_version_gets_the_limits(hw, paths):
    apply(hw, Request([39]), paths)
    old = json.loads(paths.stock.read_text())
    del old["limits"]
    paths.stock.write_text(json.dumps(old))
    apply(hw, Request(power_limits=RAISED), paths)
    assert load_stock(paths).limits == {PACKAGE: STOCK_PACKAGE, CURRENT: STOCK_CURRENT}


def test_limits_are_saved_and_applied_at_boot(hw, paths):
    paths.state.mkdir(exist_ok=True)
    boot = fake_service(hw, paths)
    apply(hw, Request(power_limits=LimitRequest(current_a=200)), paths)
    boot.install()
    saved = service.read(boot.path, False)
    assert (saved.current_a, saved.long_w) == (200, None)
    guard.confirm(hw, paths)
    hw.reboot("boot-2")
    for f in paths.run.glob("*"):
        f.unlink()
    assert service.boot(hw, paths, boot.path, require_root_owned=False) == "applied"
    assert describe(hw, read_raw(hw))["current_a"] == 200


def test_every_tuning_point_runs_with_the_plan_limits(hw, paths):
    from test_tuner import Rig, ratio_plan

    rig = Rig(hw, paths)
    seen = []
    rig.fails = lambda r, o: seen.append(describe(hw, read_raw(hw))["current_a"])
    rig.tuner().start(ratio_plan(offset_limit_mv=0, current_a=200))
    record = rig.run_until_over()
    assert record["state"] == "done" and set(seen) == {200}
    assert hw.msr[CURRENT] == STOCK_CURRENT


def test_a_plan_outside_the_limits_is_refused(hw, paths):
    from test_tuner import Rig, ratio_plan

    with pytest.raises(ValidationError):
        Rig(hw, paths).tuner().start(ratio_plan(long_w=400))
    assert tuner.load(paths) is None


def test_the_helper_applies_limits(hw, paths):
    paths.state.mkdir(exist_ok=True)
    helper = Helper(hw, paths, FakeStress(), lambda: [], boot_service=fake_service(hw, paths))

    def call(op, **args):
        return handle(helper, json.dumps({"id": 1, "op": op, "args": args}))

    assert call("apply", power_limits={"long_w": 180})["ok"]
    assert call("status", full=True)["result"]["system"]["power_limits"]["long_w"] == 180
    assert not call("apply", power_limits={"msr": 1})["ok"]
    assert not call("apply", power_limits={"long_w": "180"})["ok"]


def test_raising_a_limit_needs_confirmation():
    system = {"power_limits": {"long_w": 140, "short_w": 168, "current_a": 175}}
    assert confirm.reasons(system, {"power_limits": {"current_a": 190}})
    assert not confirm.reasons(system, {"power_limits": {"current_a": 175, "long_w": 100}})
