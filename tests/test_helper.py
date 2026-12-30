import io
import json

import pytest

from x99oc import config, helper
from x99oc.errors import ValidationError
from x99oc.fake import STOCK_RATIOS, FakeStress, fake_service
from x99oc.gui import confirm


@pytest.fixture
def make(hw, paths):
    def build(cfg=None):
        stress = FakeStress()
        boot = fake_service(hw, paths)
        return helper.Helper(
            hw, paths, stress, lambda: ["tuned"], lambda: cfg or config.Config(), boot
        )

    return build


def call(h, op, **args):
    return helper.handle(h, json.dumps({"id": 1, "op": op, "args": args}))


def test_status_changes_nothing(hw, paths, make):
    reply = call(make(), "status", full=True)
    assert reply["ok"], reply
    result = reply["result"]
    assert result["system"]["ratios"][0] == 38
    assert result["system"]["conflicting_services"] == ["tuned"]
    assert result["telemetry"]["temperature_c"] == 41
    assert result["telemetry"]["core_volts"] == pytest.approx(1.120, abs=0.001)
    assert len(result["telemetry"]["busy_mhz"]) == 16
    assert not paths.stock.exists()
    assert all(w[2] == 0x150 and (w[3] >> 32) & 0xFF == 0x10 for w in hw.writes)


def test_quick_status_writes_no_msr(hw, make):
    assert "system" not in call(make(), "status")["result"]
    assert hw.writes == []


def test_apply_power_revert(hw, make):
    h = make()
    assert call(h, "apply", ratios=[39])["result"] == {"measured_mhz": 3900}
    assert call(h, "set-power", governor="ondemand", turbo=False, epb=4)["ok"]
    assert call(h, "revert")["result"] == {"reverted": True}
    assert hw.msr[0x1AD] == STOCK_RATIOS


@pytest.mark.parametrize(
    "op, args",
    [
        ("read-msr", {"reg": 0x1AD}),
        ("install-service", {"path": "/tmp/x"}),
        ("apply", {}),
        ("apply", {"ratios": [39.0]}),
        ("apply", {"ratios": [True]}),
        ("apply", {"ratios": "39"}),
        ("apply", {"ratios": [99]}),
        ("apply", {"ratios": [39], "msr": 1}),
        ("apply", {"core": {"offset_mv": "5"}}),
        ("apply", {"core": {"offset_mv": float("nan")}}),
        ("apply", {"core": {"offset_mv": 500}}),
        ("apply", {"core": {"volts": 1.2}}),
        ("apply", {"core": {"override": True}}),
        ("set-power", {"governor": "../etc"}),
        ("set-power", {"epb": 99}),
        ("stress-start", {"minutes": 2}),
        ("stress-start", {"minutes": "1"}),
        ("revert", {"path": "/"}),
    ],
)
def test_bad_requests_change_no_settings(hw, make, op, args):
    reply = call(make(), op, **args)
    assert not reply["ok"], reply
    assert hw.msr[0x1AD] == STOCK_RATIOS
    assert hw.domains == {0: 0, 2: 0}


def test_voltage_target_needs_the_config_option(make):
    h = make(config.Config(allow_unverified_voltage_target=True))
    assert call(h, "apply", core={"override": True, "volts": 1.1})["ok"]


def test_untested_hardware_needs_confirmation(hw, make, monkeypatch):
    monkeypatch.setattr("x99oc.cpu.CpuInfo.tested", False)
    h = make()
    assert "experimental" in call(h, "apply", ratios=[39])["error"]
    assert call(h, "apply", ratios=[39], experimental_ok=True)["ok"]


def test_nothing_is_changed_during_a_stress_test_except_by_revert(make):
    h = make()
    assert call(h, "apply", ratios=[39])["ok"]
    assert call(h, "stress-start", minutes=1)["ok"]
    assert "stress test is running" in call(h, "apply", ratios=[39])["error"]
    assert "stress test is running" in call(h, "set-power", turbo=False)["error"]
    assert call(h, "revert")["ok"]
    assert not h.stress.active()


def test_serve_survives_garbage(make):
    lines = 'nonsense\n[]\n{"id": 2}\n' + "x" * 10000 + '\n{"id": 3, "op": "status"}\n'
    out = io.StringIO()
    helper.serve(make(), io.StringIO(lines), out)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert replies[-1]["ok"] and replies[-1]["id"] == 3
    assert not any(r["ok"] for r in replies[:-1])


def test_config(tmp_path):
    path = tmp_path / "x99oc.conf"
    assert config.load(path) == config.Config()
    path.write_text("[limits]\noffset_max_mv = 200\n[voltage]\nallow_unverified_target = yes\n")
    loaded = config.load(path, require_root_owned=False)
    assert loaded.limits.offset_max_mv == 200
    assert loaded.allow_unverified_voltage_target
    with pytest.raises(ValidationError, match="owned by root"):
        config.load(path)
    path.write_text("[limits]\ntypo = 1\n")
    with pytest.raises(ValidationError, match="unknown limit"):
        config.load(path, require_root_owned=False)


def test_confirmations():
    system = {
        "stock_ratios": [38, 38, 36, 35],
        "mailbox": {"core": {"override": False, "volts": 0, "offset_mv": -20}, "cache": None},
    }
    assert confirm.reasons(system, {"ratios": [35]}) == []
    assert "36x with 4 active" in confirm.reasons(system, {"ratios": [36]})[0]
    raised = confirm.reasons(system, {"core": {"offset_mv": 0}})
    assert "raises the core voltage" in raised[0]
    lowered = confirm.reasons(system, {"core": {"offset_mv": -40}})
    assert not any("raises" in r for r in lowered)


def test_voltage_readout_follows_the_offset(make):
    h = make()
    assert call(h, "apply", ratios=[39], core={"offset_mv": -20})["ok"]
    volts = call(h, "status")["result"]["telemetry"]["core_volts"]
    assert volts == pytest.approx(1.100, abs=0.001)
