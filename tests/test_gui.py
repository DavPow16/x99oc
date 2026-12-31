import os
import sys
import time

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication, QFormLayout  # noqa: E402

from x99oc import tuner  # noqa: E402
from x99oc.fake import STOCK_RATIOS  # noqa: E402
from x99oc.gui.__main__ import fake_client, main  # noqa: E402
from x99oc.gui.client import HelperClient  # noqa: E402
from x99oc.gui.window import MainWindow  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def wait(app, condition):
    end = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < end, "timed out"
        app.processEvents()
        time.sleep(0.005)


@pytest.fixture
def window(app, tmp_path):
    settings = QSettings(str(tmp_path / "gui.ini"), QSettings.Format.IniFormat)
    window = MainWindow(fake_client(tmp_path), settings, poll_ms=60_000)
    wait(app, lambda: window.system and window.client.idle)
    yield window
    window.close()


def test_apply_and_revert(app, window):
    hw = window.client.helper.hw
    asked = []
    window.ask = lambda title, text: asked.append(text) or True
    window.set_ratios.setChecked(True)
    window.ratio_spins[0][1].setValue(39)
    window.apply_button.click()
    wait(app, lambda: window.client.idle and not window.changing)
    assert "Above the stock maximum" in asked[0]
    assert "Measured 3900 MHz" in window.message.text()
    assert "1C: 39x" in window.info["Turbo ratios"].text()
    window.revert_button.click()
    wait(app, lambda: window.client.idle and not window.changing)
    assert hw.msr[0x1AD] == STOCK_RATIOS


def test_declined_confirmation_sends_nothing(app, window):
    window.ask = lambda *_: False
    window.set_ratios.setChecked(True)
    window.ratio_spins[0][1].setValue(39)
    window.apply_button.click()
    assert window.client.idle
    assert window.client.helper.hw.msr[0x1AD] == STOCK_RATIOS


def test_untouched_controls_request_nothing(window):
    assert window.apply_args() == {}
    assert window.power_args() == {}


def test_stress_buttons(app, window):
    window.start_button.click()
    wait(app, lambda: window.client.idle and window.stress_active)
    assert not window.apply_button.isEnabled()
    window.stop_button.click()
    wait(app, lambda: window.client.idle)
    window.poll()
    wait(app, lambda: window.client.idle and not window.stress_active)
    assert "stopped" in window.stress_text.text()


SERVE = """
import sys
from pathlib import Path
from x99oc.config import Config
from x99oc.fake import FakeHardware, FakeStress, fake_service
from x99oc.helper import Helper, serve
from x99oc.state import Paths
d = Path(sys.argv[1])
hw, paths = FakeHardware(), Paths(d, d)
helper = Helper(hw, paths, FakeStress(), lambda: [], Config, fake_service(hw, paths))
serve(helper, sys.stdin, sys.stdout)
"""


def test_pipe_to_a_helper_process(app, tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(sys.path))
    client = HelperClient([sys.executable, "-c", SERVE, str(tmp_path)])
    replies = []
    client.request("status", {"full": True}, lambda result, error: replies.append((result, error)))
    client.request("nope", {}, lambda result, error: replies.append((result, error)))
    wait(app, lambda: len(replies) == 2)
    assert replies[0][0]["system"]["cpu"]["cores"] == 8
    assert "unknown operation" in replies[1][1]
    client.close()


def test_a_dead_helper_is_reported_once(app):
    client = HelperClient(["/usr/bin/false"])
    lost, replies = [], []
    client.lost.connect(lost.append)
    client.request("status", {}, lambda result, error: replies.append(error))
    wait(app, lambda: lost)
    client.request("status", {}, lambda result, error: replies.append(error))
    assert len(lost) == 1
    assert "exited with code 1" in replies[0]
    assert replies[1] == "the helper is not running"


@pytest.mark.parametrize("policy", ["AllNonFixedFieldsGrow", "FieldsStayAtSizeHint"])
def test_overview_text_is_not_clipped(app, window, policy):
    for form in window.findChildren(QFormLayout):  # the second policy is what KDE uses
        form.setFieldGrowthPolicy(getattr(QFormLayout.FieldGrowthPolicy, policy))
    window.resize(760, 640)
    window.show()
    window.poll()
    wait(app, lambda: window.client.idle)
    app.processEvents()
    for name, widget in window.info.items():
        assert widget.height() >= widget.sizeHint().height(), name
        assert widget.width() >= widget.sizeHint().width(), name


def test_install_and_remove_at_boot(app, window):
    asked = []
    window.ask = lambda title, text: asked.append(text) or True
    window.install_button.click()
    wait(app, lambda: window.client.idle and not window.changing)
    wait(app, lambda: window.client.idle)
    assert "NOT passed a stress test" in asked[0]
    assert window.boot_state.text().startswith("Installed. Saved: stock ratios")
    window.remove_button.click()
    wait(app, lambda: window.client.idle and not window.changing)
    wait(app, lambda: window.client.idle)
    assert window.boot_state.text() == "Not installed."


def test_applied_offset_stays_visible(app, window):
    window.ask = lambda *_: True
    window.core_voltage.setChecked(True)
    window.core_voltage.offset.setValue(-20)
    window.apply_button.click()
    wait(app, lambda: window.client.idle and not window.changing)
    wait(app, lambda: window.client.idle)
    assert "Core voltage: offset -20 mV" in window.now_set.text()
    assert window.now_set.isEnabled()
    assert window.core_voltage.offset.value() == -20


def test_auto_tune_start_and_stop(app, window):
    asked = []
    window.ask = lambda title, text: asked.append(text) or True
    assert window.tune_ratio.value() == window.system["ratios"][-1]
    window.tune_button.click()
    wait(app, lambda: window.client.idle and not window.changing)
    wait(app, lambda: window.tune_active)
    assert "crash" in asked[0]
    assert not window.apply_button.isEnabled() and not window.start_button.isEnabled()
    assert window.tune_stop_button.isEnabled()
    window.tune_stop_button.click()

    def stopped():
        if not window.tune_active and window.client.idle and not window.changing:
            return True
        window.poll()
        return False

    wait(app, stopped)
    assert "stopped by the user" in window.tune_text.text()
    assert window.apply_button.isEnabled()


def test_auto_tune_starts_at_the_chosen_offset(app, window):
    window.ask = lambda *_: True
    window.tune_ratio.setValue(41)
    window.tune_max_ratio.setValue(41)
    window.tune_start_offset.setValue(10)
    window.tune_button.click()
    wait(app, lambda: window.tune_active and window.client.idle)
    plan = tuner.load(window.client.helper.paths)["plan"]
    assert (plan["ratio"], plan["start_offset_mv"]) == (41, 10)


def test_auto_tune_offers_the_ratios_for_fewer_cores(app, window):
    asked = []
    window.ask = lambda title, text: asked.append(text) or True
    window.goal.setCurrentIndex(window.goal.findData("cores"))
    assert window.ratio_label.text() == "All-core ratio"
    window.tune_button.click()
    wait(app, lambda: window.tune_active and window.client.idle)
    assert "reached" in asked[0]
    assert tuner.load(window.client.helper.paths)["plan"]["goal"] == "cores"
    helper = window.client.helper
    helper.tuning.STEP_S = 0
    for _ in range(3):
        helper.tuning.advance()
    window.poll()
    wait(app, lambda: "for 6 cores" in window.tune_text.text())


def test_the_stress_tab_says_how_long_the_clock_was_low(app, window):
    wait(app, lambda: window.system)
    last = {"state": "passed", "minutes": 1, "elapsed_s": 60, "test": "cpu", "phase": "cpu"}
    last |= {"low": "below 4100 MHz for 30 of 55 s: 41x was NOT held"}
    window._show_stress({"active": False, "last": last})
    assert "Clock below 4100 MHz for 30 of 55 s" in window.stress_text.text()


def test_raising_the_current_limit(app, window):
    asked = []
    window.ask = lambda title, text: asked.append(text) or True
    wait(app, lambda: window.system)
    assert window.limit_spins.spins["current_a"].value() == 175
    window.limit_box.setChecked(True)
    window.limit_spins.spins["current_a"].setValue(190)
    window.apply_button.click()
    wait(app, lambda: window.client.idle and not window.changing)
    wait(app, lambda: "current 190 A" in window.now_set.text())
    assert "regulators" in asked[-1]


def test_auto_tune_passes_only_the_chosen_limits(app, window):
    window.ask = lambda *_: True
    wait(app, lambda: window.system)
    assert window.tune_limits.values() == {}
    window.tune_limits.spins["current_a"].setValue(200)
    window.tune_button.click()
    wait(app, lambda: window.tune_active and window.client.idle)
    plan = tuner.load(window.client.helper.paths)["plan"]
    assert (plan["current_a"], plan["long_w"]) == (200, 0)


def test_opens_on_the_tune_tab_during_a_run(app, window, tmp_path):
    window.ask = lambda *_: True
    window.tune_button.click()
    wait(app, lambda: window.tune_active and window.client.idle)
    settings = QSettings(str(tmp_path / "again.ini"), QSettings.Format.IniFormat)
    again = MainWindow(window.client, settings, poll_ms=60_000)
    wait(app, lambda: again.system and again.client.idle)
    assert again.tabs.currentWidget() is again.tune_page
    again.timer.stop()


def test_login_start_does_nothing_without_a_run(monkeypatch):
    monkeypatch.setattr("x99oc.tuner.active", lambda paths: False)
    monkeypatch.setattr(sys, "argv", ["x99oc", "--if-tuning"])
    assert main() == 0
