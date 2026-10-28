"""
Receiver for a 433.92 MHz 2-FSK key fob (packet layout: keyfob.py): ~19.2 kBd, ±42 kHz
deviation, Manchester-coded data ('10' = 1, '01' = 0).

One button press on air:

    hi tone 3.6 ms · 0101… wake-up ~110 ms · lo tone 4.4 ms · 4 long packets 14 ms apart
    · a short packet every ~70 ms while the button is held · one release packet

Every packet: ~22 symbols of steady tone, a 0101… bit sync (Manchester zeros), a '1' start
bit, then the bytes (the start bit makes the long packet's XOR check come out right).

KeyfobSink is fed at ~250 kS/s by the flowgraph's channel filter. It finds bursts by power
(the Trusted Wireless burst detector, with longer limits), FM-demodulates them, slices symbols
by run length, Manchester-decodes every packet and collects one press: one RxFrame per press,
sent when the release packet arrives or the fob has been quiet for PRESS_TIMEOUT_S.
"""

import logging
import re
import time

import numpy as np

from .decoder import RxFrame
from .keyfob import LONG_LEN, SHORT_LEN, TYPE_LONG, TYPE_RELEASE, TYPE_SHORT, checksum_ok
from .tw_rx import TwChannelSink

log = logging.getLogger(__name__)

BAUD = 19_200.0
PACKET = re.compile(r"1{12,}(?:01){6,}")    # steady tone, then the bit sync
PRESS_TIMEOUT_S = 0.3                       # short packets come every ~70 ms while held
MIN_BURST_S = 0.004                         # a short packet lasts ~9 ms


def discriminate(seg: np.ndarray, fs: float) -> tuple[np.ndarray, float]:
    """Instantaneous frequency, centred between the two tones, and that carrier offset."""
    f = np.angle(seg[1:] * np.conj(seg[:-1])) * fs / (2 * np.pi)
    loud = np.abs(seg[1:]) > 0.3 * np.percentile(np.abs(seg), 99)
    if loud.sum() < 10:
        return f[:0], 0.0
    # midway between the tones: the median would sit inside the busier tone
    lo, hi = np.percentile(f[loud], [10, 90])
    cfo = float((lo + hi) / 2)
    f = f - cfo
    f[~loud] = 0.0
    return f, cfo


def symbols(f: np.ndarray, sps: float) -> str:
    """Hard symbols: sign of the smoothed frequency, each run rounded to whole symbols."""
    k = max(1, int(sps * 0.4))
    s = np.convolve(f, np.ones(k) / k, "same") > 0
    edges = np.flatnonzero(np.diff(s.astype(np.int8))) + 1
    starts = np.r_[0, edges]
    lens = np.diff(np.r_[starts, len(s)])
    return "".join(("1" if s[a] else "0") * max(1, int(round(n / sps))) for a, n in zip(starts, lens))


def manchester(sym: str) -> str:
    out = []
    for i in range(0, len(sym) - 1, 2):
        pair = sym[i:i + 2]
        if pair == "10":
            out.append("1")
        elif pair == "01":
            out.append("0")
        else:
            break
    return "".join(out)


def packets(sym: str) -> list[str]:
    """Payload bits of every packet in a symbol stream (start bit removed)."""
    out = []
    for m in PACKET.finditer(sym):
        bits = manchester(sym[m.end():])
        if bits.startswith("1") and len(bits) > 8 * SHORT_LEN:
            out.append(bits[1:])
    return out


def to_bytes(bits: str) -> bytes:
    return bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits) // 8 * 8, 8))


def press_key(p: bytes) -> bytes:
    """What all long packets of one press share: device ID, counter and hopping code
    (bytes 5–6 carry the frame number, which counts up within the press)."""
    return p[1:5] + p[7:12]


class KeyfobSink(TwChannelSink):
    MAX_BURST_S = 0.6           # the wake-up + 4 long packets are one ~190 ms burst
    THRESHOLD_DB = 10.0
    SMOOTH_S = 0.0002

    def __init__(self, rx, fs, on_frame, rssi_offset=lambda: None, adc=None):
        super().__init__(rx, fs, on_frame, rssi_offset, adc, prefix="keyfob")
        self.sps = fs / BAUD
        self._press: dict | None = None
        self.presses = self.packets = 0

    def work(self, input_items, output_items):
        n = super().work(input_items, output_items)
        if self._press is not None and self._burst is None:
            now = self._t0 + (self.nitems_read(0) + n) / self.fs
            if now - self._press["end"] > PRESS_TIMEOUT_S:
                self._flush()
        return n

    def _decode(self, samples: np.ndarray):
        dur = len(samples) / self.fs
        if dur < MIN_BURST_S:
            return
        self.bursts += 1
        f, cfo = discriminate(samples, self.fs)
        found = [to_bytes(b) for b in packets(symbols(f, self.sps))]
        found = [p for p in found if p and p[0] in (TYPE_LONG, TYPE_SHORT, TYPE_RELEASE)]
        if not found:
            self.unsynced += 1
            return
        self.packets += len(found)
        t0 = self._t0 + self._burst_start / self.fs
        mid = samples[int(0.15 * len(samples)):int(0.85 * len(samples))]
        power = float(np.mean(np.abs(mid) ** 2)) + 1e-20
        for p in found:
            if p[0] == TYPE_LONG and len(p) >= LONG_LEN and checksum_ok(p):
                pr = self._press
                if pr is not None and pr["long"] and press_key(pr["long"][0]) != press_key(p):
                    self._flush()               # a new press (different counter / code)
            pr = self._press
            if pr is not None and pr["long"] and p[1:5] != pr["long"][0][1:5]:
                self._flush()                   # another fob
            if self._press is None:
                self._press = {"start": t0, "end": t0, "long": [], "bad": [], "short": [], "release": None,
                               "power": power, "cfo": cfo}
            pr = self._press
            if p[0] == TYPE_LONG and len(p) >= LONG_LEN and checksum_ok(p):
                if not pr["long"]:
                    pr["power"], pr["cfo"] = power, cfo     # level of the long packets' burst
                pr["long"].append(p[:LONG_LEN])
            elif p[0] == TYPE_LONG:
                pr["bad"].append(p[:LONG_LEN])
            elif p[0] == TYPE_SHORT:
                pr["short"].append(p[:SHORT_LEN])
            else:
                pr["release"] = p[:SHORT_LEN]
        self._press["end"] = t0 + dur
        if self._press["release"] is not None:
            self._flush()

    def _flush(self):
        pr, self._press = self._press, None
        if pr is None:
            return
        ok = bool(pr["long"])
        data = pr["long"][0] if ok else pr["bad"][0] if pr["bad"] else (pr["short"] or [pr["release"]])[0]
        f = RxFrame(data=bytes(data), crc_ok=ok or not pr["bad"], receiver=self.rx.name,
                    frequency_hz=self.rx.frequency_hz, sf=0, bw_hz=self.rx.bw_hz, protocol=self.rx.protocol,
                    has_crc=ok or bool(pr["bad"]), timestamp=pr["start"])
        f.bits = "".join(f"{b:08b}" for b in data)
        f.rssi_dbfs = 10 * np.log10(pr["power"])
        f.noise_dbfs = 10 * np.log10(self.noise)
        sig = pr["power"] - self.noise
        f.snr_db = 10 * np.log10(sig / self.noise) if sig > 0 else -30.0
        f.freq_offset_hz = pr["cfo"]
        f.duration_ms = (pr["end"] - pr["start"]) * 1e3
        f.meta = {"long": len(pr["long"]), "long_bad": len(pr["bad"]), "short": len(pr["short"]),
                  "released": pr["release"] is not None}
        off = self.rssi_offset()
        if off is not None:
            f.rssi_dbm, f.noise_dbm = f.rssi_dbfs + off, f.noise_dbfs + off
        if self.adc is not None:
            f.clipped = bool(self.adc.clipped_since(time.time() - f.duration_ms / 1e3 - 0.5) or f.rssi_dbfs > -3)
        self.presses += 1
        self.frames += 1
        self.on_frame(f)
