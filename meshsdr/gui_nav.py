"""
Mouse navigation shared by the GUI's spectrum panes (RTL-SDR, 2.4 GHz, sub-GHz):

  left-drag left/right     the spectrum follows the mouse; on release the source is retuned to
                           the new centre (when it can be tuned; otherwise plain panning)
  horizontal wheel         pans left/right only (tilt wheel / touchpad, any modifier); retunes
                           like a drag once the scrolling stops
  Ctrl + wheel             dB scale of the spectrum, zoomed around the mouse
  Ctrl + Shift + wheel     span (the pane's span steps; the RTL-SDR's bandwidth is fixed, so its
                           visible bandwidth is zoomed instead)

Plain (vertical) wheel zoom, right-drag and the right-click menu stay pyqtgraph's.
"""

from __future__ import annotations

import pyqtgraph as pg
from pyqtgraph.Qt import QtCore

CTRL = QtCore.Qt.KeyboardModifier.ControlModifier
SHIFT = QtCore.Qt.KeyboardModifier.ShiftModifier
DB_SPAN = (5.0, 250.0)          # dB scale limits for Ctrl+wheel


class NavViewBox(pg.ViewBox):
    """A ViewBox that hands left-drags and Ctrl+wheel to its Navigator (if any)."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.nav: Navigator | None = None

    def mouseDragEvent(self, ev, axis=None):
        nav = self.nav
        if nav is None or axis is not None or ev.button() != QtCore.Qt.MouseButton.LeftButton or not nav.can_drag():
            return super().mouseDragEvent(ev, axis)
        ev.accept()
        nav.drag(self, ev)

    def wheelEvent(self, ev, axis=None):
        nav = self.nav
        mods = ev.modifiers()
        delta = ev.delta()
        if nav is not None and axis is None and delta:
            if ev.orientation() == QtCore.Qt.Orientation.Horizontal:
                ev.accept()
                nav.pan_wheel(self, delta)         # never zooms: pyqtgraph would zoom on it
                return
            if mods & CTRL:
                ev.accept()
                if mods & SHIFT:
                    nav.span_wheel(self, ev, delta)
                else:
                    nav.db_wheel(self, ev, delta)
                return
        super().wheelEvent(ev, axis)


class Navigator:
    """
    Joins a pane's x-linked plots. The pane supplies:
      can_retune() -> bool        whether a drag retunes (else it just pans)
      retune(delta_mhz)           move the centre by this much (rounding is the pane's)
      restore()                   put the x range and limits back (after a drag that changed nothing)
      span_step(step, x_mhz)      +1 = wider, -1 = narrower (None: zoom the visible x range)
      db_changed(lo, hi)          after a Ctrl+wheel change of the spectrum's dB scale (optional)
    """

    def __init__(self, plots, spec_plot, *, can_retune, retune, restore, span_step=None, db_changed=None):
        self.plots = list(plots)
        self.spec_vb: NavViewBox = spec_plot.getViewBox()
        self.can_retune, self.retune, self.restore = can_retune, retune, restore
        self.span_step, self.db_changed = span_step, db_changed
        self._start = None
        self._pan = None                    # horizontal-wheel pan in progress: [x0, x1, dx]
        self._pan_timer = QtCore.QTimer()
        self._pan_timer.setSingleShot(True)
        self._pan_timer.setInterval(400)    # scrolling stopped: retune
        self._pan_timer.timeout.connect(self._pan_done)
        for p in self.plots:
            vb = p.getViewBox()
            if isinstance(vb, NavViewBox):
                vb.nav = self

    def can_drag(self) -> bool:
        return bool(self.can_retune())

    def drag(self, vb: NavViewBox, ev):
        if ev.isStart() or self._start is None:
            (x0, x1), w = vb.viewRange()[0], max(vb.width(), 1.0)
            self._start = (x0, x1, (x1 - x0) / w)
            for p in self.plots:            # the view may leave the tuned span while dragging
                p.getViewBox().setLimits(xMin=None, xMax=None)
        x0, x1, mhz_per_px = self._start
        dx = (ev.buttonDownPos().x() - ev.pos().x()) * mhz_per_px
        vb.setXRange(x0 + dx, x1 + dx, padding=0)          # the x-linked plots follow
        if ev.isFinish():
            self._start = None
            if abs(dx) < mhz_per_px * 2:                    # a click, not a drag
                self.restore()
            else:
                self.retune(dx)

    def pan_wheel(self, vb: NavViewBox, delta: float):
        """Horizontal scroll: move the view by 10 % of its width per wheel step (120)."""
        (x0, x1) = vb.viewRange()[0]
        shift = -(delta / 120) * 0.1 * (x1 - x0)          # positive delta: towards lower frequencies
        if not self.can_retune():
            vb.setXRange(x0 + shift, x1 + shift, padding=0)   # stays inside the limits
            return
        if self._pan is None:
            self._pan = [x0, x1, 0.0]
            for p in self.plots:
                p.getViewBox().setLimits(xMin=None, xMax=None)
        self._pan[2] += shift
        px0, px1, dx = self._pan
        vb.setXRange(px0 + dx, px1 + dx, padding=0)
        self._pan_timer.start()

    def _pan_done(self):
        pan, self._pan = self._pan, None
        if pan is None:
            return
        if abs(pan[2]) < (pan[1] - pan[0]) * 0.01:
            self.restore()
        else:
            self.retune(pan[2])

    def db_wheel(self, vb: NavViewBox, ev, delta: float):
        """Zoom the spectrum's dB scale around the mouse (or the middle, over another plot)."""
        sv = self.spec_vb
        y0, y1 = sv.viewRange()[1]
        y = sv.mapSceneToView(ev.scenePos()).y() if vb is sv else (y0 + y1) / 2
        f = 0.85 ** (delta / 120)                           # wheel up: fewer dB on screen
        span = min(max((y1 - y0) * f, DB_SPAN[0]), DB_SPAN[1])
        frac = (y - y0) / (y1 - y0) if y1 > y0 else 0.5
        lo = y - span * frac
        sv.setYRange(lo, lo + span, padding=0)
        if self.db_changed:
            self.db_changed(lo, lo + span)

    def span_wheel(self, vb: NavViewBox, ev, delta: float):
        step = -1 if delta > 0 else 1                       # positive delta (as wheel up): narrower
        x = vb.mapSceneToView(ev.scenePos()).x()
        if self.span_step is not None:
            self.span_step(step, x)
            return
        (x0, x1) = vb.viewRange()[0]                        # fixed bandwidth: zoom what is shown
        f = 1.25 if step > 0 else 0.8
        frac = (x - x0) / (x1 - x0) if x1 > x0 else 0.5
        w = (x1 - x0) * f
        vb.setXRange(x - w * frac, x - w * frac + w, padding=0)
