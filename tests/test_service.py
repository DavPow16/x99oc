import shutil
from pathlib import Path

import pytest

from x99oc import guard, service, watchdog
from x99oc.apply import Request, apply, revert, set_power
from x99oc.errors import UnsupportedError, X99Error
from x99oc.fake import STOCK_RATIOS, FakeSystem, fake_service
from x99oc.limits import VoltageRequest
from x99oc.power import PowerRequest, cpufreq

GOV = cpufreq(0, "scaling_governor")
MAX = cpufreq(0, "scaling_max_freq")


@pytest.fixture
def boot_service(hw, paths):
    paths.state.mkdir()
    return fake_service(hw, paths)


def reboot(hw, paths, boot_id):
    hw.reboot(boot_id)
    shutil.rmtree(paths.run, ignore_errors=True)


def boot(hw, paths, svc):
    return service.boot(hw, paths, svc.path, require_root_owned=False)


def test_settings_come_back_after_reboot(hw, paths, boot_service):
    apply(hw, Request([39], core=VoltageRequest(offset_mv=-50)), paths)
    set_power(hw, PowerRequest(governor="performance", epb=0), paths)
    saved_domain = hw.domains[0] >> 8
    boot_service.install()
    assert boot_service.units.enabled()
    guard.confirm(hw, paths)
    reboot(hw, paths, "boot-2")
    assert boot(hw, paths, boot_service) == "applied"
    assert hw.active_ratios == [39] * 8
    assert hw.domains[0] >> 8 == saved_domain
    assert hw.sys[GOV] == "performance"
    assert hw.sys[MAX] == "3900000"
    assert revert(hw, paths)
    assert hw.msr[0x1AD] == STOCK_RATIOS


def test_only_changes_are_saved(hw, paths, boot_service):
    boot_service.install()
    saved = service.read(boot_service.path, False)
    assert saved.ratios is None and saved.core_offset_mv is None and saved.max_khz is None
    assert saved.governor == "schedutil"


def test_crashed_boot_is_skipped_until_reinstalled(hw, paths, boot_service):
    apply(hw, Request([39]), paths)
    boot_service.install()
    reboot(hw, paths, "boot-2")
    assert boot(hw, paths, boot_service).startswith("NOT applied")
    assert hw.writes == []
    assert boot_service.describe()["skipped"]
    apply(hw, Request([39]), paths)
    boot_service.install()
    assert not boot_service.describe()["skipped"]


def test_a_failed_boot_apply_reverts(hw, paths, boot_service):
    apply(hw, Request([39]), paths)
    boot_service.install()
    guard.confirm(hw, paths)
    reboot(hw, paths, "boot-2")
    hw.fail_writes.add(cpufreq(0, "scaling_governor").replace("cpu0", "cpu3"))
    with pytest.raises(Exception):  # noqa: B017
        boot(hw, paths, boot_service)
    assert hw.msr[0x1AD] == STOCK_RATIOS
    assert paths.pending.exists()


def test_a_failed_apply_is_tried_again_next_boot(hw, paths, boot_service):
    apply(hw, Request([39]), paths)
    boot_service.install()
    guard.confirm(hw, paths)
    reboot(hw, paths, "boot-2")
    hw.ignore_new_ratios = True
    hw.active_ratios = [35] * 8
    with pytest.raises(X99Error):
        boot(hw, paths, boot_service)
    assert not paths.pending.exists()

    reboot(hw, paths, "boot-3")
    hw.ignore_new_ratios = False
    assert boot(hw, paths, boot_service) == "applied"


def test_boot_retries_a_clock_that_does_not_take_at_first(hw, paths, boot_service):
    apply(hw, Request([39]), paths)
    boot_service.install()
    guard.confirm(hw, paths)
    reboot(hw, paths, "boot-2")
    hw.ignore_new_ratios = True
    sleep, waits = hw.sleep, []

    def recover_while_waiting(seconds):
        if seconds == service.RETRY_SECONDS:
            waits.append(paths.pending.exists())
            hw.ignore_new_ratios = False
        sleep(seconds)

    hw.sleep = recover_while_waiting
    assert boot(hw, paths, boot_service) == "applied"
    assert waits == [False]  # a shutdown while waiting must not count as a crash
    assert hw.active_ratios == [39] * 8
    assert paths.pending.exists()


def test_boot_stops_retrying(hw, paths, boot_service, capsys):
    apply(hw, Request([39]), paths)
    boot_service.install()
    guard.confirm(hw, paths)
    reboot(hw, paths, "boot-2")
    hw.ignore_new_ratios = True
    with pytest.raises(X99Error, match="verify"):
        boot(hw, paths, boot_service)
    assert capsys.readouterr().out.count("trying again") == service.ATTEMPTS - 1
    assert hw.msr[0x1AD] == STOCK_RATIOS
    assert not paths.pending.exists()


def test_install_that_does_not_apply_is_undone(hw, paths, boot_service):
    apply(hw, Request([39]), paths)
    hw.ignore_new_ratios = True
    hw.active_ratios = [35] * 8
    with pytest.raises(X99Error, match="not installed"):
        boot_service.install()
    assert not boot_service.units.enabled()
    assert service.read(boot_service.path, False) is None


def test_other_cpu_is_refused(hw, paths, boot_service):
    boot_service.install()
    hw.cores = 6
    with pytest.raises(UnsupportedError, match="another CPU"):
        boot(hw, paths, boot_service)


def test_tested_only_after_a_pass_of_the_same_values(hw, paths):
    apply(hw, Request([39]), paths)
    assert service.current(hw, paths).tested_minutes == 0
    watchdog.run(hw, FakeSystem(hw), 1, paths=paths)
    assert service.current(hw, paths).tested_minutes == 1
    apply(hw, Request([40]), paths)
    assert service.current(hw, paths).tested_minutes == 0


def test_the_rest_of_the_config_file_is_kept(hw, paths, boot_service):
    boot_service.path.write_text("# mine\n[limits]\noffset_max_mv = 100\n")
    boot_service.install()
    boot_service.install()
    text = boot_service.path.read_text()
    assert text.count("[service]") == 1 and "# mine" in text
    boot_service.remove()
    assert boot_service.path.read_text() == "# mine\n[limits]\noffset_max_mv = 100\n"


@pytest.mark.parametrize(
    "request_",
    [
        VoltageRequest(offset_mv=-150),
        VoltageRequest(offset_mv=150),
        VoltageRequest(volts=0.80),
        VoltageRequest(True, 1.35, 0),
    ],
)
def test_values_at_the_limits_apply_at_boot(hw, paths, boot_service, request_):
    boot_service.path.write_text("[voltage]\nallow_unverified_target = yes\n")
    apply(hw, Request(core=request_), paths)
    before = hw.domains[0] >> 8
    boot_service.install()
    guard.confirm(hw, paths)
    reboot(hw, paths, "boot-2")
    assert boot(hw, paths, boot_service) == "applied"
    assert hw.domains[0] >> 8 == before


def test_boot_unit_cannot_form_an_ordering_cycle():
    """power-profiles-daemon is After=multi-user.target, which also wants this unit."""
    unit = (Path(__file__).parent.parent / "packaging" / "x99oc.service").read_text()
    for line in ("DefaultDependencies=no", "Conflicts=shutdown.target", "Before=shutdown.target"):
        assert line in unit.splitlines()
