"""
2.4 GHz spectrum from an ESP32 running ESP-SDR (github.com/ESPARGOS/esp-sdr), over its standard
host protocol: ASCII command lines, one reply line each, CRC'd binary spectrum frames.

This is a second, independent source next to the RTL-SDR: it only feeds a spectrum and a
waterfall (no decoding). Any board that speaks the protocol works: stock ESP-SDR on an
ESP32-S3 (e.g. a LilyGO T3-S3), and later the CircuitMess Bit once it has a host mode.

How the picture is made
  * The radio captures at 80 MS/s (rate code 0) with the widest analog filter (BANDWIDTH 0,
    ~69 MHz on the S3); the middle ~60 MHz of every capture is used (tile_mhz).
  * span ≤ one tile: one continuous `SPEC 0 …` run; each frame becomes a spectrum row.
  * wider spans: retune-and-stitch: for every tile `FREQ`, then a short bounded `SPEC <ms>`,
    and the tiles are joined into one row (≈40 ms per retune on the S3: ~5 rows/s at 4 tiles).
  * Frames carry per-bin power codes, 20·log10(|X|²) in the chip's Q15 FFT domain (dB = code/2).
    Levels are shown as relative dB: the gain is the PHY's AGC or a table index, not calibrated.
  * The S3's IQ is spectrally mirrored (RF = LO − f), and its on-chip FFT does not undo that,
    so the bins are reversed (mirror: null = auto, on for S3 firmware). The LO/DC spike at the
    centre bin is bridged (dc_bins either side).

Run `python -m meshsdr.espsdr PORT` to probe a board (INFO, CAPS, SPECINFO? and one spectrum).
"""

from __future__ import annotations

import errno
import json
import logging
import math
import threading
import time
import zlib
from dataclasses import dataclass, field

import numpy as np

from .bands import Band

log = logging.getLogger(__name__)

ESPRESSIF_VID = 0x303A
RATES_HZ = {0: 80e6, 1: 40e6, 2: 20e6, 3: 10e6, 4: 8e6, 5: 4e6, 6: 16e6, 7: 32e6, 8: 32e6 / 3, 9: 6.4e6}
TUNE_MIN_MHZ, TUNE_MAX_MHZ = 1850, 2750      # where the S3 receives at all (measured on the Bit)
_POWER_LUT = np.power(10.0, np.arange(256) / 20.0).astype(np.float64)   # code → linear power (|X|²)


# ---------------------------------------------------------------------------- 2.4 GHz overlays

# EU harmonised allocations, typed in from memory (the list the Bit draws): NOT checked
# against Croatia / HAKOM or any national table. kind → colour.
BAND_PLAN_24 = [
    (1805, 1880, "B3 DL", "dl"), (1880, 1900, "DECT", "dect"), (1900, 1920, "B33", "tdd"),
    (1920, 1980, "B1 UL", "ul"), (1980, 2010, "MSS", "sat"), (2010, 2025, "B34", "tdd"),
    (2110, 2170, "B1 DL", "dl"), (2170, 2200, "MSS", "sat"), (2300, 2400, "B40", "tdd"),
    (2400, 2483.5, "ISM", "ism"), (2483.5, 2500, "MSS", "sat"), (2500, 2570, "B7 UL", "ul"),
    (2570, 2620, "B38", "tdd"), (2620, 2690, "B7 DL", "dl"), (2700, 2900, "RADAR", "radar"),
]
BAND_KIND_RGB = {"dl": (20, 70, 150), "ul": (0, 110, 100), "tdd": (100, 40, 130), "dect": (170, 90, 0),
                 "sat": (80, 80, 80), "ism": (30, 100, 30), "radar": (140, 20, 20),
                 "ble": (90, 150, 255)}
BAND_KIND_NAME = {"dl": "LTE downlink (FDD)", "ul": "LTE uplink (FDD)", "tdd": "LTE TDD", "dect": "DECT",
                  "sat": "mobile satellite service", "ism": "ISM (Wi-Fi, Bluetooth, 802.15.4, …)",
                  "radar": "radar"}
# resistor colour code, as on the Bit: Wi-Fi channel n is coloured by its digit(s)
RESISTOR_RGB = [(0, 0, 0), (139, 69, 19), (220, 30, 30), (255, 140, 0), (240, 220, 0),
                (0, 170, 60), (40, 90, 230), (150, 60, 200), (128, 128, 128), (235, 235, 235)]
BLE_ADV = {37: 2402.0, 38: 2426.0, 39: 2480.0}


def wifi_channel_mhz(ch: int) -> float:
    return 2484.0 if ch == 14 else 2407.0 + 5 * ch


@dataclass
class OverlayBand(Band):
    """A Band with its own colour (Band.color comes from the protocol)."""
    rgb: tuple = (200, 200, 200)
    kind: str = ""

    @property
    def color(self) -> tuple[int, int, int]:
        return self.rgb


ESP_RX = "esp-sdr"          # the one pseudo "receiver" every overlay belongs to (always active)


def band_plan() -> list[OverlayBand]:
    return [OverlayBand("esp24", lo * 1e6, hi * 1e6, name,
                        f"{BAND_KIND_NAME[kind]} — EU harmonised plan from memory, not verified "
                        "against the national (HAKOM) table", [ESP_RX], rgb=BAND_KIND_RGB[kind], kind=kind)
            for lo, hi, name, kind in BAND_PLAN_24]


def wifi_channels() -> list[OverlayBand]:
    """Wi-Fi channels 1-14 as 5 MHz slots at their centres (they don't overlap, as on the Bit);
    a 20 MHz channel really spans ±10 MHz."""
    out = []
    for ch in range(1, 15):
        fc = wifi_channel_mhz(ch)
        rgb = RESISTOR_RGB[ch % 10]          # 10-14: the units digit (the Bit splits the slot in two)
        out.append(OverlayBand("esp24", (fc - 2.5) * 1e6, (fc + 2.5) * 1e6, str(ch),
                               f"Wi-Fi channel {ch}: {fc:g} MHz (20 MHz wide: {fc - 10:g}–{fc + 10:g})",
                               [ESP_RX], rgb=rgb, kind="wifi"))
    return out


def ble_adv_channels() -> list[OverlayBand]:
    return [OverlayBand("esp24", (f - 1) * 1e6, (f + 1) * 1e6, str(ch),
                        f"Bluetooth LE advertising channel {ch}: {f:g} MHz", [ESP_RX], rgb=BAND_KIND_RGB["ble"],
                        kind="ble")
            for ch, f in BLE_ADV.items()]


# ---------------------------------------------------------------------------- sub-GHz (SX1262)

SX_RXBW_KHZ = [4.8, 5.8, 7.3, 9.7, 11.7, 14.6, 19.5, 23.4, 29.3, 39.0, 46.9, 58.6, 78.2, 93.8, 117.3,
               156.2, 187.2, 234.3, 312.0, 373.6, 467.0]     # the SX1262's GFSK RX filters (firmware table)
SX_MIN_MHZ, SX_MAX_MHZ = 150.0, 960.0
SX_MAX_POINTS = 20001
SX_AUTO_POINTS = 128          # auto resolution: about this many points per sweep (fast sweeps)

# Sub-GHz allocations, typed in from memory like BAND_PLAN_24: NOT checked against the national table.
SUBGHZ_PLAN = [
    (169.4, 169.8125, "169 SRD", "srd"), (433.05, 434.79, "ISM 433", "ism"), (446.0, 446.2, "PMR446", "dect"),
    (791, 821, "B20 DL", "dl"), (832, 862, "B20 UL", "ul"), (863, 870, "SRD 868", "ism"),
    (880, 915, "B8 UL (GSM)", "ul"), (925, 960, "B8 DL (GSM)", "dl"),
]
BAND_KIND_NAME.update({"srd": "short-range devices"})
BAND_KIND_RGB.update({"srd": (30, 100, 30), "sub": (120, 120, 140)})


def subghz_bands() -> list[OverlayBand]:
    """Sub-GHz plan (row 0) and the EU868 SRD sub-bands of ERC Rec. 70-03 (row 1, kind "sub")."""
    from .bands import EU868_SUBBANDS

    plan = [OverlayBand("sxsub", lo * 1e6, hi * 1e6, name,
                        f"{BAND_KIND_NAME[kind]} — allocation from memory, not verified against the national "
                        "(HAKOM) table", [ESP_RX], rgb=BAND_KIND_RGB[kind], kind=kind)
            for lo, hi, name, kind in SUBGHZ_PLAN]
    subs = [OverlayBand("sxsub", lo * 1e6, hi * 1e6, lbl, f"EU868 sub-band {lbl} (ERC Rec. 70-03)", [ESP_RX],
                        rgb=BAND_KIND_RGB["sub"], kind="sub") for lo, hi, lbl in EU868_SUBBANDS]
    return plan + subs


@dataclass
class SxGeometry:
    """One SX1262 RSSI sweep: n points from f0 in steps of step_hz, each through an rbw_khz filter."""
    f0_hz: int
    step_hz: int
    n: int
    rbw_khz: float

    @property
    def bins(self) -> int:
        return self.n

    @property
    def f1_hz(self) -> int:
        return self.f0_hz + (self.n - 1) * self.step_hz

    @property
    def span_hz(self) -> float:
        return float(self.n * self.step_hz)

    @property
    def center_hz(self) -> float:
        return float(self.f0_hz + (self.n // 2) * self.step_hz)     # = axis[n // 2], as the views expect

    @property
    def bin_hz(self) -> float:
        return float(self.step_hz)

    def axis_hz(self) -> np.ndarray:
        return self.f0_hz + np.arange(self.n, dtype=np.float64) * self.step_hz


def sx_plan(center_mhz: float, span_mhz: float, rbw_khz: float = 0.0) -> SxGeometry:
    """Points and RX filter for a sweep. rbw 0 = auto: the narrowest filter that covers
    span/SX_AUTO_POINTS (a filter per point, no gaps); otherwise the step is the filter width."""
    f0 = max(SX_MIN_MHZ, center_mhz - span_mhz / 2)
    f1 = min(SX_MAX_MHZ, center_mhz + span_mhz / 2)
    if f1 - f0 < 0.1:
        f0, f1 = max(SX_MIN_MHZ, f1 - 0.1), min(SX_MAX_MHZ, f0 + 0.1)
    span_khz = (f1 - f0) * 1000
    if rbw_khz:
        rbw = min(SX_RXBW_KHZ, key=lambda b: abs(b - rbw_khz))
        step_khz = rbw
    else:
        want = span_khz / SX_AUTO_POINTS
        rbw = next((b for b in SX_RXBW_KHZ if b >= want), SX_RXBW_KHZ[-1])
        step_khz = min(max(rbw, want), 2 * SX_RXBW_KHZ[-1])   # wide spans: at most half the band unheard
    step = max(1000, int(step_khz * 1000))
    n = int(span_khz * 1000 // step) + 1
    if n > SX_MAX_POINTS:
        step = int(math.ceil(span_khz * 1000 / (SX_MAX_POINTS - 1)))
        n = int(span_khz * 1000 // step) + 1
    return SxGeometry(int(round(f0 * 1e6)), step, n, rbw)


# ---------------------------------------------------------------------------- protocol helpers

class ProtocolError(RuntimeError):
    """The board answered something unexpected; the connection is reset."""


@dataclass
class Profile:
    sample_rate_hz: float
    rate_code: int
    bins: int
    stride: int = 1
    units: int = 1
    continuous: bool = True


@dataclass
class EspSdrConfig:
    port: str = ""                 # serial device (/dev/serial/by-id/… is stable); "auto" probes
                                   # every Espressif native-USB port; "" = no 2.4 GHz source
    center_mhz: float = 2442.0
    span_mhz: float = 120.0        # rounded up to whole tiles
    rate_code: int = 0             # 0 = 80 MS/s (see RATES_HZ); must be in the board's SPECINFO? profiles
    fft_bins: int = 1024
    tile_mhz: float = 0.0          # used part of each capture; 0 = 3/4 of the sample rate (60 MHz at 80 MS/s)
    bandwidth_mhz: float = 0.0     # analog filter: 0 = widest (S3 ~69 MHz)
    gain: str | int = "auto"       # "auto" = hardware AGC, or a PHY gain-table index (not dB)
    detector: str = "peak"         # on-chip: peak (max-hold) or mean over the FFTs of a frame
    tile_ms: int = 25              # SPEC run per tile when stitching
    mirror: bool | None = None     # reverse the bins (RF = LO − f); None = auto (S3: yes)
    dc_bins: int = 2               # bins either side of the LO bridged over
    burst_samples: int = 8192      # CAP16 burst length (firmware without SPEC, e.g. the Bit's host mode)
    burst_captures: int = 0        # bursts per tile, max-held (Wi-Fi/BLE are bursty); 0 = auto: 1 on
                                   # fast-tune firmware (retunes are cheap: same captures/s, finer rows), else 4
    fasttune_mhz: float = 1000.0   # the Bit's FASTTUNE: no RX recalibration while the LO stays this close;
                                   # 0 = never send it (stock behaviour)
    baud: int = 2_000_000          # ignored on native USB
    # SX1262 sub-GHz RSSI sweeps (the LilyGO T3-S3's LoRa radio, T3_UI firmware); shares the port
    sx_enabled: bool | None = None # None = when the firmware has it (CAPS SX1262 / SX STATUS?)
    sx_center_mhz: float = 868.0
    sx_span_mhz: float = 10.0
    sx_rbw_khz: float = 0.0        # 0 = auto (~128 points per sweep); else one of SX_RXBW_KHZ = the step


def short_port(port: str) -> str:
    """ttyACM1, or a by-id path's serial number (the ESP32's MAC), for status lines."""
    import os

    base = os.path.basename(port or "")
    if "_debug_unit_" in base:
        return base.split("_debug_unit_", 1)[1].removesuffix("-if00")
    return base


def list_espressif_ports() -> list[str]:
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    return [p.device for p in list_ports.comports() if p.vid == ESPRESSIF_VID]


class Link:
    """One serial connection to ESP-SDR firmware (blocking; used from one thread)."""

    def __init__(self, port: str, baud: int = 2_000_000):
        import serial

        # Opening must not reset the board. Linux raises DTR and RTS on open, then pyserial applies
        # DTR before RTS: clearing DTR first passes through RTS=1/DTR=0, which the ESP32-S3's USB
        # Serial/JTAG takes as a chip reset (seen on a T3-S3: "rst:0x15 (USB_UART_CHIP_RESET)" at
        # every open), and a reset released while DTR=1 boots the ROM downloader. So clear RTS
        # first (DTR=1/RTS=0 is harmless), then DTR.
        s = serial.Serial(port=None, baudrate=baud, timeout=2.0)
        s.dtr = True
        s.rts = False
        s.port = port
        s.open()
        try:
            s.dtr = False
        except OSError as e:          # a pty (the simulator) has no modem lines, as pyserial's open() allows
            if e.errno not in (errno.EINVAL, errno.ENOTTY):
                raise
        self.ser = s
        self.port = port

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    def exact(self, n: int) -> bytes:
        data = bytearray()
        while len(data) < n:
            chunk = self.ser.read(n - len(data))
            if not chunk:
                raise TimeoutError(f"short read from {self.port}: {len(data)}/{n} bytes")
            data += chunk
        return bytes(data)

    def line(self) -> str:
        raw = self.ser.readline()
        if not raw.endswith(b"\n"):
            raise TimeoutError(f"no reply from {self.port}")
        return raw.decode("ascii", "replace").strip()

    def command(self, text: str) -> str:
        self.ser.write((text + "\n").encode("ascii"))
        return self.line()

    def sync(self, timeout: float = 6.0):
        """Discard everything up to an echoed nonce (boot logs, a SPEC still streaming, stray
        replies). The first byte also stops a running SPEC; RELEASE frees an old lease."""
        deadline = time.monotonic() + timeout
        old = self.ser.timeout
        self.ser.timeout = 0.2
        try:
            while time.monotonic() < deadline:
                marker = f"SYNC {time.monotonic_ns()}".encode()
                self.ser.write(b"\nRELEASE\n" + marker + b"\n")
                end = time.monotonic() + 1.0
                while time.monotonic() < end:
                    if self.ser.readline().strip() == marker:
                        return
            raise TimeoutError(f"{self.port}: no SYNC echo (not ESP-SDR host-protocol firmware?)")
        finally:
            self.ser.timeout = old

    def identify(self) -> dict:
        info = self.command("INFO")
        if info.startswith("ERR") or not info:
            raise ProtocolError(f"INFO: {info!r}")
        caps = self.command("CAPS")
        caps = caps.split()[1:] if caps.startswith("CAPS") else []
        version = self.command("VERSION?")
        transport = self.command("TRANSPORT?")
        specinfo = None
        if "SPECCAPS" in caps:
            r = self.command("SPECINFO?")
            if r.startswith("SPECINFO "):
                specinfo = json.loads(r[9:])
        return {"info": info, "family": info.split()[0], "caps": caps, "transport": transport,
                "version": version[8:] if version.startswith("VERSION ") else version, "specinfo": specinfo}


def pick_profile(specinfo: dict | None, rate_code: int, bins: int) -> Profile:
    """The SPECINFO? profile for this rate and FFT size, else the nearest one offered."""
    if not specinfo:      # S3 firmware from before SPECCAPS: its fixed compatibility profiles
        return Profile(RATES_HZ.get(rate_code, 80e6), rate_code, bins)
    top = bool(specinfo.get("continuous", False))
    profs = [Profile(p[0], p[1], p[2], p[3], p[4], bool(p[5]) if len(p) > 5 else top)
             for p in specinfo.get("profiles", [])]
    if not profs:
        raise ProtocolError("SPECINFO? lists no spectrum profiles over this transport")
    for p in profs:
        if p.rate_code == rate_code and p.bins == bins:
            return p
    return min(profs, key=lambda p: (p.rate_code != rate_code, abs(math.log2(p.bins / bins)), -p.sample_rate_hz))


@dataclass
class Geometry:
    """What one output row covers: `tiles` captures of `tile_bins` used bins each."""
    center_hz: float
    tile_hz: float
    tiles: int
    tile_bins: int
    profile: Profile
    los_mhz: list[int] = field(default_factory=list)

    @property
    def bins(self) -> int:
        return self.tiles * self.tile_bins

    @property
    def span_hz(self) -> float:
        return self.tiles * self.tile_hz

    @property
    def bin_hz(self) -> float:
        return self.profile.sample_rate_hz / self.profile.bins

    def axis_hz(self) -> np.ndarray:
        n = self.bins
        return self.center_hz + (np.arange(n) - n / 2) * self.bin_hz


def plan(center_mhz: float, span_mhz: float, profile: Profile, tile_mhz: float = 0.0) -> Geometry:
    """Tiles of whole-MHz LOs (FREQ takes whole MHz) covering at least span_mhz around center_mhz."""
    fs_mhz = profile.sample_rate_hz / 1e6
    bin_mhz = fs_mhz / profile.bins
    tile = tile_mhz or 0.75 * fs_mhz
    tile = min(tile, fs_mhz)
    # whole MHz and a whole number of bins, so tiles join without gaps or overlap
    tile = max(1, math.floor(tile))
    while tile > 1 and abs(tile / bin_mhz - round(tile / bin_mhz)) > 1e-6:
        tile -= 1
    tiles = max(1, math.ceil(span_mhz / tile - 1e-9))
    span = tiles * tile
    first = round(center_mhz - span / 2 + tile / 2)
    los = [first + i * tile for i in range(tiles)]
    center = first - tile / 2 + span / 2
    return Geometry(center * 1e6, tile * 1e6, tiles, int(round(tile / bin_mhz)), profile, los)


def frame_to_tile(codes: np.ndarray, mirror: bool, dc_bins: int, tile_bins: int) -> np.ndarray:
    """Power codes (natural FFT order) → linear power of the used bins, ascending RF."""
    p = _POWER_LUT[codes]
    n = len(p)
    p = np.fft.fftshift(p)                    # index n/2 = LO
    if mirror:
        p = np.roll(p[::-1], 1)               # RF = LO − f; keeps the LO at n/2
    if dc_bins > 0:
        c = n // 2
        a, b = c - dc_bins - 1, c + dc_bins + 1
        if a >= 0 and b < n:
            p[a + 1:b] = 0.5 * (p[a] + p[b])
    lo = n // 2 - tile_bins // 2
    return p[lo:lo + tile_bins]


# ---------------------------------------------------------------------------- the source

class Accumulating:
    """Spectrum rows → per-consumer peak/mean since that consumer's last take (as MonitorCore)."""

    def _acc_init(self):
        self._spec_acc: dict[str, list] = {}
        self._lock = threading.Lock()
        self.rows = 0                     # rows produced
        self.row_rate = 0.0               # rows/s
        self._rate_t, self._rate_n = time.monotonic(), 0

    def _reset_acc(self):
        for acc in self._spec_acc.values():
            acc[:] = [None, None, 0]

    def to_db(self, power: np.ndarray) -> np.ndarray:
        return 10 * np.log10(power + 1e-20)

    def take_spectrum(self, consumer: str, detector: str = "peak") -> np.ndarray | None:
        with self._lock:
            acc = self._spec_acc.setdefault(consumer, [None, None, 0])
            if acc[0] is None or acc[2] == 0:
                return None
            mx, sm, n = acc
            acc[:] = [None, None, 0]
        return self.to_db(mx if detector == "peak" else sm / n)

    def release_spectrum(self, *consumers: str):
        with self._lock:
            for c in consumers:
                self._spec_acc.pop(c, None)

    def _publish(self, power: np.ndarray):
        with self._lock:
            for acc in self._spec_acc.values():
                if acc[0] is None or len(acc[0]) != len(power):
                    acc[:] = [power.copy(), power.copy(), 1]
                else:
                    np.maximum(acc[0], power, out=acc[0])
                    acc[1] += power
                    acc[2] += 1
        self.rows += 1
        self._rate(time.monotonic())

    def _publish_batch(self, mx: np.ndarray, sm: np.ndarray, n: int):
        """n rows merged by the reader process: their peak and their sum."""
        with self._lock:
            for acc in self._spec_acc.values():
                if acc[0] is None or len(acc[0]) != len(mx):
                    acc[:] = [mx.copy(), sm.copy(), n]
                else:
                    np.maximum(acc[0], mx, out=acc[0])
                    acc[1] += sm
                    acc[2] += n
        self.rows += n
        self._rate(time.monotonic())

    def _rate(self, now: float):
        if now - self._rate_t >= 1.0:
            self.row_rate = (self.rows - self._rate_n) / (now - self._rate_t)
            self._rate_t, self._rate_n = now, self.rows



class EspSdrEngine(Accumulating):
    """
    The reader itself (a thread), with the spectrum API of MonitorCore (take_spectrum /
    release_spectrum / freq_axis_hz / center_hz / fft_size / bands / active). The UIs use
    EspSdrSource, which runs this in a child process.
    """

    name = "2.4 GHz"
    # what the views need to know about this stream (SxSweepView has its own)
    title = "2.4 GHz — ESP-SDR (dB rel., uncalibrated)"
    unit = "dB (rel.)"
    y_range = (20.0, 110.0)
    levels = (30.0, 70.0)
    tune_range_mhz = (TUNE_MIN_MHZ, TUNE_MAX_MHZ)
    center_decimals = 0
    spans_mhz = [60, 120, 180, 240, 300, 420, 600, 900]
    presets = {"ISM": (2442.0, 120.0), "1.85–2.75 GHz": (2300.0, 900.0)}
    rbw_choices = None
    overlay_rows = {"wifi": 1, "ble": 2}
    overlay_regions = {"ism"}
    overlay_lines = {"ble"}

    def __init__(self, cfg: EspSdrConfig):
        self.cfg = cfg
        self.mirror = cfg.mirror
        self.state = "starting"            # connecting · running · error · stopped
        self.error = ""
        self.ident: dict = {}
        self.port = ""
        self.ffts = 0
        self.drops = 0
        self.geometry_version = 0
        self._want = (float(cfg.center_mhz), float(cfg.span_mhz))
        self._want_version = 1
        self._have_version = 0
        self._geo: Geometry | None = None
        self._row = np.ones(1)
        self.mode = ""                     # spec (on-chip FFT) or burst (CAP16 + FFT here)
        self.fasttune = False              # the Bit's FASTTUNE / FREQCAP are there
        self._tuned = None
        self._acc_init()
        # SX1262 sweeps on the same port (T3-S3); roles = which streams get port time
        self.sx_ok: bool | None = None      # None until connected: does the firmware have SX commands
        self.sx_ready = False               # SX INIT done in this connection
        self.sx_info = ""
        self.sx_error = ""
        self.sx_sweep_ms = 0.0
        self.sx_geometry_version = 0
        self._sx_want = (float(cfg.sx_center_mhz), float(cfg.sx_span_mhz), float(cfg.sx_rbw_khz))
        self._sx_want_version = 1
        self._sx_have = 0
        self._sx_geo: SxGeometry | None = None
        self.roles = {"24": True, "sx": False, "rx": False}
        self._roles_version = 0
        self._seen = (1, 0, 1)
        # SX1262 packet reception (SX LORA / SX FSK + SX RX): exclusive while on (roles["rx"])
        self._rx_line = ""                  # "SX LORA f=… sf=…" or "SX FSK …"; "" = off
        self._rx_version = 0
        self.sx_rx_label = ""
        self.sx_rx_state = "off"
        self.sx_rx_packets = 0
        self._stop = threading.Event()
        self._link: Link | None = None
        self._thread = threading.Thread(target=self._run, name="esp-sdr", daemon=True)
        self.bands: list[Band] = band_plan() + wifi_channels() + ble_adv_channels()
        self.active = {ESP_RX}

    # ---- the spectrum API (as MonitorCore)

    @property
    def center_hz(self) -> float:
        g = self._geo
        return g.center_hz if g else self._want[0] * 1e6

    @property
    def fft_size(self) -> int:
        g = self._geo
        return g.bins if g else 1

    @property
    def sample_rate(self) -> float:
        """Hz covered by a row (span), so sample_rate / fft_size is the bin width, as for the RTL."""
        g = self._geo
        return g.span_hz if g else self._want[1] * 1e6

    @property
    def geometry(self) -> Geometry | None:
        return self._geo

    @property
    def freq_axis_hz(self) -> np.ndarray:
        g = self._geo
        if g is None:
            c, s = self._want
            return np.linspace((c - s / 2) * 1e6, (c + s / 2) * 1e6, 2, endpoint=False)
        return g.axis_hz()

    @property
    def tunable(self) -> bool:
        return True

    def set_center(self, hz: float):
        mhz = hz / 1e6
        if not TUNE_MIN_MHZ - 100 <= mhz <= TUNE_MAX_MHZ + 100:
            raise ValueError(f"{mhz:.0f} MHz is outside what the ESP32 receives (~{TUNE_MIN_MHZ}–{TUNE_MAX_MHZ} MHz)")
        self._request(mhz, self._want[1])

    def set_span(self, mhz: float):
        if not 1 <= mhz <= 1000:
            raise ValueError("span must be 1–1000 MHz")
        self._request(self._want[0], mhz)

    @property
    def span_mhz(self) -> float:
        return self._want[1]

    def _request(self, center_mhz: float, span_mhz: float):
        with self._lock:
            self._want = (center_mhz, span_mhz)
            self._want_version += 1

    def _request_sx(self, center_mhz: float, span_mhz: float, rbw_khz: float):
        with self._lock:
            self._sx_want = (center_mhz, span_mhz, rbw_khz)
            self._sx_want_version += 1

    def set_roles(self, roles: dict):
        """Which streams to run: {"24": 2.4 GHz spectrum, "sx": SX1262 sweeps}. Hidden views get
        no port time, so the shown ones run faster."""
        with self._lock:
            new = {**self.roles, **{k: bool(v) for k, v in roles.items()}}
            if new != self.roles:
                self.roles = new
                self._roles_version += 1

    def set_rx(self, line: str, label: str = ""):
        """Receive packets with this SX1262 configuration line ("" = stop receiving)."""
        with self._lock:
            self._rx_line, self.sx_rx_label = line, label
            self._rx_version += 1
            new = {**self.roles, "rx": bool(line)}
            if new != self.roles:
                self.roles = new
                self._roles_version += 1

    def _on_sxpkt(self, pkt: dict):
        """One received packet (the reader process sends these to the UI process)."""

    def _changed(self) -> bool:
        return (self._want_version, self._roles_version, self._sx_want_version) != self._seen

    def status_text(self) -> str:
        g = self._geo
        if self.state == "running" and self.roles.get("rx") and self._rx_line and self.sx_ok:
            return f"2.4 GHz: paused — the SX1262 is receiving {self.sx_rx_label}"
        if self.state == "running" and g and not self.roles.get("24", True):
            return "2.4 GHz: paused (view hidden)"
        if self.state == "running" and g:
            fam = self.ident.get("family", "?")
            return (f"{fam} {self.mode}{' fast-tune' if self.fasttune else ''} on {short_port(self.port)}  {g.center_hz / 1e6:.0f} MHz ±{g.span_hz / 2e6:g}  "
                    f"{g.tiles} tile{'s' if g.tiles > 1 else ''} × {g.tile_hz / 1e6:g} MHz  "
                    f"{g.profile.sample_rate_hz / 1e6:g} MS/s  {g.bin_hz / 1e3:.0f} kHz/bin  "
                    f"{self.row_rate:.1f} rows/s  dB rel.")
        if self.state == "error":
            return f"2.4 GHz: {self.error}"
        return f"2.4 GHz: {self.state} {self.port or self.cfg.port}"

    def _publish_sx(self, power: np.ndarray):
        """An SX1262 sweep (linear mW per point); the reader process sends these to the UI."""

    # ---- lifecycle

    def start(self) -> "EspSdrSource":
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        link = self._link
        if link is not None:
            try:
                link.ser.write(b"\n")      # ends a running SPEC at once
            except Exception:
                pass
        self._thread.join(timeout=4)
        self.state = "stopped"

    def _run(self):
        backoff = 1.0
        while not self._stop.is_set():
            try:
                self._session()
                backoff = 1.0
            except Exception as e:          # serial errors, timeouts, bad frames: reconnect
                if self._stop.is_set():
                    break
                self.state, self.error = "error", str(e) or type(e).__name__
                log.warning("ESP-SDR: %s (reconnecting in %.0f s)", self.error, backoff)
            finally:
                if self._link is not None:
                    if self._stop.is_set():     # leave the board idle and free for others
                        try:
                            self._link.sync(timeout=2.0)
                            self._link.command("RELEASE")
                        except Exception:
                            pass
                    self._link.close()
                    self._link = None
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 10.0)

    def _open(self) -> Link:
        self.state = "connecting"
        ports = list_espressif_ports() if self.cfg.port == "auto" else [self.cfg.port]
        if not ports:
            raise ProtocolError("no Espressif USB serial port found")
        errors = []
        for port in ports:
            self.port = port
            try:
                link = Link(port, self.cfg.baud)
            except Exception as e:
                errors.append(f"{port}: {e}")
                continue
            try:
                link.sync(timeout=6.0 if len(ports) == 1 else 2.5)
                self.ident = link.identify()
                return link
            except Exception as e:
                link.close()
                errors.append(f"{port}: {e}")
        raise ProtocolError("; ".join(errors))

    def _session(self):
        link = self._link = self._open()
        self._tuned = None
        ident = self.ident
        if self.mirror is None:
            self.mirror = ident["family"].upper().startswith("S3")
        # SPEC (on-chip FFT, continuous capture) when the firmware has it; otherwise CAP16 bursts
        # with the FFT done here (the Bit's host mode: its SPEC ring would overlap its BLE memory)
        self.mode = "spec" if "SPEC" in ident["caps"] or not ident["caps"] else "burst"
        transport = ident["transport"].split()[1] if ident["transport"].startswith("TRANSPORT ") else None
        si = ident["specinfo"]
        if si and transport and transport not in si.get("transports", [transport]):
            raise ProtocolError(f"spectra are not offered over {transport}; use {si['transports']}")
        if self.mode == "spec":
            prof = pick_profile(si, self.cfg.rate_code, self.cfg.fft_bins)
        else:
            prof = Profile(RATES_HZ.get(self.cfg.rate_code, 80e6), self.cfg.rate_code, self.cfg.fft_bins)
            parts = ident["info"].split()
            most = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 8192
            self._burst_len = max(prof.bins, min(self.cfg.burst_samples, most) // prof.bins * prof.bins)
            self._window = np.hanning(prof.bins).astype(np.float32)
        log.info("ESP-SDR %s on %s: %s, profile %s", ident["info"], self.port, ident["transport"], prof)
        bw = self.cfg.bandwidth_mhz
        if bw == 0 and prof.sample_rate_hz < 60e6:
            bw = min(69, max(13, prof.sample_rate_hz / 1e6 * 0.8))   # keep aliases out of narrower captures
        r = link.command(f"BANDWIDTH {bw:g}")
        if r.startswith("ERR"):
            log.warning("ESP-SDR BANDWIDTH %g: %s", bw, r)
        g = str(self.cfg.gain).lower()
        r = link.command("GAIN HARDWARE" if g == "auto" else f"GAIN MANUAL {int(float(g))}")
        if r.startswith("ERR"):
            log.warning("ESP-SDR gain: %s", r)
        self.fasttune = False
        if self.mode == "burst":
            # The Bit's host mode (bit-spectrum 9fd7f19+): FASTTUNE keeps the RX DC/gain calibration
            # while the LO stays within 1000 MHz (a recalibration is 15-20 ms of a ~22 ms retune), and
            # FREQCAP tunes and captures in one round trip. Not in CAPS: an OK here means both are
            # there; other firmware answers "ERR command".
            self.fasttune = link.command(f"FASTTUNE {self.cfg.fasttune_mhz:g}").startswith("OK") \
                if self.cfg.fasttune_mhz else False
        self._detect_sx(link)
        self.state, self.error = "running", ""
        while not self._stop.is_set():
            with self._lock:
                want, version = self._want, self._want_version
                roles = dict(self.roles)
                self._seen = (self._want_version, self._roles_version, self._sx_want_version)
            if version != self._have_version or self._geo is None:
                geo = plan(want[0], want[1], prof, self.cfg.tile_mhz)
                with self._lock:
                    self._geo = geo
                    self._row = np.full(geo.bins, 1.0)
                    self._reset_acc()
                    self.geometry_version += 1
                self._have_version = version
            geo = self._geo
            if roles.get("rx") and self._rx_line and self.sx_ok:
                self._sx_rx(link)                    # the radio and the port are the receiver's
                continue
            do24, dosx = roles.get("24", True), bool(roles.get("sx")) and bool(self.sx_ok)
            if do24 and not dosx and geo.tiles == 1 and self.mode == "spec":
                self._continuous(link, geo)          # the port is all the 2.4 GHz view's
                continue
            if do24:
                for i, lo in enumerate(geo.los_mhz):
                    if self._stop.is_set() or self._want_version != self._have_version:
                        break
                    retune = geo.tiles > 1 or self._tuned != lo
                    if self.mode == "spec":
                        tile = self._spec_run(link, geo, lo, self.cfg.tile_ms, retune=retune)
                    else:
                        caps = self.cfg.burst_captures or (1 if self.fasttune else 4)
                        tile = self._burst_tile(link, geo, lo, caps, retune=retune)
                    if tile is not None:
                        self._row[i * geo.tile_bins:(i + 1) * geo.tile_bins] = tile
                else:
                    self._publish(self._row)
            if dosx:
                self._sx_sweep(link)
            if not do24 and not dosx:
                self._stop.wait(0.1)

    # ---- SX1262 (sub-GHz RSSI sweeps)

    def _detect_sx(self, link: Link):
        """CAPS SX1262, else SX STATUS? (no side effects; INIT would reset the radio). Firmware
        without SX answers ERR (stock ESP-SDR, the Bit's host mode)."""
        self.sx_ready = False
        if self.cfg.sx_enabled is False:
            self.sx_ok, self.sx_info = False, "off (esp_sdr.sx_enabled)"
            return
        if "SX1262" in self.ident.get("caps", []):
            self.sx_ok, self.sx_info = True, "CAPS SX1262"
            return
        r = link.command("SX STATUS?")
        self.sx_ok = r.startswith("SX STATUS")
        self.sx_info = r[:120] if self.sx_ok else f"no SX1262 commands ({r[:40]})"

    def _sx_init(self, link: Link) -> bool:
        if self.sx_ready:
            return True
        r = link.command("SX INIT")
        if not r.startswith("SX OK"):
            self.sx_error = f"SX INIT: {r}"
            self._stop.wait(1.0)          # keep the other views going; retry later
            return False
        self.sx_ready, self.sx_info, self.sx_error = True, r, ""
        return True

    def _sx_rx(self, link: Link):
        """Configure the SX1262, then SX RX 0 until something changes: one byte stops it, the
        firmware answers SXEND. Packets: SXPKT <len> <rssi> <snr> <crc_ok> <hex>."""
        with self._lock:
            line, version, roles_v = self._rx_line, self._rx_version, self._roles_version
        if not self._sx_init(link):
            return
        r = link.command(line)
        if not r.startswith("OK"):
            self.sx_rx_state = f"refused: {r[:60]}"
            self._stop.wait(1.0)
            return
        r = link.command("SX RX 0")
        if not r.startswith("OK"):
            self.sx_rx_state = f"SX RX refused: {r[:60]}"
            self._stop.wait(1.0)
            return
        self.sx_rx_state = "receiving"
        buf, stop_at = b"", None
        while True:
            buf += link.ser.readline()             # times out quietly when nothing comes
            if buf.endswith(b"\n"):
                text, buf = buf.decode("ascii", "replace").strip(), b""
                if text.startswith("SXPKT"):
                    f = text.split()
                    try:
                        pkt = {"len": int(f[1]), "rssi": float(f[2]), "snr": float(f[3]), "crc_ok": f[4] == "1",
                               "hex": f[5] if len(f) > 5 else "", "t": time.time()}
                    except (IndexError, ValueError):
                        log.warning("bad SXPKT line: %r", text)
                    else:
                        self.sx_rx_packets += 1
                        self._on_sxpkt(pkt)
                elif text.startswith("SXEND"):
                    break
                elif text:
                    log.debug("SX RX: %s", text)
            if stop_at is None and (self._stop.is_set() or self._rx_version != version
                                    or self._roles_version != roles_v):
                link.ser.write(b"x")               # one byte ends SX RX; SXEND follows
                stop_at = time.monotonic() + 3.0
            if stop_at is not None and time.monotonic() > stop_at:
                raise ProtocolError("no SXEND after stopping SX RX")
        self.sx_rx_state = "off"

    def _sx_sweep(self, link: Link):
        with self._lock:
            want, version = self._sx_want, self._sx_want_version
        if version != self._sx_have or self._sx_geo is None:
            self._sx_geo = sx_plan(*want)
            self.sx_geometry_version += 1
            self._sx_have = version
        if not self._sx_init(link):
            return
        g = self._sx_geo
        r = link.command(f"SX SCAN {g.f0_hz} {g.f1_hz} {g.step_hz} {g.rbw_khz:g}").split()
        if not r or r[0] != "SXSCAN" or len(r) < 6:
            self.sx_error = " ".join(r)[:80] or "no reply to SX SCAN"
            if r and r[0] == "ERR" and "not_ready" in " ".join(r):
                self.sx_ready = False
            self._stop.wait(0.5)
            return
        n, crc, us = int(r[1]), int(r[4], 16), int(r[5])
        raw = link.exact(n)
        if zlib.crc32(raw) != crc:
            raise ProtocolError("SXSCAN CRC mismatch")
        self.sx_sweep_ms, self.sx_error = us / 1000, ""
        if n != g.n:
            log.warning("SXSCAN returned %d points, expected %d", n, g.n)
            return
        dbm = np.frombuffer(raw, np.uint8).astype(np.float64) * -0.5
        self._publish_sx(np.power(10.0, dbm / 10.0))

    def _tune(self, link: Link, lo_mhz: int):
        r = link.command(f"FREQ {lo_mhz}")
        if r.startswith("ERR"):
            raise ProtocolError(f"FREQ {lo_mhz}: {r}")
        self._tuned = lo_mhz

    def _burst_tile(self, link: Link, geo: Geometry, lo_mhz: int, captures: int, retune: bool = True):
        """CAP16 bursts at one LO, FFT'd here: peak (or mean) over every FFT of every burst."""
        p = geo.profile
        # FREQCAP (fast-tune firmware, 80 MS/s only): the retune and the first capture in one command
        freqcap = retune and self.fasttune and p.rate_code == 0
        if retune and not freqcap:
            self._tune(link, lo_mhz)
        n = p.bins
        acc, total = None, 0
        peak = self.cfg.detector == "peak"
        mirror = bool(self.cfg.mirror)      # samples arrive as (I, −Q): conjugated = un-mirrored already
        for k in range(max(1, captures)):
            cmd = f"FREQCAP {lo_mhz} {self._burst_len}" if freqcap and k == 0 \
                else f"CAP16 {self._burst_len} {p.rate_code}"
            r = link.command(cmd).split()
            if len(r) < 3 or r[0] != "DATA":
                raise ProtocolError(f"{cmd.split()[0]}: {' '.join(r)!r}")
            if freqcap and k == 0:
                self._tuned = lo_mhz
            count, crc = int(r[1]), int(r[2], 16)
            raw = link.exact(2 * count)
            if zlib.crc32(raw) != crc:
                raise ProtocolError("CAP16 CRC mismatch")
            iq = np.frombuffer(raw, np.int8).astype(np.float32).reshape(-1, 2)
            x = (iq[:, 0] - 1j * iq[:, 1]).astype(np.complex64)       # (I, −Q) → I + jQ
            segs = len(x) // n
            x = x[:segs * n].reshape(segs, n)
            x = x - x.mean(axis=1, keepdims=True)                     # per-FFT DC (LO leakage)
            # scaled like the chip's Q15 FFT (int8 ≪ 8, /N) so both paths read alike in dB
            spec = np.abs(np.fft.fft(x * self._window * 256.0, axis=1) / n) ** 2
            self.ffts += segs
            codes_pow = spec.max(axis=0) if peak else spec.mean(axis=0)
            t = self._shape_tile(codes_pow, mirror, geo.tile_bins)
            if acc is None:
                acc, total = t, 1
            elif peak:
                np.maximum(acc, t, out=acc)
            else:
                acc += t
                total += 1
        return acc if peak else acc / total

    def _shape_tile(self, p: np.ndarray, mirror: bool, tile_bins: int) -> np.ndarray:
        """Linear power in natural FFT order → used bins, ascending RF (as frame_to_tile)."""
        n = len(p)
        p = np.fft.fftshift(p)
        if mirror:
            p = np.roll(p[::-1], 1)
        d = self.cfg.dc_bins
        c = n // 2
        if d > 0 and c - d - 1 >= 0 and c + d + 1 < n:
            p[c - d:c + d + 1] = 0.5 * (p[c - d - 1] + p[c + d + 1])
        lo = c - tile_bins // 2
        return p[lo:lo + tile_bins]

    def _start_spec(self, link: Link, geo: Geometry, ms: int):
        p = geo.profile
        det = 1 if self.cfg.detector == "peak" else 0
        r = link.command(f"SPEC {ms} {p.stride} {p.units} {det} {p.rate_code} {p.bins}").split()
        if len(r) < 3 or r[0] != "SPEC" or int(r[1]) != p.bins:
            raise ProtocolError(f"SPEC start: {' '.join(r)!r}")

    def _frames(self, link: Link, n: int):
        """Yield (codes, ffts, drops) per spectrum frame until SPECEND; returns its fields."""
        while True:
            magic = link.exact(4)
            if magic == b"SPEC":
                end = (magic + link.ser.readline()).decode("ascii", "replace").split()
                if len(end) < 2 or end[0] != "SPECEND":
                    raise ProtocolError(f"bad end record {end!r}")
                if end[1] != "0":
                    log.warning("ESP-SDR SPECEND status %s: %s", end[1], " ".join(end))
                return
            if magic == b"SPS1":
                link.exact(36)
                continue
            if magic != b"SPC1":
                raise ProtocolError(f"lost framing ({magic!r})")
            body = link.exact(n + 28)
            frame = magic + body
            if zlib.crc32(frame[:-4]) != int.from_bytes(frame[-4:], "little"):
                raise ProtocolError("spectrum frame CRC mismatch")
            if 1 << frame[26] != n:
                raise ProtocolError("unexpected FFT size in frame")
            ffts = int.from_bytes(frame[20:22], "little")
            self.drops = int.from_bytes(frame[24:26], "little")
            yield np.frombuffer(frame, np.uint8, n, 28), ffts

    def _continuous(self, link: Link, geo: Geometry):
        """One open-ended SPEC at one LO; stopped by a byte when retuned or closed."""
        self._tune(link, geo.los_mhz[0])
        self._start_spec(link, geo, 0)
        stopping = False
        for codes, ffts in self._frames(link, geo.profile.bins):
            self.ffts += ffts
            self._publish(frame_to_tile(codes, self.mirror, self.cfg.dc_bins, geo.tile_bins))
            if not stopping and (self._stop.is_set() or self._changed()):
                link.ser.write(b"\n")      # any input ends the run; then SPECEND follows
                stopping = True
        link.sync()                        # swallow the reply to that stop byte

    def _spec_run(self, link: Link, geo: Geometry, lo_mhz: int, ms: int, retune: bool = True) -> np.ndarray | None:
        """A bounded SPEC at one LO: the peak (or mean) of its frames, ascending RF."""
        if retune:
            self._tune(link, lo_mhz)
        self._start_spec(link, geo, ms)
        acc, total = None, 0
        peak = self.cfg.detector == "peak"
        for codes, ffts in self._frames(link, geo.profile.bins):
            self.ffts += ffts
            t = frame_to_tile(codes, self.mirror, self.cfg.dc_bins, geo.tile_bins)
            if acc is None:
                acc, total = (t.copy(), 1) if peak else (t * ffts, ffts)
            elif peak:
                np.maximum(acc, t, out=acc)
            else:
                acc += t * ffts
                total += ffts
        if acc is None:
            return None
        return acc if peak else acc / max(total, 1)


# ---------------------------------------------------------------------------- in a child process

_STATUS = ("state", "error", "ident", "port", "mode", "fasttune", "ffts", "drops", "mirror",
           "sx_ok", "sx_ready", "sx_info", "sx_error", "sx_sweep_ms", "sx_rx_state", "sx_rx_label",
           "sx_rx_packets")


class _Batcher:
    """Merges rows of one stream (peak, sum, count) and sends at most ~30 batches/s: SPEC on a
    stock S3 makes hundreds of rows/s, which the UI process shouldn't have to unpickle."""

    def __init__(self, tag: str, send, version, geometry):
        self.tag, self.send, self.version, self.geometry = tag, send, version, geometry
        self.mx = self.sm = None
        self.n, self.ver, self.t = 0, None, time.monotonic()

    def flush(self):
        if self.n:
            self.send((self.tag, self.ver, self.geometry(), self.mx.astype(np.float32),
                       self.sm.astype(np.float32), self.n))
        self.mx = self.sm = None
        self.n, self.t = 0, time.monotonic()

    def __call__(self, power: np.ndarray):
        ver = self.version()
        if self.n and (ver != self.ver or len(power) != len(self.mx)):
            self.flush()
        if self.n == 0:
            self.mx, self.sm, self.n, self.ver = power.copy(), power.copy(), 1, ver
        else:
            np.maximum(self.mx, power, out=self.mx)
            self.sm += power
            self.n += 1
        if time.monotonic() - self.t >= 1 / 30:
            self.flush()


def _child_main(cfg: EspSdrConfig, conn):
    """Runs the engine. Sends ("rows" | "sxrows", geometry_version, geometry, peak, sum, count)
    and ("status", {...}) twice a second; takes ("want", c, s), ("sxwant", c, s, rbw),
    ("roles", {...}) and ("stop",)."""
    import signal

    signal.signal(signal.SIGINT, signal.SIG_IGN)      # the parent decides when to stop
    eng = EspSdrEngine(cfg)
    send_lock = threading.Lock()

    def send(msg):
        with send_lock:
            conn.send(msg)

    eng._publish = _Batcher("rows", send, lambda: eng.geometry_version, lambda: eng._geo)
    eng._publish_sx = _Batcher("sxrows", send, lambda: eng.sx_geometry_version, lambda: eng._sx_geo)
    eng._on_sxpkt = lambda pkt: send(("sxpkt", pkt))
    eng.start()
    try:
        while True:
            if conn.poll(0.5):
                msg = conn.recv()
                if msg[0] == "want":
                    eng._request(msg[1], msg[2])
                elif msg[0] == "sxwant":
                    eng._request_sx(msg[1], msg[2], msg[3])
                elif msg[0] == "roles":
                    eng.set_roles(msg[1])
                elif msg[0] == "sxrx":
                    eng.set_rx(msg[1], msg[2])
                elif msg[0] == "stop":
                    break
            send(("status", {k: getattr(eng, k) for k in _STATUS}))
    except (EOFError, OSError):
        pass                                          # the parent went away
    finally:
        eng.stop()


class SxSweepView(Accumulating):
    """The SX1262 sub-GHz sweeps of an EspSdrSource (same board, same port), with the spectrum API
    the views use. Levels are the radio's RSSI in dBm (0.5 dB steps, floor −127.5)."""

    name = "Sub-GHz"
    title = "Sub-GHz — SX1262 RSSI sweep (dBm)"
    unit = "dBm"
    y_range = (-130.0, -30.0)
    levels = (-120.0, -80.0)
    tune_range_mhz = (SX_MIN_MHZ, SX_MAX_MHZ)
    center_decimals = 3
    spans_mhz = [1, 2, 4, 7, 10, 20, 50, 100, 200, 400, 810]
    presets = {"868 SRD": (866.5, 7.0), "433": (433.92, 4.0), "150–960": (555.0, 810.0)}
    rbw_choices = [0.0] + SX_RXBW_KHZ
    overlay_rows = {"sub": 1}
    overlay_regions = {"ism", "srd"}
    overlay_lines: set = set()

    def __init__(self, parent: "EspSdrSource"):
        self._acc_init()
        self.parent = parent
        c = parent.cfg
        self._want = (float(c.sx_center_mhz), float(c.sx_span_mhz), float(c.sx_rbw_khz))
        self._geo: SxGeometry | None = None
        self.geometry_version = 0
        self.bands: list[Band] = subghz_bands()
        self.active = {ESP_RX}

    @property
    def available(self) -> bool:
        return bool(self.parent.sx_ok)

    @property
    def error(self) -> str:
        return self.parent.sx_error

    @property
    def geometry(self) -> SxGeometry | None:
        return self._geo

    @property
    def center_hz(self) -> float:
        g = self._geo
        return g.center_hz if g else self._want[0] * 1e6

    @property
    def fft_size(self) -> int:
        return self._geo.n if self._geo else 1

    @property
    def sample_rate(self) -> float:
        return self._geo.span_hz if self._geo else self._want[1] * 1e6

    @property
    def freq_axis_hz(self) -> np.ndarray:
        g = self._geo
        if g is None:
            c, s, _ = self._want
            return np.linspace((c - s / 2) * 1e6, (c + s / 2) * 1e6, 2, endpoint=False)
        return g.axis_hz()

    @property
    def span_mhz(self) -> float:
        return self._want[1]

    @property
    def rbw_khz(self) -> float:
        return self._want[2]

    @property
    def tunable(self) -> bool:
        return True

    def set_center(self, hz: float):
        mhz = hz / 1e6
        if not SX_MIN_MHZ <= mhz <= SX_MAX_MHZ:
            raise ValueError(f"the SX1262 sweeps {SX_MIN_MHZ:g}–{SX_MAX_MHZ:g} MHz")
        self._request(mhz, self._want[1], self._want[2])

    def set_span(self, mhz: float):
        if not 0.1 <= mhz <= SX_MAX_MHZ - SX_MIN_MHZ:
            raise ValueError("span must be 0.1–810 MHz")
        self._request(self._want[0], mhz, self._want[2])

    def set_rbw(self, khz: float):
        """0 = auto, else the nearest SX1262 RX filter (also the step between points)."""
        self._request(self._want[0], self._want[1], float(khz))

    def _request(self, c: float, s: float, rbw: float):
        self._want = (c, s, rbw)
        self.parent._send(("sxwant", c, s, rbw))

    def _on_batch(self, version: int, geo: SxGeometry, mx: np.ndarray, sm: np.ndarray, n: int):
        if version != self.geometry_version or self._geo is None:
            with self._lock:
                self._geo = geo
                self._reset_acc()
                self.geometry_version = version
        self._publish_batch(mx.astype(np.float64), sm.astype(np.float64), n)

    def status_text(self) -> str:
        p, g = self.parent, self._geo
        if p.sx_ok is False:
            return f"Sub-GHz: {p.sx_info or 'no SX1262 on this board'}"
        if p.roles.get("rx") and p._rx_line:
            return (f"SX1262 receiving {p.sx_rx_label}: {p.sx_rx_state}, {p.sx_rx_packets} packets "
                    "(sweeps and 2.4 GHz paused while receiving)")
        if p.sx_error:
            return f"Sub-GHz: {p.sx_error}"
        if not p.roles.get("sx"):
            return "Sub-GHz: paused (view hidden)"
        if g is None or p.state != "running":
            return f"Sub-GHz: {p.state}"
        return (f"SX1262 on {short_port(p.port)}  {g.f0_hz / 1e6:.3f}–{g.f1_hz / 1e6:.3f} MHz  {g.n} points × "
                f"{g.step_hz / 1e3:g} kHz  RBW {g.rbw_khz:g} kHz  sweep {p.sx_sweep_ms:.0f} ms  "
                f"{self.row_rate:.1f} sweeps/s  dBm")


class EspSdrSource(EspSdrEngine):
    """
    The 2.4 GHz source for the UIs: the engine runs in a spawned child process, so its serial
    reads don't compete for the GIL with GNU Radio's Python blocks and the UI (in-process, a
    Bit's CAP16 bursts slowed from ~4 to ~1 row/s). Only finished rows cross the pipe.
    """

    def __init__(self, cfg: EspSdrConfig):
        super().__init__(cfg)
        self.sx = SxSweepView(self)          # the board's SX1262, when it has one (sx.available)
        self.packet_callbacks = []           # fn(pkt dict) per SX1262 packet (meshsdr.sxrx)
        self._proc = None
        self._conn = None
        self._send_lock = threading.Lock()
        self._thread = threading.Thread(target=self._receive, name="esp-sdr-rx", daemon=True)

    def start(self) -> "EspSdrSource":
        self._spawn()
        self._thread.start()
        return self

    def _spawn(self):
        """`python -m meshsdr.espsdr --child-fd N` on one end of a socketpair: a fresh
        interpreter (never fork a process with GNU Radio / Qt threads), and unlike
        multiprocessing's spawn it doesn't re-import the parent's __main__ (loraspy.py)."""
        import dataclasses
        import os
        import socket
        import subprocess
        import sys
        from multiprocessing.connection import Connection

        a, b = socket.socketpair()
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([root, os.environ.get("PYTHONPATH", "")]).rstrip(os.pathsep))
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "meshsdr.espsdr", "--child-fd", str(b.fileno()),
             "--child-config", json.dumps(dataclasses.asdict(self.cfg))],
            pass_fds=[b.fileno()], env=env, stdin=subprocess.DEVNULL)
        b.close()
        self._conn = Connection(a.detach())
        self._send(("want", *self._want))
        self._send(("sxwant", *self.sx._want))
        self._send(("roles", dict(self.roles)))
        if self._rx_line:
            self._send(("sxrx", self._rx_line, self.sx_rx_label))

    def _send(self, msg):
        with self._send_lock:
            try:
                if self._conn is not None:
                    self._conn.send(msg)
            except (OSError, ValueError):
                pass

    def _request(self, center_mhz: float, span_mhz: float):
        super()._request(center_mhz, span_mhz)
        self._send(("want", center_mhz, span_mhz))

    def set_roles(self, roles: dict):
        super().set_roles(roles)
        self._send(("roles", dict(self.roles)))

    def set_rx(self, line: str, label: str = ""):
        super().set_rx(line, label)
        self._send(("sxrx", line, label))

    def _receive(self):
        while not self._stop.is_set():
            try:
                msg = self._conn.recv()
            except (EOFError, OSError):
                if self._stop.is_set():
                    break
                self.state, self.error = "error", "2.4 GHz reader process ended; restarting"
                log.warning("ESP-SDR: %s", self.error)
                self._stop.wait(2.0)
                if not self._stop.is_set():
                    self._spawn()
                continue
            if msg[0] == "rows":
                _, version, geo, mx, sm, n = msg
                if version != self.geometry_version or self._geo is None:
                    with self._lock:
                        self._geo = geo
                        for acc in self._spec_acc.values():
                            acc[:] = [None, None, 0]
                        self.geometry_version = version
                self._publish_batch(mx.astype(np.float64), sm.astype(np.float64), n)
            elif msg[0] == "sxrows":
                self.sx._on_batch(*msg[1:])
            elif msg[0] == "sxpkt":
                for cb in list(self.packet_callbacks):
                    try:
                        cb(msg[1])
                    except Exception:
                        log.exception("SX1262 packet callback failed")
            elif msg[0] == "status":
                for k, v in msg[1].items():
                    setattr(self, k, v)

    def stop(self):
        self._stop.set()
        self._send(("stop",))
        if self._proc is not None:
            try:
                self._proc.wait(timeout=5)
            except Exception:
                self._proc.terminate()
        try:
            self._conn.close()
        except Exception:
            pass
        self.state = "stopped"


# ---------------------------------------------------------------------------- probe

def probe(port: str, seconds: float = 1.0, center_mhz: float = 2442.0) -> int:
    """Print what the board says about itself, then one spectrum's strongest bins."""
    link = Link(port)
    try:
        link.sync()
        ident = link.identify()
        print(json.dumps(ident, indent=2))
        prof = pick_profile(ident["specinfo"], 0, 1024)
        geo = plan(center_mhz, 1, prof)
        print(f"profile {prof}; LO {geo.los_mhz[0]} MHz, {geo.tile_bins} used bins of {geo.bin_hz / 1e3:g} kHz")
        print("BANDWIDTH 0 →", link.command("BANDWIDTH 0"))
        print(f"FREQ {geo.los_mhz[0]} →", link.command(f"FREQ {geo.los_mhz[0]}"))
        src = EspSdrEngine(EspSdrConfig(port=port))
        src.mirror = ident["family"].upper().startswith("S3")
        src.cfg.detector = "peak"
        if "SPEC" in ident["caps"]:
            tile = src._spec_run(link, geo, geo.los_mhz[0], int(seconds * 1000))
        else:                               # e.g. the Bit's host mode: CAP16 bursts, FFT here
            print("no SPEC in CAPS: CAP16 bursts with the FFT on this computer")
            src.mirror = False
            src._burst_len = 8192
            src._window = np.hanning(prof.bins).astype(np.float32)
            tile = src._burst_tile(link, geo, geo.los_mhz[0], max(1, int(seconds * 20)), retune=False)
        if tile is None:
            print("no spectrum frames")
            return 1
        db = 10 * np.log10(tile)
        f = geo.axis_hz() / 1e6
        print(f"{src.ffts} FFTs, mirror={src.mirror}; median {np.median(db):.1f} dB rel., strongest bins:")
        for i in np.argsort(db)[::-1][:8]:
            print(f"  {f[i]:9.3f} MHz  {db[i]:6.1f} dB rel.")
        link.command("RELEASE")
        return 0
    finally:
        link.close()


if __name__ == "__main__":
    import argparse
    import sys

    if len(sys.argv) == 5 and sys.argv[1] == "--child-fd":        # EspSdrSource's reader process
        from multiprocessing.connection import Connection

        # through the package, so pickled rows name meshsdr.espsdr.Geometry, not __main__.Geometry
        from meshsdr import espsdr as _mod

        logging.basicConfig(level=logging.WARNING, format="%(name)s: %(message)s")
        _mod._child_main(_mod.EspSdrConfig(**json.loads(sys.argv[4])), Connection(int(sys.argv[2])))
        raise SystemExit(0)

    ap = argparse.ArgumentParser(description="Probe an ESP-SDR board (INFO, CAPS, SPECINFO?, one spectrum)")
    ap.add_argument("port", nargs="?",
                    help="serial port; omit to list the Espressif USB ports (nothing is sent to them)")
    ap.add_argument("--seconds", type=float, default=1.0)
    ap.add_argument("--freq", type=float, default=2442.0, help="LO in MHz")
    a = ap.parse_args()
    if not a.port:
        print("\n".join(list_espressif_ports()) or "no Espressif USB serial port found")
        raise SystemExit(0)
    ports = [a.port]
    rc = 0
    for p in ports:
        print(f"== {p}")
        try:
            rc |= probe(p, a.seconds, a.freq)
        except Exception as e:
            print(f"  {e}")
            rc = 1
    raise SystemExit(rc)
