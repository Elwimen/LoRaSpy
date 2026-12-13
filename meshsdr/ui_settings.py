"""
Display settings for the spectrum/waterfall views, persisted as JSON (gui_settings.json next
to the config). Edited from the GUI's Settings dialog; every field applies live.

Spectrum model (as in SDRangel / SDR#): every sample goes through the FFT; each displayed
spectrum frame / waterfall line shows the detector (peak or mean) over all FFTs since the
previous one. No averaging across frames, except the optional trace average (Plot Options).
Levels are dBFS (0 dBFS = full-scale sine).
"""

import json
import logging
from dataclasses import asdict, dataclass, fields
from pathlib import Path

log = logging.getLogger(__name__)

DETECTORS = ["Peak", "Mean"]
WINDOWS = ["Blackman-Harris", "Hann", "Hamming", "Blackman", "Nuttall", "Flat-top", "Rectangular"]
FFT_SIZES = [256, 512, 1024, 2048, 4096, 8192]
COLORMAPS = ["btop", "viridis", "inferno", "plasma", "magma", "turbo", "grey"]
# GUI right-click "Plot Options" choices
TRACE_AVERAGES = [1, 2, 4, 8, 16, 32]          # 1 = off
GRID_ALPHAS = {"Off": 0.0, "Light": 0.15, "Strong": 0.4}
OPACITIES = [1.0, 0.7, 0.4]
DOWNSAMPLE_MODES = ["peak", "mean", "off"]
VIEW_NAMES = ["rtl", "esp", "sx"]              # spectrum row: RTL-SDR, 2.4 GHz ESP-SDR, SX1262 sub-GHz


def normalize_view(view) -> str:
    """'rtl+sx', 'esp', … in canonical order; 'split' (older settings) = rtl+esp."""
    view = "rtl+esp" if view == "split" else str(view or "")
    names = [n for n in VIEW_NAMES if n in view.replace(",", "+").split("+")]
    return "+".join(names) or "rtl+esp+sx"


@dataclass
class UISettings:
    fft_size: int = 1024
    window: str = "Blackman-Harris"
    detector: str = "Peak"             # per display frame over all FFTs in it: Peak (max) or Mean
    spectrum_fps: float = 25.0         # spectrum trace refresh rate
    lines_per_second: float = 10.0     # waterfall rows per second
    history_s: float = 30.0            # waterfall length
    auto_levels: bool = True           # track the noise floor slowly; range = level_range_db above it
    level_range_db: float = 30.0       # dynamic range shown in auto mode (RTL-SDR: ~40 dB usable)
    level_min_db: float = -100.0       # manual range (used when auto_levels is off)
    level_max_db: float = -50.0
    spectrum_top_db: float = -10.0     # spectrum plot vertical scale (dBFS)
    spectrum_bottom_db: float = -110.0
    colormap: str = "btop"
    peak_hold: bool = False
    peak_decay_db_s: float = 3.0
    # right-click "Plot Options" (GUI)
    trace_average: int = 1             # exponential average of the trace over ~N frames (linear power); 1 = off
    grid_alpha: float = 0.15           # grid on spectrum and waterfall; 0 = off
    trace_opacity: float = 1.0
    waterfall_opacity: float = 1.0
    trace_points: bool = False         # draw a point per plotted value (FFT bins when zoomed in)
    downsample: str = "peak"           # trace drawn at screen resolution: peak / mean, or off (every bin)
    view: str = "rtl+esp+sx"           # spectra side by side: rtl, esp (2.4 GHz), sx (T3-S3 sub-GHz) joined by +

    def validate(self) -> "UISettings":
        if self.fft_size not in FFT_SIZES:
            self.fft_size = 1024
        if self.window not in WINDOWS:
            self.window = "Blackman-Harris"
        if self.colormap not in COLORMAPS:
            self.colormap = "btop"
        self.lines_per_second = min(max(float(self.lines_per_second), 1.0), 50.0)
        self.history_s = min(max(float(self.history_s), 5.0), 600.0)
        if self.detector not in DETECTORS:
            self.detector = "Peak"
        self.spectrum_fps = min(max(float(self.spectrum_fps), 1.0), 60.0)
        self.level_range_db = min(max(float(self.level_range_db), 10.0), 120.0)
        if self.spectrum_top_db <= self.spectrum_bottom_db + 5:
            self.spectrum_top_db = self.spectrum_bottom_db + 5
        if self.level_max_db <= self.level_min_db:
            self.level_max_db = self.level_min_db + 10
        if self.trace_average not in TRACE_AVERAGES:
            self.trace_average = 1
        self.grid_alpha = min(max(float(self.grid_alpha), 0.0), 1.0)
        self.trace_opacity = min(max(float(self.trace_opacity), 0.1), 1.0)
        self.waterfall_opacity = min(max(float(self.waterfall_opacity), 0.1), 1.0)
        self.trace_points = bool(self.trace_points)
        if self.downsample not in DOWNSAMPLE_MODES:
            self.downsample = "peak"
        self.view = normalize_view(self.view)
        return self


def gr_window(name: str):
    from gnuradio.fft import window

    return {"Blackman-Harris": window.blackman_harris, "Hann": window.hann, "Hamming": window.hamming,
            "Blackman": window.blackman, "Nuttall": window.nuttall, "Flat-top": window.flattop,
            "Rectangular": window.rectangular}[name]


def load(path: str | Path) -> UISettings:
    p = Path(path)
    if p.exists():
        try:
            raw = json.loads(p.read_text())
            known = {f.name for f in fields(UISettings)}
            return UISettings(**{k: v for k, v in raw.items() if k in known}).validate()
        except (OSError, ValueError, TypeError) as e:
            log.warning("ignoring %s: %s", p, e)
    return UISettings()


def save(path: str | Path, s: UISettings):
    Path(path).write_text(json.dumps(asdict(s), indent=2) + "\n")
