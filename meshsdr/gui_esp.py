"""
GUI pane for an ESP-SDR stream (meshsdr.espsdr): the 2.4 GHz spectrum (band plan, Wi-Fi channels,
BLE advertising channels) or the T3-S3's SX1262 sub-GHz sweeps (band plan, EU868 sub-bands):
band strip, spectrum trace and waterfall. PaneSwitcher puts them next to the RTL-SDR box in any
combination (View, V).
"""

import time

import numpy as np
import pyqtgraph as pg
from pyqtgraph.Qt import QtCore, QtGui, QtWidgets

from .espsdr import EspSdrSource
from .gui_nav import Navigator, NavViewBox
from .ui_settings import UISettings

FG, DIM = "#cccccc", "#808080"
MAX_COLS = 1024
FLOOR_TAU_S = 8.0
PANE_COLORS = {"esp": "#3b6fa5", "sx": "#8a5a2e"}


class EspPane(QtWidgets.QWidget):
    """One stream (EspSdrSource for 2.4 GHz, or its .sx for the SX1262); its class attributes say
    the unit, tuning range, spans, presets and overlay layout."""

    def __init__(self, src, settings: UISettings, lut: np.ndarray, parent=None):
        super().__init__(parent)
        self.src = src
        self.settings = settings
        self._geo_seen = -1
        self.floor, self.ceil = src.levels
        self._floor_init = False
        self._last_tick = time.time()
        self.peak = None

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        bar = QtWidgets.QHBoxLayout()
        bar.setContentsMargins(4, 0, 4, 0)
        bar.addWidget(QtWidgets.QLabel("centre"))
        lo, hi = src.tune_range_mhz
        self.center_box = QtWidgets.QDoubleSpinBox()
        self.center_box.setDecimals(src.center_decimals)
        self.center_box.setRange(lo, hi)
        self.center_box.setSingleStep(1.0)
        self.center_box.setSuffix(" MHz")
        self.center_box.setValue(src.center_hz / 1e6)
        self.center_box.setKeyboardTracking(False)          # retune on Enter / arrows, not per digit
        self.center_box.valueChanged.connect(self._retune)
        self.center_box.setToolTip(
            "SX1262 sweep centre (150–960 MHz; the T3-S3's antenna and filter are for 868 MHz)"
            if src.rbw_choices else
            f"ESP32 LO / view centre (whole MHz). The S3 receives about {lo:g}–{hi:g} MHz; below 2210 MHz "
            "it uses a 5/6 divider path with more spurs.")
        bar.addWidget(self.center_box)
        bar.addWidget(QtWidgets.QLabel("span"))
        self.span_box = QtWidgets.QComboBox()
        for s in src.spans_mhz:
            self.span_box.addItem(f"{s:g} MHz", s)
        self._select_span(src.span_mhz)
        self.span_box.currentIndexChanged.connect(lambda _: self._set_span(self.span_box.currentData()))
        self.span_box.setToolTip("SX1262: more span at the same RBW = more points = slower sweeps"
                                 if src.rbw_choices else
                                 "Wider than one ~60 MHz capture: retune-and-stitch, fewer rows per second")
        bar.addWidget(self.span_box)
        self.rbw_box = None
        if src.rbw_choices:
            bar.addWidget(QtWidgets.QLabel("RBW"))
            self.rbw_box = QtWidgets.QComboBox()
            for r in src.rbw_choices:
                self.rbw_box.addItem("auto" if not r else f"{r:g} kHz", r)
            self.rbw_box.setCurrentIndex(max(self.rbw_box.findData(src.rbw_khz), 0))
            self.rbw_box.currentIndexChanged.connect(lambda _: src.set_rbw(self.rbw_box.currentData()))
            self.rbw_box.setToolTip("SX1262 RX filter, also the step between points. Narrow = finer and more "
                                    "sensitive but slower (the RSSI needs ~20000/RBW µs to settle per point). "
                                    "auto ≈ 128 points per sweep")
            bar.addWidget(self.rbw_box)
        self.rx_box = None
        ctl = getattr(getattr(src, "parent", None), "sx_rx", None)    # meshsdr.sxrx.SxReceiver
        if src.rbw_choices and ctl is not None:
            bar.addWidget(QtWidgets.QLabel("receive"))
            self.rx_box = QtWidgets.QComboBox()
            self.rx_box.addItem("off (sweep)", "")
            for name in ctl.choices():
                self.rx_box.addItem(name, name)
            self.rx_box.setCurrentIndex(max(self.rx_box.findData(ctl.rx.name if ctl.rx else ""), 0))
            self.rx_box.currentIndexChanged.connect(lambda _: self._select_rx(ctl, self.rx_box.currentData()))
            self.rx_box.setToolTip("Let the SX1262 demodulate one of the decoders' channels: its packets go to "
                                   "the packet list like the RTL-SDR's. One channel at a time; the sweeps and "
                                   "the 2.4 GHz view pause meanwhile.")
            bar.addWidget(self.rx_box)
        for label, (c, sp) in src.presets.items():
            b = QtWidgets.QPushButton(label)
            b.clicked.connect(lambda _=False, c=c, sp=sp: self._preset(c, sp))
            bar.addWidget(b)
        self.status = QtWidgets.QLabel()
        self.status.setStyleSheet(f"color: {DIM};")
        # its own line, allowed to be cut off: it must not widen the pane in split view
        self.status.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        bar.addStretch(1)
        # the control row may be cut off rather than force the pane wider than its share of the row
        bar_w = QtWidgets.QWidget()
        bar_w.setLayout(bar)
        bar_w.setMinimumWidth(0)
        bar_w.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
        lay.addWidget(bar_w)
        lay.addWidget(self.status)

        glw = pg.GraphicsLayoutWidget()
        lay.addWidget(glw, 1)
        self.band_plot = glw.addPlot(row=0, col=0, viewBox=NavViewBox())
        self.band_plot.hideAxis("bottom")
        self.band_plot.getAxis("left").setStyle(showValues=False)
        self.band_plot.setMouseEnabled(x=True, y=False)
        self.band_plot.invertY(True)
        rows = 1 + max(src.overlay_rows.values(), default=0)
        self.band_plot.setYRange(0, rows, padding=0)
        self.band_plot.setFixedHeight(rows * 20 + 6)
        self.spec_plot = glw.addPlot(row=1, col=0, viewBox=NavViewBox())
        self.spec_plot.setLabel("left", src.unit)
        grad = QtGui.QLinearGradient(0, 0, 0, 1)
        grad.setCoordinateMode(QtGui.QGradient.CoordinateMode.ObjectMode)
        grad.setColorAt(0.0, QtGui.QColor(94, 166, 255, 150))
        grad.setColorAt(1.0, QtGui.QColor(94, 166, 255, 10))
        self.spec_curve = self.spec_plot.plot(pen=pg.mkPen("#5ea6ff", width=1.2), brush=QtGui.QBrush(grad),
                                              fillLevel=src.y_range[0])
        self.peak_curve = self.spec_plot.plot(pen=pg.mkPen((120, 120, 120, 120), width=1))
        self.spec_plot.setMouseEnabled(x=True, y=True)
        self.spec_plot.setClipToView(True)
        self.spec_plot.setDownsampling(auto=True, mode="peak")
        self.spec_plot.setYRange(*src.y_range, padding=0)
        self.wf_plot = glw.addPlot(row=2, col=0, viewBox=NavViewBox())
        self.wf_plot.setLabel("left", "seconds ago")
        self.wf_plot.setLabel("bottom", "MHz")
        self.wf_plot.setMouseEnabled(x=True, y=False)
        for p in (self.band_plot, self.wf_plot):
            p.setXLink(self.spec_plot)
        glw.ci.layout.setRowStretchFactor(1, 2)
        glw.ci.layout.setRowStretchFactor(2, 3)
        self.wf_img = pg.ImageItem(axisOrder="row-major")
        self.wf_img.setLookupTable(lut)
        self.wf_plot.addItem(self.wf_img)
        for p in (self.band_plot, self.spec_plot, self.wf_plot):
            p.hideButtons()
            p.showGrid(x=settings.grid_alpha > 0, y=settings.grid_alpha > 0, alpha=settings.grid_alpha or None)
        self._add_overlays()
        self.spec_plot.scene().sigMouseClicked.connect(lambda ev: ev.double() and self.reset_view())
        # drag = retune, Ctrl+wheel = dB scale, Ctrl+horizontal wheel = span (meshsdr.gui_nav)
        self.nav = Navigator((self.band_plot, self.spec_plot, self.wf_plot), self.spec_plot,
                             can_retune=lambda: True, retune=self._drag_retune, restore=self._apply_x,
                             span_step=self._span_step, db_changed=lambda lo, hi: self.spec_curve.setFillLevel(lo))
        self._reset_waterfall()

        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(int(1000 / settings.lines_per_second))
        self.trace_timer = QtCore.QTimer(self)
        self.trace_timer.timeout.connect(self._tick_trace)
        self.trace_timer.start(int(1000 / min(settings.spectrum_fps, 20)))
        self.slow = QtCore.QTimer(self)
        self.slow.timeout.connect(self._tick_slow)
        self.slow.start(500)

    # ------------------------------------------------------------------ overlays

    def _add_overlays(self):
        """Band plan in row 0, other kinds in the rows src.overlay_rows gives them (2.4 GHz: Wi-Fi
        channels in resistor colours, BLE advertising; sub-GHz: EU868 sub-bands); kinds in
        overlay_lines / overlay_regions also as lines / shading on the spectrum."""
        rows = self.src.overlay_rows
        for b in self.src.bands:
            r, g, bl = b.color
            row = rows.get(b.kind, 0)
            bar = pg.BarGraphItem(x0=[b.start_hz / 1e6], x1=[b.end_hz / 1e6], y0=[row + 0.08], height=[0.84],
                                  brush=pg.mkBrush(r, g, bl, 150 if row else 90), pen=pg.mkPen((r, g, bl, 220)))
            bar.setToolTip(f"{b.label}\n{b.start_hz / 1e6:g}–{b.end_hz / 1e6:g} MHz\n{b.detail}")
            self.band_plot.addItem(bar)
            light = sum(b.color) > 400
            t = pg.TextItem(b.label, color=(20, 20, 20) if light else (235, 235, 235), anchor=(0.5, 0.5))
            t.setPos(b.center_hz / 1e6, row + 0.5)
            self.band_plot.addItem(t, ignoreBounds=True)
            if b.kind in self.src.overlay_lines:
                line = pg.InfiniteLine(b.center_hz / 1e6, angle=90,
                                       pen=pg.mkPen((r, g, bl, 90), style=QtCore.Qt.PenStyle.DashLine))
                self.spec_plot.addItem(line, ignoreBounds=True)
            elif b.kind in self.src.overlay_regions:
                reg = pg.LinearRegionItem((b.start_hz / 1e6, b.end_hz / 1e6), movable=False,
                                          brush=pg.mkBrush(r, g, bl, 25), pen=pg.mkPen((r, g, bl, 80)))
                reg.setZValue(-10)
                self.spec_plot.addItem(reg, ignoreBounds=True)

    # ------------------------------------------------------------------ controls

    def _retune(self, mhz: float):
        try:
            self.src.set_center(mhz * 1e6)
        except ValueError as e:
            self.status.setText(str(e))

    def _select_rx(self, ctl, name: str):
        try:
            ctl.select(name or None)
        except ValueError as e:
            self.status.setText(str(e))

    def _set_span(self, mhz):
        if mhz:
            self.src.set_span(float(mhz))

    def _drag_retune(self, delta_mhz: float):
        lo, hi = self.src.tune_range_mhz
        step = 10 ** -self.src.center_decimals              # 2.4 GHz: whole MHz; SX1262: 1 kHz
        new = min(max(round((self.src._want[0] + delta_mhz) / step) * step, lo), hi)
        if abs(new - self.src._want[0]) < step / 2:
            self._apply_x()
            return
        self.center_box.blockSignals(True)
        self.center_box.setValue(new)
        self.center_box.blockSignals(False)
        try:
            self.src.set_center(new * 1e6)                  # the new rows reset the view (_follow_geometry)
        except ValueError as e:
            self.status.setText(str(e))
            self._apply_x()

    def _span_step(self, step: int, _x_mhz: float):
        spans = self.src.spans_mhz
        cur = min(range(len(spans)), key=lambda i: abs(spans[i] - self.src.span_mhz))
        i = min(max(cur + step, 0), len(spans) - 1)
        if i != cur:
            self._select_span(spans[i])
            self.src.set_span(float(spans[i]))

    def _apply_x(self):
        """x limits and range for the current frequency axis (also after a drag that didn't retune)."""
        f0, f1 = self.freqs_mhz[0], self.freqs_mhz[-1]
        for p in (self.band_plot, self.spec_plot, self.wf_plot):
            p.setLimits(xMin=f0, xMax=f1, minXRange=(f1 - f0) / 500)
        self.spec_plot.setXRange(f0, f1, padding=0)

    def _select_span(self, mhz: float):
        self.span_box.blockSignals(True)
        spans = self.src.spans_mhz
        self.span_box.setCurrentIndex(max(self.span_box.findData(min(spans, key=lambda s: abs(s - mhz))), 0))
        self.span_box.blockSignals(False)

    def _preset(self, center: float, span: float):
        self.center_box.blockSignals(True)
        self.center_box.setValue(center)
        self.center_box.blockSignals(False)
        self._select_span(span)
        self.src.set_span(span)
        self.src.set_center(center * 1e6)

    def reset_view(self):
        f = self.src.freq_axis_hz / 1e6
        self.spec_plot.setXRange(f[0], f[-1], padding=0)
        self.spec_plot.setYRange(*self.src.y_range, padding=0)

    # ------------------------------------------------------------------ waterfall

    def _reset_waterfall(self):
        st = self.settings
        self.freqs_mhz = self.src.freq_axis_hz / 1e6
        n = len(self.freqs_mhz)
        self.row_dt = 1.0 / st.lines_per_second
        self.rows = max(2, int(round(st.history_s * st.lines_per_second)))
        self.pool = max(1, -(-n // MAX_COLS))
        self.cols = max(1, n // self.pool)
        self.wf_buf = np.full((2 * self.rows, self.cols), self.floor, dtype=np.float32)
        self.wf_idx = 0
        self._line_debt = 0.0
        self.peak = None
        f0, f1 = self.freqs_mhz[0], self.freqs_mhz[-1]
        self.wf_img.setImage(np.zeros((self.rows, self.cols), np.uint8), autoLevels=False, levels=(0, 255))
        self.wf_img.setRect(QtCore.QRectF(f0, 0, f1 - f0, st.history_s))
        self.wf_plot.setYRange(0, st.history_s, padding=0)
        self.wf_plot.setLimits(yMin=0, yMax=st.history_s)
        self._apply_x()

    def _follow_geometry(self) -> bool:
        if self.src.geometry_version != self._geo_seen and self.src.geometry is not None:
            self._geo_seen = self.src.geometry_version
            self._reset_waterfall()
            self.center_box.blockSignals(True)
            self.center_box.setValue(self.src._want[0])      # the requested centre, not the snapped one
            self.center_box.blockSignals(False)
            return True
        return False

    def _tick(self):
        now = time.time()
        dt, self._last_tick = now - self._last_tick, now
        self._follow_geometry()
        db = self.src.take_spectrum("gui-waterfall", self.settings.detector.lower())
        if db is not None and len(db) == len(self.freqs_mhz):
            row = db[: self.cols * self.pool].reshape(self.cols, self.pool).max(axis=1)
            target = float(np.percentile(row, 25)) - 3
            if not self._floor_init:
                self.floor, self._floor_init = target, True
            else:
                self.floor += (target - self.floor) * min(dt / FLOOR_TAU_S, 1.0)
            self.ceil = self.floor + max(self.settings.level_range_db, 40.0)
        else:
            row = self.wf_buf[self.wf_idx]
        self._line_debt += dt / self.row_dt
        n = min(max(int(self._line_debt), 1 if self._line_debt >= 0.5 else 0), self.rows)
        self._line_debt -= n
        row = np.array(row, copy=True)
        for _ in range(n):
            self.wf_idx = (self.wf_idx - 1) % self.rows
            self.wf_buf[self.wf_idx] = row
            self.wf_buf[self.wf_idx + self.rows] = row
        view = self.wf_buf[self.wf_idx:self.wf_idx + self.rows]
        idx = np.clip((view - self.floor) * (255.0 / max(self.ceil - self.floor, 1e-3)), 0, 255).astype(np.uint8)
        self.wf_img.setImage(idx, autoLevels=False, levels=(0, 255))

    def _tick_trace(self):
        db = self.src.take_spectrum("gui-trace", self.settings.detector.lower())
        if db is None or len(db) != len(self.freqs_mhz):
            return
        self.spec_curve.setData(self.freqs_mhz, db)
        if self.settings.peak_hold:
            now = time.time()
            decay = self.settings.peak_decay_db_s * (now - getattr(self, "_last_trace", now))
            self._last_trace = now
            self.peak = db.copy() if self.peak is None or len(self.peak) != len(db) \
                else np.maximum(self.peak - decay, db)
            self.peak_curve.setData(self.freqs_mhz, self.peak)
        else:
            self.peak_curve.setData([], [])

    def _tick_slow(self):
        self.status.setText(self.src.status_text())
        self.status.setToolTip(self.src.error or "")

    def set_lut(self, lut: np.ndarray):
        self.wf_img.setLookupTable(lut)

    def apply_settings(self, settings: UISettings):
        self.settings = settings
        self.timer.setInterval(int(1000 / settings.lines_per_second))
        self.trace_timer.setInterval(int(1000 / min(settings.spectrum_fps, 20)))
        self._reset_waterfall()

    def release(self):
        self.src.release_spectrum("gui-waterfall", "gui-trace")


# ---------------------------------------------------------------------------- views

VIEW_LABELS = {"rtl": "RTL-SDR", "esp": "2.4 GHz", "sx": "Sub-GHz"}
VIEW_ORDER = ["rtl", "esp", "sx"]


class PaneSwitcher(QtCore.QObject):
    """The spectrum row: RTL-SDR, 2.4 GHz and SX1262 sub-GHz panes side by side in any combination
    (View menu; V cycles all → each alone). The sub-GHz pane appears once the board says it has an
    SX1262. Only the shown ESP-SDR streams get time on the board's port (set_roles)."""

    def __init__(self, win, settings: UISettings, save, esp: EspSdrSource | None, lut_fn, box_fn):
        super().__init__(win)
        self.win, self.settings, self.save, self.esp = win, settings, save, esp
        self.lut_fn, self.box_fn = lut_fn, box_fn
        self.splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        self.boxes: dict[str, QtWidgets.QWidget] = {}
        self.panes: dict[str, EspPane] = {}
        self.wanted = settings.view
        self.button = QtWidgets.QToolButton()
        self.button.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.button.setToolTip("Which spectra to show side by side (V: all, then each alone; ▾: pick any)")
        self.button.clicked.connect(self.next_view)
        self.menu = QtWidgets.QMenu(self.button)
        self.button.setMenu(self.menu)
        QtGui.QShortcut(QtGui.QKeySequence("V"), win, self.next_view)
        if esp is not None:
            self.add_stream("esp", esp)
            self.timer = QtCore.QTimer(self)
            self.timer.timeout.connect(self._check_sx)
            self.timer.start(500)

    def add_box(self, name: str, box: QtWidgets.QWidget):
        self.boxes[name] = box
        order = [n for n in VIEW_ORDER if n in self.boxes]
        self.splitter.insertWidget(order.index(name), box)
        for i in range(len(order)):
            self.splitter.setStretchFactor(i, 1)
        self.apply()

    def add_stream(self, name: str, src):
        pane = EspPane(src, self.settings, self.lut_fn(self.settings.colormap))
        self.panes[name] = pane
        self.add_box(name, self.box_fn(src.title, PANE_COLORS[name], pane))

    def _check_sx(self):
        if "sx" not in self.boxes and self.esp.sx.available:
            self.add_stream("sx", self.esp.sx)

    def shown(self) -> list[str]:
        order = [n for n in VIEW_ORDER if n in self.boxes]
        names = [n for n in order if n in self.wanted.split("+")]
        return names or order

    def apply(self, view: str | None = None, save: bool = False):
        if view is not None:
            self.wanted = view
        names = self.shown()
        for n, box in self.boxes.items():
            box.setVisible(n in names)
        self.splitter.setSizes([10000 if n in names else 0 for n in VIEW_ORDER if n in self.boxes])
        self.button.setText("◫ View: " + " | ".join(VIEW_LABELS[n] for n in names))
        if self.esp is not None:
            self.esp.set_roles({"24": "esp" in names, "sx": "sx" in names})
        self.menu.clear()
        for n in (n for n in VIEW_ORDER if n in self.boxes):
            act = self.menu.addAction(VIEW_LABELS[n])
            act.setCheckable(True)
            act.setChecked(n in names)
            act.toggled.connect(lambda on, n=n: self._toggle(n, on))
        if save and self.settings.view != self.wanted:
            self.settings.view = self.wanted
            self.save()

    def _toggle(self, name: str, on: bool):
        names = set(self.shown()) | {name} if on else set(self.shown()) - {name}
        if not names:                       # keep at least one
            QtCore.QTimer.singleShot(0, self.apply)
            return
        QtCore.QTimer.singleShot(0, lambda: self.apply("+".join(n for n in VIEW_ORDER if n in names), save=True))

    def next_view(self):
        order = [n for n in VIEW_ORDER if n in self.boxes]
        options = ["+".join(order)] + (order if len(order) > 1 else [])
        cur = "+".join(self.shown())
        self.apply(options[(options.index(cur) + 1) % len(options)] if cur in options else options[0], save=True)

    def apply_settings(self, new: UISettings):
        self.settings = new
        for pane in self.panes.values():
            pane.set_lut(self.lut_fn(new.colormap))
            pane.apply_settings(new)

    def reset_view(self):
        for pane in self.panes.values():
            pane.reset_view()

    def release(self):
        for pane in self.panes.values():
            pane.release()


# ---------------------------------------------------------------------------- without an RTL-SDR

def run_esp_gui(src: EspSdrSource, settings: UISettings, settings_path: str | None = None,
                screenshot: str | None = None, screenshot_after: float = 8.0):
    """The ESP-SDR panes only (2.4 GHz and, on a T3-S3, sub-GHz): no RTL-SDR, no decoders."""
    import signal

    from . import ui_settings
    from .gui import BG, FG, SettingsDialog, _box, _lut

    app = pg.mkQApp("LoRaSpy")
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: app.quit())
    wake = QtCore.QTimer()
    wake.timeout.connect(lambda: None)
    wake.start(200)
    pg.setConfigOptions(antialias=False, background=BG, foreground=FG)
    win = QtWidgets.QMainWindow()
    win.setWindowTitle("LoRaSpy — ESP-SDR (no RTL-SDR)")
    win.resize(1500, 800)
    win.setStyleSheet(f"QMainWindow, QWidget {{ background: {BG}; color: {FG}; }}")

    def save():
        if settings_path:
            ui_settings.save(settings_path, switcher.settings)

    switcher = PaneSwitcher(win, settings, save, src, _lut, _box)
    win.setCentralWidget(switcher.splitter)

    def apply(new: UISettings):
        switcher.apply_settings(new)
        if settings_path:
            ui_settings.save(settings_path, new)

    tb = win.addToolBar("main")
    tb.setMovable(False)
    act = QtGui.QAction("⚙ Settings", win)
    act.setShortcut(QtGui.QKeySequence("Ctrl+,"))
    act.setToolTip("waterfall speed and length, colour map, detector, peak hold (FFT size/window: RTL-SDR only)")
    act.triggered.connect(lambda: SettingsDialog(win, switcher.settings, apply).exec())
    tb.addAction(act)
    reset = QtGui.QAction("⤢ Reset view", win)
    reset.setShortcut(QtGui.QKeySequence("R"))
    reset.triggered.connect(switcher.reset_view)
    tb.addAction(reset)
    tb.addSeparator()
    tb.addWidget(switcher.button)
    win.show()
    if screenshot:
        def grab():
            win.grab().save(screenshot)
            app.quit()
        QtCore.QTimer.singleShot(int(screenshot_after * 1000), grab)
    try:
        app.exec()
    finally:
        switcher.release()
