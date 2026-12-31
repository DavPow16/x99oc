import json

import pytest

from x99oc import mailbox, service, tuner, watchdog
from x99oc.apply import Request, apply, set_power
from x99oc.config import Config
from x99oc.errors import ValidationError, X99Error
from x99oc.fake import STOCK_RATIOS, FakeControl, FakeStress, FakeSystem, fake_service
from x99oc.helper import Helper, handle
from x99oc.limits import VoltageRequest
from x99oc.power import PowerRequest
from x99oc.tuner import Done, Plan, Step, next_step


class Crash(BaseException):
    """The computer goes down: nothing after this point runs."""


def ratio_plan(**changes):
    values = {"goal": "ratio", "ratio": 40, "max_ratio": 43, "offset_limit_mv": 30}
    return Plan(**values | {"max_temp": 80} | changes)


def undervolt_plan(**changes):
    values = {"goal": "undervolt", "ratio": 40, "max_ratio": 40, "offset_limit_mv": -60}
    return Plan(**values | {"max_temp": 80} | changes)


def search(plan, outcome):
    """Run the search against `outcome(step) -> result`."""
    history = []
    for _ in range(100):
        step = next_step(plan, history)
        if isinstance(step, Done):
            return step, [(h["stage"], h["ratio"], h["offset_mv"]) for h in history]
        entry = {"stage": step.stage, "ratio": step.ratio, "offset_mv": step.offset_mv}
        history.append(entry | {"result": outcome(step)})
    raise AssertionError("the search did not end")


def needs(table):
    """Pass if the offset is at least what the ratio needs. A missing ratio never passes."""
    return lambda s: "pass" if s.offset_mv >= table.get(s.ratio, 1000) else "fail"


def test_ratio_search_adds_voltage_only_after_a_failure():
    done, tried = search(ratio_plan(), needs({40: 0, 41: 20}))
    assert done.result == (41, 20)
    assert tried == [
        ("baseline", 40, 0),
        ("screen", 41, 0),
        ("screen", 41, 10),
        ("screen", 41, 20),
        ("screen", 42, 20),
        ("screen", 42, 30),
        ("validate", 41, 20),
    ]


def test_ratio_search_steps_down_when_validation_fails():
    def outcome(step):
        if step.stage == "validate":
            return "crash" if step.ratio == 41 else "pass"
        return "pass" if step.ratio <= 41 else "fail"

    done, tried = search(ratio_plan(offset_limit_mv=0), outcome)
    assert done.result == (40, 0)
    assert tried[-2:] == [("validate", 41, 0), ("validate", 40, 0)]


def test_ratio_search_stops_at_the_highest_ratio():
    done, tried = search(ratio_plan(max_ratio=41), needs({40: 0, 41: 0, 42: 0}))
    assert done.result == (41, 0)
    assert max(ratio for _, ratio, _ in tried) == 41


def test_a_failed_point_is_never_retried():
    done, tried = search(ratio_plan(), lambda s: "fail" if s.ratio > 40 else "pass")
    assert done.result == (40, 0)
    assert len(tried) == len(set(tried))


def test_a_failing_start_gets_every_voltage_before_the_search_ends():
    done, tried = search(ratio_plan(), lambda s: "fail")
    assert done.result is None
    assert tried == [("baseline", 40, o) for o in (0, 10, 20, 30)]


def test_the_search_starts_at_the_given_offset():
    plan = ratio_plan(ratio=41, max_ratio=41, start_offset_mv=10)
    done, tried = search(plan, lambda s: "pass")
    assert done.result == (41, 10)
    assert tried == [("baseline", 41, 10), ("validate", 41, 10)]


def test_a_failed_validation_gets_more_voltage_before_a_lower_ratio():
    def outcome(step):
        if step.stage == "validate":
            return "pass" if step.offset_mv >= 20 else "crash"
        return "pass" if step.ratio <= 41 else "fail"

    done, tried = search(ratio_plan(max_ratio=41), outcome)
    assert done.result == (41, 20)
    assert tried[-3:] == [("validate", 41, o) for o in (0, 10, 20)]


def test_undervolt_keeps_a_margin():
    done, tried = search(undervolt_plan(), lambda s: "pass" if s.offset_mv >= -40 else "fail")
    assert done.result == (40, -30)
    assert tried[-2:] == [("screen", 40, -50), ("validate", 40, -30)]


def test_undervolt_margin_applies_at_the_limit_too():
    done, _ = search(undervolt_plan(), lambda s: "pass")
    assert done.result == (40, -50)


def test_undervolt_raises_the_voltage_until_validation_passes():
    def outcome(step):
        if step.stage == "validate":
            return "pass" if step.offset_mv >= -10 else "fail"
        return "pass"

    done, _ = search(undervolt_plan(), outcome)
    assert done.result == (40, -10)


def test_undervolt_with_nothing_below_stock():
    done, tried = search(undervolt_plan(), lambda s: "pass" if s.offset_mv == 0 else "fail")
    assert done.result == (40, 0)
    assert tried[-1] == ("validate", 40, 0)


def cores_plan(**changes):
    values = {"goal": "cores", "ratio": 41, "max_ratio": 43, "offset_limit_mv": 30}
    return Plan(**values | {"max_temp": 80, "start_offset_mv": 10} | changes)


def tiers(outcome, plan=None):
    history = []
    for _ in range(100):
        step = next_step(plan or cores_plan(), history)
        if isinstance(step, Done):
            return step, history
        history.append(vars(step) | {"result": outcome(step)})
    raise AssertionError("the search did not end")


def test_cores_tunes_six_then_four_then_two():
    limits = {6: 42, 4: 42, 2: 43}
    done, history = tiers(lambda s: "fail" if s.cores and s.ratio > limits[s.cores] else "pass")
    assert done.result == ([43, 43, 42, 42, 42, 42, 41, 41], 10)
    assert [h["cores"] for h in history if h["stage"] == "screen"][:2] == [6, 6]
    assert history[-1]["stage"] == "validate"


def test_cores_uses_all_the_voltage_before_closing_a_tier():
    done, history = tiers(lambda s: "crash" if s.cores == 6 else "pass")
    assert [h["offset_mv"] for h in history if h["cores"] == 6] == [10, 20, 30]
    assert done.result[0] == [43, 43, 43, 43, 41, 41, 41, 41]


def test_an_unreached_ratio_is_not_counted_or_retried_with_more_voltage():
    done, history = tiers(lambda s: "unreached" if s.cores else "pass")
    assert done.result is None
    assert [(h["cores"], h["offset_mv"]) for h in history[1:]] == [(6, 10), (4, 10), (2, 10)]


def test_a_failed_table_gets_voltage_then_lower_ratios():
    def outcome(step):
        if step.stage == "validate":
            return "fail" if step.ratio == 43 else "pass"
        return "pass"

    done, history = tiers(outcome)
    assert done.result == ([42] * 6 + [41, 41], 10)
    assert [h["offset_mv"] for h in history if h["stage"] == "validate"] == [10, 20, 30, 10]


def test_a_cores_run_tests_each_tier_under_light_load(rig, hw):
    rig.tuner().start(cores_plan(ratio=40, max_ratio=41, offset_limit_mv=10))
    record = rig.run_until_over()
    assert record["result"] == [[41] * 6 + [40, 40], 10], record["history"]
    screens = [h for h in record["history"] if h["stage"] == "screen"]
    assert screens[0]["light_mhz"] == {"5": 4100, "6": 4100}
    assert {len(x) for x in rig.system.loads if x} >= {5, 6}
    assert at_stock(hw)


def test_a_clock_that_stays_low_under_light_load_is_unreached(rig, hw):
    start = rig.system.start_stress

    def all_cores_counted_active(phase, seconds, log, cpus=None):
        process = start(phase, seconds, log, cpus)
        hw.load_cores = None
        return process

    rig.system.start_stress = all_cores_counted_active
    rig.tuner().start(cores_plan(ratio=40, max_ratio=41, offset_limit_mv=10))
    record = rig.run_until_over()
    assert [h["result"] for h in record["history"]] == ["pass"] + ["unreached"] * 3
    assert record["result"] is None


def test_a_clock_that_did_not_hold_gets_no_more_voltage():
    def outcome(step):
        return "unreached" if step.ratio == 41 and step.stage == "validate" else "pass"

    done, tried = search(ratio_plan(max_ratio=41), outcome)
    assert done.result == (40, 0)
    assert tried[-2:] == [("validate", 41, 0), ("validate", 40, 0)]


def drop_the_clock(hw, system, after):
    """From `after` seconds into each load, run one ratio low, as a current limit does."""
    start, sleep = system.start_stress, hw.sleep
    began = [None]

    def start_stress(phase, seconds, log, cpus=None):
        began[0] = hw.clock
        return start(phase, seconds, log, cpus)

    def throttle(seconds):
        ratios = hw.active_ratios
        under_test = system.process is not None and not system.process.killed
        if under_test and hw.loaded and hw.clock - began[0] >= after and ratios[0] > 40:
            hw.active_ratios = [r - 1 for r in ratios]
            sleep(seconds)
            hw.active_ratios = ratios
        else:
            sleep(seconds)

    system.start_stress, hw.sleep = start_stress, throttle


def test_a_clock_that_drops_late_in_a_test_does_not_count(rig, hw):
    drop_the_clock(hw, rig.system, after=500)  # one sixth of each 10 minute phase
    rig.tuner().start(ratio_plan(offset_limit_mv=10))
    record = rig.run_until_over()
    assert results(record)[1] == (41, 0, "unreached")
    assert "was NOT held" in record["history"][1]["reason"]
    assert record["result"] == [40, 0]
    assert [h["offset_mv"] for h in record["history"] if h["ratio"] == 41] == [0]


def test_a_brief_dip_is_reported_and_allowed(hw, paths):
    system = FakeSystem(hw)
    apply(hw, Request([41]), paths)
    drop_the_clock(hw, system, after=58)
    status = watchdog.run(hw, system, 1, paths=paths)
    assert status["low_s"] and watchdog.clock_held(status)
    assert "NOT held" not in watchdog.describe_low(status)


def test_stopped_entries_are_ignored():
    history = [{"stage": "baseline", "ratio": 40, "offset_mv": 0, "result": "stopped"}]
    assert next_step(ratio_plan(), history) == Step("baseline", 40, 0)


class Rig:
    def __init__(self, hw, paths):
        paths.state.mkdir(exist_ok=True)
        self.hw, self.paths = hw, paths
        self.system = FakeSystem(hw)
        self.control = FakeControl()
        self.service = fake_service(hw, paths)
        self.boot = 1
        self.clock = 0.0
        self.stop = False
        self.apply_at_start = []  # (ratio, offset) on the CPU when each load started
        self.fails = lambda ratio, offset: None  # "fail" or "crash"
        start = self.system.start_stress

        def start_stress(phase, seconds, log, cpus=None):
            point = (hw.active_ratios[0], offset(hw))
            self.apply_at_start.append(point)
            outcome = self.fails(*point)
            if outcome == "crash":
                raise Crash
            self.system.exit_code = 1 if outcome == "fail" else 0
            return start(phase, seconds, log, cpus)

        self.system.start_stress = start_stress

    def tuner(self):
        return tuner.Tuner(
            self.hw,
            self.system,
            self.control,
            self.service,
            self.paths,
            Config,
            lambda: self.clock + self.hw.clock,
            stop_requested=lambda: self.stop,
        )

    def reboot(self):
        self.clock += self.hw.clock
        self.boot += 1
        self.hw.reboot(f"boot-{self.boot}")
        for f in self.paths.run.glob("*"):
            f.unlink()

    def run_until_over(self):
        """Run, rebooting after each crash, as the enabled unit would."""
        for _ in range(30):
            try:
                self.tuner().run()
                return tuner.load(self.paths)
            except Crash:
                self.reboot()
        raise AssertionError("never finished")


def offset(hw):
    return round(mailbox.DomainData.decode(hw.domains[mailbox.CORE]).offset / 1.024)


def results(record):
    return [(h["ratio"], h["offset_mv"], h["result"]) for h in record["history"]]


@pytest.fixture
def rig(hw, paths):
    return Rig(hw, paths)


def at_stock(hw):
    return hw.msr[0x1AD] == STOCK_RATIOS and offset(hw) == 0


def test_a_run_finds_the_result_and_cleans_up(rig, hw):
    rig.fails = lambda r, o: "fail" if r > 41 else None
    rig.tuner().start(ratio_plan(offset_limit_mv=0))
    assert rig.control.enabled
    record = rig.run_until_over()
    assert record["state"] == "done" and record["result"] == [41, 0]
    assert results(record)[-1] == (41, 0, "pass")
    assert at_stock(hw)
    assert not rig.control.enabled and not rig.control.recovery
    assert service.read(rig.service.path, False) is None


def test_each_point_is_on_the_cpu_while_it_is_tested(rig):
    rig.tuner().start(undervolt_plan(offset_limit_mv=-20))
    record = rig.run_until_over()
    assert record["result"] == [40, -10]
    assert list(dict.fromkeys(rig.apply_at_start)) == [(40, 0), (40, -10), (40, -20)]


def test_a_crash_is_recorded_and_the_run_carries_on(rig, hw):
    rig.fails = lambda r, o: "crash" if r > 40 else None
    rig.tuner().start(ratio_plan(offset_limit_mv=10))
    record = rig.run_until_over()
    assert results(record)[1:] == [(41, 0, "crash"), (41, 10, "crash"), (40, 0, "pass")]
    assert record["state"] == "done" and record["result"] == [40, 0]
    assert at_stock(hw) and not rig.control.enabled


def test_the_crash_limit_stops_the_run(rig):
    rig.fails = lambda r, o: "crash" if r > 40 else None
    rig.tuner().start(ratio_plan(max_crashes=1))
    record = rig.run_until_over()
    assert record["reason"] == "reached 1 crashes"
    assert results(record)[-1] == (41, 0, "crash")


def test_a_crash_at_the_known_good_point_stops_the_run(rig):
    rig.fails = lambda r, o: "crash"
    rig.tuner().start(ratio_plan(offset_limit_mv=10))
    record = rig.run_until_over()
    assert results(record) == [(40, 0, "crash"), (40, 10, "crash")]
    assert "starting point failed" in record["reason"] and record["result"] is None


def test_save_for_boot(rig):
    rig.fails = lambda r, o: "fail" if r > 40 else None
    rig.tuner().start(ratio_plan(offset_limit_mv=0, save=True))
    record = rig.run_until_over()
    assert record["reason"].endswith("saved for boot")
    assert rig.service.units.enabled()
    assert service.read(rig.service.path, False).ratios == [40] * 8


def test_saving_keeps_the_saved_governor(rig, hw, paths):
    set_power(hw, PowerRequest(epb=0), paths)
    rig.service.install()
    rig.fails = lambda r, o: "fail" if r > 40 else None
    rig.tuner().start(ratio_plan(offset_limit_mv=0, save=True))
    rig.run_until_over()
    assert service.read(rig.service.path, False).epb == 0


def test_earlier_voltage_is_not_part_of_a_test(rig, hw, paths):
    apply(
        hw, Request(core=VoltageRequest(offset_mv=-50), cache=VoltageRequest(offset_mv=-50)), paths
    )
    rig.tuner().start(ratio_plan(offset_limit_mv=0))
    rig.fails = lambda r, o: setattr(rig, "stop", True)
    rig.run_until_over()
    assert rig.apply_at_start == [(40, 0)]


def test_nothing_is_applied_at_boot_during_a_run(rig, hw, paths):
    apply(hw, Request([39]), paths)
    rig.service.install()
    rig.tuner().start(ratio_plan())
    assert not paths.pending.exists()
    rig.reboot()
    message = service.boot(hw, paths, rig.service.path, require_root_owned=False)
    assert "tuning" in message and at_stock(hw)


def test_waits_after_a_reboot_and_can_be_stopped_then(rig, hw):
    rig.tuner().start(ratio_plan())
    rig.reboot()
    sleep = hw.sleep

    def stop_after_a_while(seconds):
        sleep(seconds)
        rig.stop = hw.clock >= 30

    hw.sleep = stop_after_a_while
    rig.tuner().run()
    record = tuner.load(rig.paths)
    assert record["state"] == "stopped" and record["history"] == []
    assert rig.apply_at_start == []


def test_user_stop_during_a_test(rig, hw):
    rig.tuner().start(ratio_plan())
    rig.fails = lambda r, o: setattr(rig, "stop", True)
    record = rig.run_until_over()
    assert record["state"] == "stopped" and results(record) == [(40, 0, "stopped")]
    assert at_stock(hw) and not rig.control.enabled


def test_a_shutdown_during_a_test_counts_as_a_crash(rig):
    rig.tuner().start(ratio_plan())

    def shut_down(r, o):
        rig.stop = rig.control.stopping = True

    rig.fails = shut_down
    rig.tuner().run()
    rig.tuner().post()
    assert tuner.load(rig.paths)["state"] == "running" and rig.control.enabled
    rig.stop = rig.control.stopping = False
    rig.fails = lambda r, o: None
    rig.reboot()
    record = rig.run_until_over()
    assert results(record)[0] == (40, 0, "crash")


def test_time_limit(rig, hw):
    rig.tuner().start(ratio_plan(max_hours=1))
    record = rig.run_until_over()
    assert record["reason"] == "reached the time limit"
    assert record["history"][-1]["result"] == "stopped"
    assert at_stock(hw)


def test_a_broken_stress_test_is_not_blamed_on_the_point(rig, hw):
    def broken(phase, seconds, log, cpus=None):
        raise OSError("no stress-ng")

    rig.system.start_stress = broken
    rig.tuner().start(ratio_plan())
    record = rig.run_until_over()
    assert record["state"] == "error" and "no stress-ng" in record["reason"]
    assert at_stock(hw) and not rig.control.enabled


def test_a_clock_that_does_not_take_is_a_failure(rig, hw):
    write = hw.write_msr

    def ignore_41(c, reg, value):
        hw.ignore_new_ratios = reg == 0x1AF and hw.msr[0x1AD] & 0xFF == 41
        write(c, reg, value)

    hw.write_msr = ignore_41
    rig.tuner().start(ratio_plan(offset_limit_mv=0))
    record = rig.run_until_over()
    assert (41, 0, "fail") in results(record)
    assert record["result"] == [40, 0]


def test_x99oc_off_ends_the_run(rig, hw, monkeypatch):
    rig.tuner().start(ratio_plan())
    read = hw.read
    monkeypatch.setattr(hw, "read", lambda p: "x99oc.off" if p == "/proc/cmdline" else read(p))
    rig.tuner().run()
    assert tuner.load(rig.paths)["state"] == "stopped" and not rig.control.enabled


def test_a_damaged_record_ends_the_run(rig, paths):
    rig.tuner().start(ratio_plan())
    tuner.record_file(paths).write_text("{")
    assert tuner.active(paths)
    rig.tuner().run()
    assert tuner.load(paths)["state"] == "error"
    assert not tuner.active(paths) and not rig.control.enabled


def test_a_hung_tuner_is_closed_by_post(rig, hw):
    rig.tuner().start(ratio_plan())
    rig.tuner().post()
    assert tuner.load(rig.paths)["state"] == "error"
    assert not rig.control.enabled


@pytest.mark.parametrize(
    "plan",
    [
        ratio_plan(goal="speed"),
        ratio_plan(ratio=20),
        ratio_plan(max_ratio=39),
        ratio_plan(start_offset_mv=40),
        ratio_plan(start_offset_mv=15),
        ratio_plan(start_offset_mv=-10),
        undervolt_plan(start_offset_mv=10),
        cores_plan(max_ratio=41),
        ratio_plan(max_ratio=60),
        ratio_plan(offset_limit_mv=-10),
        ratio_plan(offset_limit_mv=25),
        ratio_plan(offset_limit_mv=200),
        undervolt_plan(offset_limit_mv=0),
        undervolt_plan(offset_limit_mv=-200),
        ratio_plan(max_temp=95),
        ratio_plan(max_hours=0),
        ratio_plan(max_crashes=0),
    ],
)
def test_bad_plans_are_refused_before_anything_is_written(rig, hw, paths, plan):
    with pytest.raises(ValidationError):
        rig.tuner().start(plan)
    assert not rig.control.enabled and tuner.load(paths) is None and hw.writes == []


def test_the_helper_blocks_other_changes_and_can_stop(rig, hw, paths):
    helper = Helper(hw, paths, FakeStress(), lambda: [], Config, rig.service, rig.tuner())

    def call(op, **args):
        return handle(helper, json.dumps({"id": 1, "op": op, "args": args}))

    numbers = {"ratio": 40, "max_ratio": 42, "offset_limit_mv": 30, "max_temp": 80}
    numbers["start_offset_mv"] = 10
    started = call("tune-start", goal="ratio", max_hours=24, max_crashes=6, **numbers)
    assert started["ok"], started
    for op, args in (
        ("apply", {"ratios": [39]}),
        ("set-power", {"epb": 0}),
        ("stress-start", {"minutes": 1}),
        ("install-service", {}),
    ):
        assert "auto tuning" in call(op, **args)["error"]
    assert call("status")["result"]["tune"]["active"]
    assert call("stress-stop")["ok"]
    assert tuner.load(paths)["state"] == "stopped" and not rig.control.enabled


def test_tune_start_needs_every_number(rig, hw, paths):
    helper = Helper(hw, paths, FakeStress(), lambda: [], Config, rig.service, rig.tuner())
    with pytest.raises(X99Error, match="missing"):
        helper.call("tune-start", {"goal": "ratio"})


def test_the_watchdog_marks_instability(hw, paths):
    system = FakeSystem(hw)
    system.exit_code = 2
    assert watchdog.run(hw, system, 1, paths=paths)["unstable"]
