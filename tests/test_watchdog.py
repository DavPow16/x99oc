import os
import shutil

import pytest

from x99oc import service, watchdog
from x99oc.apply import Request, apply
from x99oc.errors import ValidationError
from x99oc.fake import STOCK_RATIOS, FakeSystem
from x99oc.limits import VoltageRequest
from x99oc.status import report


@pytest.fixture
def system(hw, paths):
    apply(hw, Request(ratios=[39]), paths)
    return FakeSystem(hw)


def overclocked(hw):
    return hw.msr[0x1AD] == 0x2727272727272727


def test_pass_keeps_the_settings(hw, system, paths):
    status = watchdog.run(hw, system, 1, paths=paths)
    assert status["state"] == "passed"
    assert status["avg_mhz"] == 3900
    assert status["peak_c"] == 41
    assert status["limit_c"] == 80
    assert status["settings"]["ratios"] == [39] * 8
    assert status == watchdog.read_status(paths)
    assert overclocked(hw)


def aborted(hw, system, paths, reason):
    status = watchdog.run(hw, system, 1, paths=paths)
    assert status["state"] == "aborted"
    assert reason in status["reason"]
    assert status["revert"] == "reverted to stock"
    assert hw.msr[0x1AD] == STOCK_RATIOS
    assert system.process is None or system.process.killed


@pytest.mark.parametrize("cpu_", [0, 11])
def test_hot_core_aborts(hw, system, paths, monkeypatch, cpu_):
    read = hw.read_msr

    def hot(c, reg):
        if reg == 0x19C and c == cpu_ and hw.loaded:
            return 9 << 16  # 89 - 9 = 80 C
        return read(c, reg)

    monkeypatch.setattr(hw, "read_msr", hot)
    aborted(hw, system, paths, "temperature reached 80 C")


def test_verify_failure_aborts(hw, system, paths):
    system.output = "stress-ng: fail:  [12] matrixprod: result mismatch\n"
    aborted(hw, system, paths, "result mismatch")


@pytest.mark.parametrize("code", [1, 2, -11])
def test_bad_exit_aborts(hw, system, paths, code):
    system.exit_code = code
    aborted(hw, system, paths, f"exit code {code}")


def test_early_exit_aborts(hw, system, paths):
    system.duration = 10
    aborted(hw, system, paths, "ended early")


def test_overrun_aborts(hw, system, paths):
    system.duration = 1000
    aborted(hw, system, paths, "did not stop on time")


def test_new_machine_check_aborts(hw, system, paths, monkeypatch):
    start = system.start_stress

    def start_then_fail(phase, seconds, log, cpus):
        system.kernel.append("mce: [Hardware Error]: Machine check events logged")
        return start(phase, seconds, log, cpus)

    monkeypatch.setattr(system, "start_stress", start_then_fail)
    aborted(hw, system, paths, "machine check")


def test_old_machine_checks_and_throttle_messages_are_ignored(hw, system, paths):
    system.kernel.append("mce: [Hardware Error]: from before the test")
    status = watchdog.run(hw, system, 1, paths=paths)
    assert status["state"] == "passed"


def test_unreadable_kernel_log_aborts_without_load(hw, system, paths, monkeypatch):
    def fail():
        raise OSError("no journal")

    monkeypatch.setattr(system, "kernel_mark", fail)
    aborted(hw, system, paths, "no journal")
    assert system.process is None


def test_stop_does_not_revert(hw, system, paths):
    status = watchdog.run(hw, system, 1, paths=paths, stop_requested=lambda: hw.clock > 10)
    assert status["state"] == "stopped"
    assert system.process.killed
    assert overclocked(hw)


def test_interrupted_watchdog_is_reverted_by_post(hw, system, paths):
    def die():
        if hw.clock > 10:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        watchdog.run(hw, system, 1, paths=paths, heartbeat=die)
    assert system.process.killed
    watchdog.post(hw, paths)
    assert watchdog.read_status(paths)["state"] == "aborted"
    assert hw.msr[0x1AD] == STOCK_RATIOS


@pytest.mark.parametrize("state", ["passed", "stopped", "aborted"])
def test_post_leaves_finished_tests_alone(hw, system, paths, state):
    watchdog.write_status(paths, {"state": state})
    watchdog.post(hw, paths)
    assert overclocked(hw)


@pytest.mark.parametrize("text", ["{", '{"state": "starting"}'])
def test_post_reverts_when_there_is_no_result(hw, system, paths, text):
    paths.state.mkdir(exist_ok=True)
    watchdog.status_file(paths).write_text(text)
    watchdog.post(hw, paths)
    assert hw.msr[0x1AD] == STOCK_RATIOS


def test_temperature_limit(hw):
    assert watchdog.temperature_limit(hw) == 80
    assert watchdog.temperature_limit(hw, 84) == 84
    with pytest.raises(ValidationError):
        watchdog.temperature_limit(hw, 85)
    hw.msr[0x1A2] = 100 << 16
    assert watchdog.temperature_limit(hw, 90) == 90
    with pytest.raises(ValidationError):
        watchdog.temperature_limit(hw, 91)


@pytest.mark.parametrize("inside", [True, False])
def test_kills_only_inside_the_unit(tmp_path, monkeypatch, inside):
    name = f"{watchdog.UNIT}.service" if inside else "session.scope"
    group = tmp_path / "system.slice" / name
    (group / ".control").mkdir(parents=True)
    (group / "cgroup.procs").write_text("111\n")
    (group / ".control" / "cgroup.procs").write_text(f"{os.getpid()}\n")
    membership = tmp_path / "membership"
    membership.write_text(f"0::/system.slice/{name}/.control\n")
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append(pid))
    watchdog.kill_unit_processes(membership, tmp_path)
    assert killed == ([111] if inside else [])


def test_both_phases_run_for_the_preset(hw, system, paths):
    status = watchdog.run(hw, system, 1, paths=paths, test="both")
    assert status["state"] == "passed"
    assert system.phases == ["cpu", "cache"]
    assert status["elapsed_s"] == 120


def test_a_cache_phase_failure_reverts(hw, system, paths, monkeypatch):
    start = system.start_stress

    def fail_in_cache(phase, seconds, log, cpus):
        if phase == "cache":
            system.output = "stress-ng: fail:  [9] stream: checksum failure\n"
        return start(phase, seconds, log, cpus)

    monkeypatch.setattr(system, "start_stress", fail_in_cache)
    status = watchdog.run(hw, system, 1, paths=paths, test="both")
    assert status["state"] == "aborted" and status["phase"] == "cache"
    assert "checksum failure" in status["reason"]
    assert hw.msr[0x1AD] == STOCK_RATIOS


def test_stop_in_the_first_phase_skips_the_second(hw, system, paths):
    status = watchdog.run(
        hw, system, 1, paths=paths, test="both", stop_requested=lambda: hw.clock > 10
    )
    assert status["state"] == "stopped"
    assert system.phases == ["cpu"]


@pytest.mark.parametrize("phase, verify", [("cpu", "--cpu"), ("cache", "--stream")])
def test_stress_ng_command(tmp_path, monkeypatch, phase, verify):
    seen = []
    monkeypatch.setattr(watchdog.subprocess, "Popen", lambda command, **_: seen.append(command))
    watchdog.LinuxSystem().start_stress(phase, 60, tmp_path / "log")
    assert verify in seen[0] and "--verify" in seen[0]


def test_a_crash_is_remembered_after_reboot(hw, system, paths):
    apply(hw, Request(ratios=[39], core=VoltageRequest(offset_mv=-20)), paths)

    def panic():
        if "cache" in system.phases:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        watchdog.run(hw, system, 1, paths=paths, heartbeat=panic, test="both")
    shutil.rmtree(paths.run)
    hw.reboot("boot-2")
    last = watchdog.read_status(paths, "boot-2")
    assert last["state"] == "crashed"
    assert last["phase"] == "cache"
    assert watchdog.describe_settings(last["settings"]) == "39x on all cores, core offset -20 mV"
    assert "last stress test: crashed: 39x on all cores" in report(hw, paths)


def test_a_pass_from_an_earlier_boot_does_not_count_as_tested(hw, system, paths):
    watchdog.run(hw, system, 1, paths=paths)
    assert service.current(hw, paths).tested_minutes == 1
    hw.boot_id = "boot-2"
    assert service.current(hw, paths).tested_minutes == 0
    assert watchdog.read_status(paths, "boot-2")["state"] == "passed"


def test_light_load_covers_every_core_at_each_higher_ratio():
    cpus = list(range(8))
    slots = watchdog.light_slots(cpus, [42, 42, 41, 40, 40, 40, 40, 40])
    assert {len(s) for s in slots} == {1, 2, 3}
    for n in (1, 2, 3):
        assert {c for s in slots if len(s) == n for c in s} == set(cpus)
    assert {len(s) for s in watchdog.light_slots(cpus, [40] * 8)} == {1, 2}


def test_physical_cpus_skips_the_second_thread(hw):
    assert watchdog.physical_cpus(hw) == list(range(8))


def test_light_phase_records_the_clock_per_active_cores(hw, paths):
    apply(hw, Request(ratios=[42, 41, 40, 40, 40, 40, 40, 40]), paths)
    system = FakeSystem(hw)
    status = watchdog.run(hw, system, 1, paths=paths, test="light")
    assert status["state"] == "passed"
    assert status["light_mhz"] == {"1": 4200, "2": 4100}
    assert [len(c) for c in system.loads] == [1] * 8 + [2] * 4


def test_a_light_load_failure_reverts_and_names_the_core(hw, system, paths, monkeypatch):
    start = system.start_stress

    def fail_on_core_3(phase, seconds, log, cpus):
        if cpus == [3]:
            system.output = "stress-ng: fail:  [9] matrixprod: result mismatch\n"
        return start(phase, seconds, log, cpus)

    monkeypatch.setattr(system, "start_stress", fail_on_core_3)
    status = watchdog.run(hw, system, 1, paths=paths, test="light")
    assert status["state"] == "aborted" and status["light_cpus"] == [3]
    assert hw.msr[0x1AD] == STOCK_RATIOS


def test_light_load_command_is_pinned(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(watchdog.subprocess, "Popen", lambda command, **_: seen.append(command))
    watchdog.LinuxSystem().start_stress("light", 5, tmp_path / "log", [2, 3])
    assert seen[0][seen[0].index("--taskset") + 1] == "2,3"
    assert seen[0][seen[0].index("--cpu") + 1] == "2"


def test_per_core_ratios_count_as_tested_only_with_the_light_load(hw, paths):
    apply(hw, Request(ratios=[41, 40, 40, 40, 40, 40, 40, 40]), paths)
    watchdog.run(hw, FakeSystem(hw), 1, paths=paths, test="both")
    assert service.current(hw, paths).tested_minutes == 0
    watchdog.run(hw, FakeSystem(hw), 1, paths=paths, test="all")
    assert service.current(hw, paths).tested_minutes == 1


def test_a_ratio_the_clock_never_reached_is_not_tested(hw, paths):
    apply(hw, Request(ratios=[41, 41, 40, 40, 40, 40, 40, 40]), paths)
    status = watchdog.run(hw, FakeSystem(hw), 1, paths=paths, test="all")
    assert watchdog.describe_unreached(status) is None
    status["light_mhz"] = {"1": 3977, "2": 3947}  # as measured on the X99
    watchdog.write_status(paths, status)
    assert service.current(hw, paths).tested_minutes == 0
    assert watchdog.describe_unreached(status).endswith("41x with 1 active, 41x with 2 active")
