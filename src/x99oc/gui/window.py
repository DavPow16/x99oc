"""The main window."""

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..watchdog import (
    DEFAULT_LIMIT_C,
    HIGHEST_LIMIT_C,
    PRESETS_MIN,
    TESTS,
    describe_light,
)
from . import confirm
from .client import Client
from .graph import Graph

UNCHANGED = "unchanged"
LIMIT_WARNING = (
    "Raised power or current limits let the board's voltage regulators supply more than "
    "stock. The app cannot measure their temperature, so make sure they have airflow."
)


def label(text: str = "") -> QLabel:
    widget = QLabel(text)
    widget.setWordWrap(True)
    return widget


def _ratios(value: int | list[int]) -> str:
    """One ratio, or one per active-core count starting at one core."""
    if isinstance(value, int):
        return f"{value}x"
    return " ".join(f"{r}x" for r in value)


def summary(saved: dict) -> str:
    """Saved or current boot settings in words."""
    ratios = saved["ratios"]
    parts = ["ratios " + " ".join(f"{r}x" for r in ratios) if ratios else "stock ratios"]
    for domain in ("core", "cache"):
        if saved[f"{domain}_volts"]:
            mode = "override" if saved[f"{domain}_override"] else "adaptive"
            parts.append(f"{domain} {mode} {saved[f'{domain}_volts']:.3f} V")
        if saved[f"{domain}_offset_mv"] is not None:
            parts.append(f"{domain} offset {saved[f'{domain}_offset_mv']:.0f} mV")
    for name, title, unit, *_ in LIMIT_FIELDS:
        if saved[name]:
            parts.append(f"{title.lower()} limit {saved[name]}{unit}")
    if saved["governor"]:
        parts.append(f"governor {saved['governor']}")
    if saved["mode"]:
        parts.append(f"{saved['mode']} mode")
    if saved["turbo"] is not None:
        parts.append(f"turbo {'on' if saved['turbo'] else 'off'}")
    for key, name in (("min_khz", "minimum"), ("max_khz", "maximum")):
        if saved[key]:
            parts.append(f"{name} {saved[key] // 1000} MHz")
    if saved["epb"] is not None:
        parts.append(f"bias {saved['epb']}")
    minutes = saved["tested_minutes"]
    parts.append(f"passed a {minutes} min stress test" if minutes else "not stress tested")
    return ", ".join(parts) + "."


class VoltageBox(QGroupBox):
    """Nothing is sent unless the box is ticked."""

    def __init__(self, title: str):
        super().__init__(title)
        self.setCheckable(True)
        self.setChecked(False)
        form = QFormLayout(self)
        self.mode = QComboBox()
        self.mode.addItems(["adaptive", "override"])
        self.volts = QDoubleSpinBox(decimals=3, singleStep=0.005, suffix=" V")
        self.volts.setSpecialValueText("CPU default")
        self.offset = QDoubleSpinBox(decimals=0, singleStep=5, suffix=" mV")
        form.addRow("Mode", self.mode)
        form.addRow("Voltage", self.volts)
        form.addRow("Offset", self.offset)

    def load(self, data: dict | None, limits: dict, target_allowed: bool) -> None:
        self.setEnabled(data is not None)
        self.offset.setRange(limits["offset_min_mv"], limits["offset_max_mv"])
        self.volts.setRange(0, limits["volts_max"])
        self.mode.setEnabled(target_allowed)
        self.volts.setEnabled(target_allowed)
        self.target_allowed = target_allowed
        if data and not self.isChecked():
            self.mode.setCurrentText("override" if data["override"] else "adaptive")
            self.volts.setValue(data["volts"])
            self.offset.setValue(data["offset_mv"])

    def request(self) -> dict | None:
        if not (self.isEnabled() and self.isChecked()):
            return None
        wanted: dict = {"offset_mv": self.offset.value()}
        if self.target_allowed:
            wanted |= {
                "override": self.mode.currentText() == "override",
                "volts": self.volts.value(),
            }
        return wanted


LIMIT_FIELDS = (
    ("long_w", "Long-term power", " W", "power", "w"),
    ("short_w", "Short-term power", " W", "power", "w"),
    ("current_a", "Current", " A", "current", "a"),
)


class LimitSpins:
    """One spin box per power or current limit."""

    def __init__(self):
        self.spins = {
            name: QSpinBox(singleStep=5, suffix=unit) for name, _, unit, *_ in LIMIT_FIELDS
        }

    def add_to(self, form: QFormLayout) -> None:
        for name, title, *_ in LIMIT_FIELDS:
            form.addRow(title, self.spins[name])

    def set_range(self, limits: dict, unchanged: bool = False) -> None:
        """With `unchanged`, one step below the range stands for leaving stock."""
        for name, _, _, kind, unit in LIMIT_FIELDS:
            low, high = limits[f"{kind}_min_{unit}"], limits[f"{kind}_max_{unit}"]
            spin = self.spins[name]
            spin.setRange(low - 5 if unchanged else low, high)
            if unchanged:
                spin.setSpecialValueText(UNCHANGED)
                spin.setValue(low - 5)

    def values(self) -> dict:
        return {
            name: spin.value()
            for name, spin in self.spins.items()
            if not (spin.specialValueText() and spin.value() == spin.minimum())
        }


class MainWindow(QMainWindow):
    def __init__(self, client: Client, settings: QSettings | None = None, poll_ms: int = 1000):
        super().__init__()
        self.client = client
        self.settings = settings or QSettings("x99oc", "x99oc")
        self.system: dict | None = None
        self.polling = False
        self.changing = False
        self.stress_active = False
        self.tune_active = False
        self.last_test: dict | None = None
        self.setWindowTitle("x99oc")

        root = QWidget()
        layout = QVBoxLayout(root)
        self.banner = label()
        self.banner.setStyleSheet("color: #d97706; font-weight: bold")
        self.banner.hide()
        layout.addWidget(self.banner)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._overview_tab(), "Overview")
        self.tabs.addTab(self._overclock_tab(), "Overclock")
        self.tabs.addTab(self._governor_tab(), "Governor")
        self.tabs.addTab(self._stress_tab(), "Stress test")
        self.tune_page = self._tune_tab()
        self.tabs.addTab(self.tune_page, "Auto tune")
        self.tabs.addTab(self._boot_tab(), "At boot")
        layout.addWidget(self.tabs)
        bottom = QHBoxLayout()
        self.message = label("Connecting to the helper...")
        self.reconnect = QPushButton("Reconnect")
        self.reconnect.hide()
        self.reconnect.clicked.connect(self._reconnect)
        self.revert_button = QPushButton("Revert to stock")
        self.revert_button.clicked.connect(lambda: self._change("revert", {}, "Reverted to stock."))
        bottom.addWidget(self.message, 1)
        bottom.addWidget(self.reconnect)
        bottom.addWidget(self.revert_button)
        layout.addLayout(bottom)
        self.setCentralWidget(root)
        self.resize(760, 640)

        client.lost.connect(self._lost)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(poll_ms)
        self._enable()
        self.refresh()

    # Layout

    def _overview_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.info = {}
        for name in ("CPU", "Overclocking", "Driver", "Turbo ratios", "Mailbox max ratio",
                     "Temperature", "Core voltage", "Limit reasons",
                     "Core clocks"):  # fmt: skip
            self.info[name] = QLabel("-")  # no word wrap: KDE clips it
            form.addRow(name, self.info[name])
        layout.addLayout(form)
        self.graph = Graph()
        layout.addWidget(self.graph, 1)
        return page

    def _overclock_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        # Outside the boxes below, which grey out everything in them when unticked.
        self.now_set = QLabel("-")
        layout.addWidget(self.now_set)
        ratios = QGroupBox("Turbo ratio (x100 MHz)")
        grid = QGridLayout(ratios)
        self.set_ratios = QCheckBox("Change ratios")
        self.all_cores = QCheckBox("Same ratio on all cores")
        self.all_cores.setChecked(True)
        self.all_cores.toggled.connect(self._ratio_rows)
        grid.addWidget(self.set_ratios, 0, 0, 1, 2)
        grid.addWidget(self.all_cores, 0, 2, 1, 4)
        self.ratio_grid = grid
        self.ratio_spins: list[tuple[QLabel, QSpinBox]] = []
        layout.addWidget(ratios)
        row = QHBoxLayout()
        self.core_voltage = VoltageBox("Change core voltage")
        self.cache_voltage = VoltageBox("Change cache voltage")
        row.addWidget(self.core_voltage)
        row.addWidget(self.cache_voltage)
        layout.addLayout(row)
        self.voltage_note = label()
        layout.addWidget(self.voltage_note)
        self.limit_box = QGroupBox("Change power and current limits")
        self.limit_box.setCheckable(True)
        self.limit_box.setChecked(False)
        self.limit_spins = LimitSpins()
        self.limit_spins.add_to(QFormLayout(self.limit_box))
        layout.addWidget(self.limit_box)
        self.apply_button = QPushButton("Apply")
        self.apply_button.clicked.connect(self._apply)
        layout.addWidget(self.apply_button)
        layout.addStretch()
        return page

    def _governor_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.services_note = label()
        self.defer = QCheckBox("Leave these settings to that service")
        self.defer.toggled.connect(self._enable)
        layout.addWidget(self.services_note)
        layout.addWidget(self.defer)
        form = QFormLayout()
        self.governor = QComboBox()
        self.mode = QComboBox()
        self.mode.addItems([UNCHANGED, "active", "passive"])
        self.turbo = QComboBox()
        self.turbo.addItems([UNCHANGED, "on", "off"])
        self.min_mhz = QSpinBox(singleStep=100, suffix=" MHz")
        self.max_mhz = QSpinBox(singleStep=100, suffix=" MHz")
        self.epb = QSpinBox(minimum=-1, maximum=15)
        self.epb.setValue(-1)
        for spin in (self.min_mhz, self.max_mhz, self.epb):
            spin.setSpecialValueText(UNCHANGED)
        form.addRow("Governor", self.governor)
        form.addRow("intel_pstate mode", self.mode)
        form.addRow("Turbo", self.turbo)
        form.addRow("Minimum frequency", self.min_mhz)
        form.addRow("Maximum frequency", self.max_mhz)
        form.addRow("Energy/performance bias (0 = performance)", self.epb)
        layout.addLayout(form)
        self.power_button = QPushButton("Apply to all CPUs")
        self.power_button.clicked.connect(self._set_power)
        layout.addWidget(self.power_button)
        layout.addStretch()
        return page

    def _stress_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        form = QFormLayout()
        self.duration = QComboBox()
        for minutes in PRESETS_MIN:
            self.duration.addItem(f"{minutes} min", minutes)
        self.test = QComboBox()
        for text, value in (
            ("Everything: CPU, cache, then light load", "all"),
            ("CPU, then cache and memory", "both"),
            ("CPU only", "cpu"),
            ("Cache and memory only", "cache"),
            ("Light load only (few cores at a time)", "light"),
        ):
            self.test.addItem(text, value)
        self.max_temp = QSpinBox(minimum=30, maximum=HIGHEST_LIMIT_C, suffix=" °C")
        self.max_temp.setValue(DEFAULT_LIMIT_C)
        form.addRow("Test", self.test)
        form.addRow("Duration of each phase", self.duration)
        form.addRow("Abort and revert at", self.max_temp)
        layout.addLayout(form)
        row = QHBoxLayout()
        self.start_button = QPushButton("Start")
        self.start_button.clicked.connect(self._start_stress)
        self.stop_button = QPushButton("Stop")
        self.stop_button.clicked.connect(self._stop_stress)
        row.addWidget(self.start_button)
        row.addWidget(self.stop_button)
        layout.addLayout(row)
        self.stress_text = label("No test recorded.")
        layout.addWidget(self.stress_text)
        layout.addWidget(label("A pass does not guarantee stability. The test keeps running "
                               "if this window is closed."))  # fmt: skip
        layout.addStretch()
        return page

    def _tune_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        form = QFormLayout()
        self.goal = QComboBox()
        self.goal.addItem("Highest all-core ratio", "ratio")
        self.goal.addItem("Lowest core voltage at one ratio", "undervolt")
        self.goal.addItem("Highest ratios for 6, 4 and 2 active cores", "cores")
        self.tune_ratio = QSpinBox(suffix="x")
        self.tune_max_ratio = QSpinBox(suffix="x")
        self.tune_offset = QSpinBox(singleStep=10, suffix=" mV")
        self.tune_start_offset = QSpinBox(singleStep=10, suffix=" mV")
        self.tune_temp = QSpinBox(minimum=30, maximum=HIGHEST_LIMIT_C, suffix=" °C")
        self.tune_temp.setValue(DEFAULT_LIMIT_C)
        self.tune_hours = QSpinBox(minimum=1, maximum=72, suffix=" h")
        self.tune_hours.setValue(24)
        self.tune_crashes = QSpinBox(minimum=1, maximum=20)
        self.tune_crashes.setValue(20)
        self.tune_save = QCheckBox("Apply the result at every boot")
        self.ratio_label, self.offset_label = QLabel(), QLabel()
        form.addRow("Goal", self.goal)
        form.addRow(self.ratio_label, self.tune_ratio)
        form.addRow("Highest ratio to try", self.tune_max_ratio)
        form.addRow("Starting voltage offset", self.tune_start_offset)
        form.addRow(self.offset_label, self.tune_offset)
        form.addRow("Abort and revert at", self.tune_temp)
        self.tune_limits = LimitSpins()
        self.tune_limits.add_to(form)
        form.addRow("Time limit", self.tune_hours)
        form.addRow("Crash limit", self.tune_crashes)
        form.addRow("", self.tune_save)
        layout.addLayout(form)
        self.goal.currentIndexChanged.connect(self._goal_changed)
        row = QHBoxLayout()
        self.tune_button = QPushButton("Start")
        self.tune_button.clicked.connect(self._start_tune)
        self.tune_stop_button = QPushButton("Stop")
        self.tune_stop_button.clicked.connect(self._stop_tune)
        row.addWidget(self.tune_button)
        row.addWidget(self.tune_stop_button)
        layout.addLayout(row)
        self.tune_text = label("No tuning run recorded.")
        self.tune_text.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.tune_text)
        layout.addWidget(scroll, 1)
        self._goal_changed()
        return page

    def _goal_changed(self) -> None:
        goal = self.goal.currentData()
        ratio = goal != "undervolt"  # both others raise ratios
        names = {"ratio": "Ratio to start from", "undervolt": "Ratio", "cores": "All-core ratio"}
        self.ratio_label.setText(names[goal])
        self.offset_label.setText("Highest voltage offset" if ratio else "Lowest voltage offset")
        self.tune_max_ratio.setEnabled(ratio)
        limits = self.system["limits"] if self.system else {}
        if ratio:
            self.tune_offset.setRange(0, int(limits.get("offset_max_mv", 150)))
            self.tune_offset.setValue(30)
        else:
            self.tune_offset.setRange(int(limits.get("offset_min_mv", -150)), -10)
            self.tune_offset.setValue(-100)
        # Between the highest offset and none, or between none and the lowest.
        low, high = self.tune_offset.minimum(), self.tune_offset.maximum()
        self.tune_start_offset.setRange(0 if ratio else low, high if ratio else 0)
        self.tune_start_offset.setValue(0)

    def _boot_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.boot_state = label()
        self.boot_current = label()
        layout.addWidget(self.boot_state)
        layout.addWidget(self.boot_current)
        row = QHBoxLayout()
        self.install_button = QPushButton("Apply current settings at every boot")
        self.install_button.clicked.connect(self._install)
        self.remove_button = QPushButton("Remove")
        self.remove_button.clicked.connect(
            lambda: self._change(
                "remove-service", {}, "Removed. Settings in effect now stay until reboot."
            )
        )
        row.addWidget(self.install_button)
        row.addWidget(self.remove_button)
        layout.addLayout(row)
        layout.addWidget(label("To skip the settings once, add x99oc.off to the kernel command "
                               "line. If a boot with them hangs or crashes, the next boot "
                               "skips them."))  # fmt: skip
        layout.addStretch()
        return page

    # Reading

    def refresh(self) -> None:
        """Everything, including what only changes on request."""
        self.client.request("status", {"full": True}, self._status)

    def poll(self) -> None:
        if not self.polling and self.client.alive and self.client.idle:
            self.polling = True
            self.client.request("status", {}, self._status)

    def _status(self, result, error) -> None:
        self.polling = False
        if error:
            self.message.setText(error)
            return
        self.last_test = result["stress"]["last"]
        first = self.system is None and "system" in result
        if "system" in result:
            self.system = result["system"]
            self._show_system(first)
        self._show_telemetry(result["telemetry"])
        self._show_stress(result["stress"])
        self._show_tune(result["tune"])
        if first and self.tune_active:
            self.tabs.setCurrentWidget(self.tune_page)

    def _show_telemetry(self, data: dict) -> None:
        clocks = data["busy_mhz"]
        cells = [f"{i}: {mhz}" for i, mhz in enumerate(clocks)]
        rows = ["    ".join(cells[i : i + 8]) for i in range(0, len(cells), 8)]
        self.info["Core clocks"].setText("\n".join(rows) + "  MHz")
        temperature = data["temperature_c"]
        self.info["Temperature"].setText("-" if temperature is None else f"{temperature} °C")
        volts = data["core_volts"]
        self.info["Core voltage"].setText("-" if volts is None else f"{volts:.3f} V")
        reasons = data["limit_reasons"]
        self.info["Limit reasons"].setText(f"{reasons} (raw MSR 0x690)" if reasons else "-")
        self.graph.add(max(clocks, default=0), temperature)

    def _show_system(self, first: bool) -> None:
        s = self.system
        info = s["cpu"]
        self.info["CPU"].setText(f"{info['name']} ({info['cores']} cores)")
        self.info["Overclocking"].setText(info["lock_reason"] or "unlocked")
        mode = s["power"]["mode"]
        self.info["Driver"].setText(f"{s['driver']} ({mode or 'no intel_pstate'})")
        self.info["Turbo ratios"].setText(
            "   ".join(f"{n}C: {r}x" for n, r in enumerate(s["ratios"], 1))
        )
        self.info["Mailbox max ratio"].setText(
            "   ".join(
                f"{name}: {data['max_ratio'] if data else 'no answer'}"
                for name, data in s["mailbox"].items()
            )
        )
        if first:
            self.message.setText("Ready.")
            if s["power_limits"]:
                self.limit_spins.set_range(s["limits"])
            self._build_ratios()
            self._build_tune()
        self._show_overclock(info)
        self._show_power(s["power"])
        self._show_boot(s["service"])
        services = s["conflicting_services"]
        self.services_note.setText(
            f"{', '.join(services)} is running and can override these settings." if services else ""
        )
        self.services_note.setVisible(bool(services))
        self.defer.setVisible(bool(services))
        notes = [s["config_error"]] if s["config_error"] else []
        if info["lock_reason"]:
            notes.append(f"Overclocking is disabled: {info['lock_reason']}.")
        last = self.last_test
        if last and last["state"] == "crashed":
            tested = last.get("tested", "unknown settings")
            notes.append(
                f"The computer went down during a stress test of {tested} "
                f"({last.get('phase', '?')} phase, after {last.get('elapsed_s', 0)} s)."
            )
        if s["service"]["installed"] and s["service"]["skipped"]:
            notes.append(
                "The saved settings were NOT applied: an earlier boot with them did not stay up. "
                "Install them again, or remove them, on the At boot tab."
            )
        if s["lockdown"] and "[none]" not in s["lockdown"]:
            notes.append("Secure Boot kernel lockdown is active and blocks MSR writes.")
        self.banner.setText("\n".join(notes))
        self.banner.setVisible(bool(notes))
        self._enable()

    def _build_tune(self) -> None:
        s = self.system
        top = max(s["stock_ratios"]) + s["limits"]["ratios_above_stock"]
        for spin in (self.tune_ratio, self.tune_max_ratio):
            spin.setRange(s["cpu"]["base_ratio"], top)
        now = s["ratios"][-1]  # the all-core ratio
        self.tune_ratio.setValue(now)
        self.tune_max_ratio.setValue(min(now + 2, top))
        self.tune_limits.set_range(s["limits"], unchanged=True)
        for spin in self.tune_limits.spins.values():
            spin.setEnabled(s["power_limits"] is not None)
        self._goal_changed()

    def _show_tune(self, data: dict) -> None:
        ended = self.tune_active and not data["active"]
        self.tune_active = data["active"]
        record = data["record"]
        if data["error"]:
            self.tune_text.setText(data["error"])
        elif record:
            lines = [f"State: {record['state']}"]
            if record["reason"]:
                lines.append(f"Reason: {record['reason']}")
            if record["result"]:
                ratio, offset = record["result"]
                lines.append(f"Result: {_ratios(ratio)} with {offset:+d} mV core offset")
            if record["recovery"]:
                lines.append(f"Crash recovery: {record['recovery']}")
            for n, h in enumerate(record["history"], 1):
                what = _ratios(h.get("ratios") or h["ratio"])
                if h.get("cores"):
                    what = f"{h['ratio']}x for {h['cores']} cores"
                line = f"{n}. {h['stage']} {what} {h['offset_mv']:+d} mV: {h['result']}"
                if h.get("light_mhz"):
                    line += f" [{describe_light(h['light_mhz'])}]"
                lines.append(line + (f" ({h['reason']})" if h["reason"] else ""))
            self.tune_text.setText("\n".join(lines))
        self._enable()
        if ended:
            self.message.setText(f"Tuning {record['state'] if record else 'ended'}.")
            self.refresh()

    def _start_tune(self) -> None:
        args = {
            "goal": self.goal.currentData(),
            "ratio": self.tune_ratio.value(),
            "max_ratio": self.tune_max_ratio.value(),
            "offset_limit_mv": self.tune_offset.value(),
            "start_offset_mv": self.tune_start_offset.value(),
            "max_temp": self.tune_temp.value(),
            "max_hours": self.tune_hours.value(),
            "max_crashes": self.tune_crashes.value(),
            "save": self.tune_save.isChecked(),
        }
        text = (
            "Auto tuning pushes until the test fails, and can crash or hang the computer on "
            "purpose. Unsaved work can be lost and files damaged, so close everything first. "
            "It takes hours and carries on by itself after a reboot.\n\n"
            "A hang may need you to press reset. A passed result is not a guarantee of "
            "stability."
        )
        limits = self.tune_limits.values()
        args |= limits
        if limits:
            text += f"\n\n{LIMIT_WARNING}"
        if args["goal"] == "cores":
            text += (
                "\n\nA ratio for fewer cores counts only if the measured clock reached it, "
                "which some boards do only part of the time."
            )
        if not self.system["cpu"]["tested"]:
            text += "\n\nThis hardware is untested, so this is experimental."
            args["experimental_ok"] = True
        if self.ask("Start auto tuning", text + "\n\nStart?"):
            self._change("tune-start", args, "Auto tuning started.")

    def _stop_tune(self) -> None:
        self.message.setText("Stopping...")
        self.client.stop_stress(lambda _, error: self.message.setText(error or "Tuning stopped."))

    def _build_ratios(self) -> None:
        for n, current in enumerate(self.system["ratios"], 1):
            name = QLabel()
            spin = QSpinBox(suffix="x")
            row, column = 1 + (n - 1) // 8, ((n - 1) % 8)
            self.ratio_grid.addWidget(name, 2 * row - 1, column)
            self.ratio_grid.addWidget(spin, 2 * row, column)
            top = max(self.system["stock_ratios"]) + self.system["limits"]["ratios_above_stock"]
            spin.setRange(self.system["cpu"]["base_ratio"], top)
            spin.setValue(current)
            self.ratio_spins.append((name, spin))
        self._ratio_rows()

    def _ratio_rows(self) -> None:
        single = self.all_cores.isChecked()
        for n, (name, spin) in enumerate(self.ratio_spins, 1):
            name.setText("All cores" if single else f"{n} active")
            name.setVisible(n == 1 or not single)
            spin.setVisible(n == 1 or not single)

    def _show_overclock(self, info: dict) -> None:
        s = self.system
        ratios = s["ratios"]
        same = len(set(ratios)) == 1
        text = f"{ratios[0]}x on all cores" if same else " ".join(f"{r}x" for r in ratios)
        lines = [f"Set on the CPU now: {text}"]
        for name, data in s["mailbox"].items():
            if data is None:
                continue
            line = f"{name.capitalize()} voltage: offset {data['offset_mv']:.0f} mV"
            if data["volts"]:
                mode = "override" if data["override"] else "adaptive"
                line += f", {mode} {data['volts']:.3f} V"
            lines.append(line)
        self.now_set.setText("\n".join(lines))
        allowed = s["voltage_target_allowed"]
        self.core_voltage.load(s["mailbox"]["core"], s["limits"], allowed)
        self.cache_voltage.load(s["mailbox"]["cache"], s["limits"], allowed)
        self.voltage_note.setText(
            "Override and target voltage are disabled because their unit is unconfirmed; "
            "only the offset can be changed."
        )
        self.voltage_note.setVisible(not allowed)
        limits = s["power_limits"]
        self.limit_box.setEnabled(limits is not None)
        if limits:
            lines.append(
                f"Power limits {limits['long_w']} W long, {limits['short_w']} W short; "
                f"current {limits['current_a']} A"
            )
            self.now_set.setText("\n".join(lines))
            for name, spin in self.limit_spins.spins.items():
                spin.setEnabled(not limits[f"{name}_locked"])
                if not self.limit_box.isChecked():
                    spin.setValue(limits[name])

    def _show_power(self, data: dict) -> None:
        chosen = self.governor.currentText()
        self.governor.clear()
        self.governor.addItems([UNCHANGED, *data["governors"]])
        self.governor.setCurrentText(chosen or UNCHANGED)
        for spin in (self.min_mhz, self.max_mhz):
            if data["lowest_khz"]:
                value = spin.value()
                # One step below the lowest frequency stands for "unchanged".
                floor = data["lowest_khz"] // 1000 - 100
                spin.setRange(floor, data["highest_khz"] // 1000)
                spin.setValue(value if value > floor else floor)
        self.governor.setToolTip(f"Now: {data['governor']}")
        self.mode.setToolTip(f"Now: {data['mode']}")
        self.turbo.setToolTip(f"Now: {'on' if data['turbo'] else 'off'}")
        self.min_mhz.setToolTip(f"Now: {(data['min_khz'] or 0) // 1000} MHz")
        self.max_mhz.setToolTip(f"Now: {(data['max_khz'] or 0) // 1000} MHz")
        self.epb.setToolTip(f"Now: {data['epb']}")

    def _show_boot(self, data: dict) -> None:
        if data["error"]:
            state = data["error"]
        elif data["installed"] and data["saved"]:
            state = "Installed. Saved: " + summary(data["saved"])
        else:
            state = "Not installed."
        self.boot_state.setText(state)
        self.boot_current.setText("Current: " + summary(data["current"]))

    def _show_stress(self, data: dict) -> None:
        active, last = data["active"], data["last"]
        ended = self.stress_active and not active
        self.stress_active = active
        if last:
            lines = [f"State: {last['state']}"]
            if last.get("reason"):
                lines.append(f"Reason: {last['reason']}")
            if last.get("revert"):
                lines.append(f"Revert: {last['revert']}")
            if "elapsed_s" in last:
                phases = len(TESTS.get(last.get("test"), ("cpu",)))
                lines.append(f"Ran {last['elapsed_s']} s of {phases * last.get('minutes', 0)} min")
                if last.get("phase"):
                    lines.append(f"Phase: {last['phase']}")
                if last.get("light_cpus"):
                    # After a failure or crash, this points at the weak core.
                    lines.append("Loaded CPUs: " + ", ".join(map(str, last["light_cpus"])))
                lines.append(f"Temperature: {last.get('temp_c')} °C, peak {last.get('peak_c')} °C")
                avg = last.get("avg_mhz")
                if avg or last.get("test") != "light":
                    lines.append(f"Average clock: {f'{avg} MHz' if avg else 'not measured'}")
                if last.get("low"):
                    lines.append(f"Clock {last['low']}")
                if last.get("light_mhz"):
                    lines.append(f"Light load clock: {describe_light(last['light_mhz'])}")
            if last.get("tested"):
                lines.append(f"Tested: {last['tested']}")
            if last.get("unreached"):
                lines.append(last["unreached"])
            self.stress_text.setText("\n".join(lines))
        self._enable()
        if ended:
            self.message.setText(f"Stress test {last['state'] if last else 'ended'}.")
            self.refresh()

    # Changing

    def _enable(self) -> None:
        ready = self.system is not None and self.client.alive and not self.changing
        unlocked = ready and not self.system["cpu"]["lock_reason"]
        idle = not self.stress_active and not self.tune_active
        self.apply_button.setEnabled(bool(unlocked and idle))
        self.power_button.setEnabled(bool(ready and idle and not self.defer.isChecked()))
        self.revert_button.setEnabled(bool(ready))
        self.install_button.setEnabled(bool(ready and idle))
        self.remove_button.setEnabled(bool(ready and idle and self.system["service"]["installed"]))
        self.start_button.setEnabled(bool(ready and idle))
        stressing = self.stress_active and not self.tune_active
        self.stop_button.setEnabled(bool(self.system and stressing))
        self.tune_button.setEnabled(bool(unlocked and idle))
        self.tune_stop_button.setEnabled(bool(self.system and self.tune_active))

    def ask(self, title: str, text: str) -> bool:
        return QMessageBox.question(self, title, text) == QMessageBox.StandardButton.Yes

    def _change(self, op: str, args: dict, done: str) -> None:
        def finished(result, error):
            self.changing = False
            if error:
                self.message.setText(error)
            else:
                measured = (result or {}).get("measured_mhz")
                extra = f" Measured {measured} MHz under load." if measured else ""
                self.message.setText(done + extra)
                # Ticked boxes would otherwise keep old values and resend them.
                self.core_voltage.setChecked(False)
                self.limit_box.setChecked(False)
                self.cache_voltage.setChecked(False)
            self._enable()
            self.refresh()

        self.changing = True
        self.message.setText("Working...")
        self._enable()
        self.client.request(op, args, finished)

    def apply_args(self) -> dict:
        args: dict = {}
        if self.set_ratios.isChecked():
            spins = self.ratio_spins[:1] if self.all_cores.isChecked() else self.ratio_spins
            args["ratios"] = [spin.value() for _, spin in spins]
        for name, box in (("core", self.core_voltage), ("cache", self.cache_voltage)):
            wanted = box.request()
            if wanted:
                args[name] = wanted
        if self.limit_box.isEnabled() and self.limit_box.isChecked():
            args["power_limits"] = self.limit_spins.values()
        return args

    def _apply(self) -> None:
        args = self.apply_args()
        if not args:
            self.message.setText("Tick what you want to change first.")
            return
        if not self.system["cpu"]["tested"]:
            if not self.settings.value("experimental_ok", False, type=bool):
                if not self.ask("Untested hardware", "Overclocking is experimental on this "
                                "hardware. Continue?"):  # fmt: skip
                    return
                self.settings.setValue("experimental_ok", True)
            args["experimental_ok"] = True
        reasons = confirm.reasons(self.system, args)
        if reasons and not self.ask("Confirm", "\n".join(reasons) + "\n\nApply?"):
            return
        self._change("apply", args, "Applied.")

    def power_args(self) -> dict:
        args: dict = {}
        if self.governor.currentText() != UNCHANGED:
            args["governor"] = self.governor.currentText()
        if self.mode.currentText() != UNCHANGED:
            args["mode"] = self.mode.currentText()
        if self.turbo.currentText() != UNCHANGED:
            args["turbo"] = self.turbo.currentText() == "on"
        for key, spin in (("min_khz", self.min_mhz), ("max_khz", self.max_mhz)):
            if spin.value() > spin.minimum():
                args[key] = spin.value() * 1000
        if self.epb.value() >= 0:
            args["epb"] = self.epb.value()
        return args

    def _set_power(self) -> None:
        args = self.power_args()
        if not args:
            self.message.setText("Every setting is unchanged.")
            return
        self._change("set-power", args, "Governor settings applied.")

    def _install(self) -> None:
        current = self.system["service"]["current"]
        args = {}
        if not self.system["cpu"]["tested"]:
            args["experimental_ok"] = True
        text = "These will be applied at every boot and after resume:\n\n" + summary(current)
        if not current["tested_minutes"]:
            text += "\n\nThey have NOT passed a stress test since this boot."
        if not args:
            text += "\n\nInstall?"
        else:
            text += "\n\nThis hardware is untested, so this is experimental. Install?"
        if self.ask("Apply at boot", text):
            self._change("install-service", args, "Installed.")

    def _start_stress(self) -> None:
        args = {"minutes": self.duration.currentData(), "max_temp": self.max_temp.value()}
        args["test"] = self.test.currentData()
        self._change("stress-start", args, "Stress test started.")

    def _stop_stress(self) -> None:
        self.message.setText("Stopping...")
        self.client.stop_stress(lambda _, error: self.message.setText(error or "Test stopped."))

    # Helper lifetime

    def _lost(self, message: str) -> None:
        self.message.setText(message)
        self.reconnect.show()
        self._enable()

    def _reconnect(self) -> None:
        self.reconnect.hide()
        self.polling = False
        self.changing = False
        self.client.restart()
        self.message.setText("Connecting to the helper...")
        self.refresh()

    def closeEvent(self, event) -> None:
        self.timer.stop()
        self.client.close()
        super().closeEvent(event)
