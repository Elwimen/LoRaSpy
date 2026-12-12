"""
Receiver for Emax-protocol 433.92 MHz weather sensors (frame layout: emax.py): 2-FSK NRZ,
90 µs per bit (11.1 kbit/s), ±33 kHz deviation as measured on a Lidl TRONIC station.

On air (rtl_433 src/devices/emax.c): preamble FF FF AA AA AA AA AA, sync CA CA 54, 32 bytes
and a trailing counter byte; rtl_433 expects several copies of the frame per transmission.
The station sends every ~30 s.

EmaxSink is fed at ~250 kS/s (22.5 samples per bit) by the flowgraph's channel filter. It finds
bursts by power (the Trusted Wireless burst detector), FM-demodulates them with the key fob's
discriminator, slices bits by run length (resynchronising on every edge), looks for the sync
word in both tone polarities and collects the copies of one transmission: one RxFrame per
transmission, sent once the band has been quiet for TX_TIMEOUT_S.
"""

import logging
import re
import time

import numpy as np

from .decoder import RxFrame
from .emax import FRAME_LEN, checksum_ok
from .keyfob_rx import discriminate, symbols, to_bytes
from .tw_rx import TwChannelSink

log = logging.getLogger(__name__)

BAUD = 1 / 90e-6
# the end of the AA preamble and the sync word CA CA 54; one bit error allowed (see find_frames)
SYNC = "1010101010101010" + "110010101100101001010100"
SYNC_MAX_ERRORS = 1
TX_TIMEOUT_S = 0.4          # copies of one transmission follow each other within a few ms
MIN_BURST_S = 0.02          # one copy: ~43 bytes × 8 × 90 µs ≈ 31 ms
_SYNC_CORE = re.compile("1100101011001010")      # CA CA: candidates for the full comparison


def find_frames(sym: str) -> list[bytes]:
    """Bytes after every sync word in a bit string (FRAME_LEN + 1 bytes when there are enough bits)."""
    out, n = [], len(SYNC)
    for m in _SYNC_CORE.finditer(sym):
        s = m.start() - 16
        if s < 0 or s + n > len(sym):
            continue
        if sum(a != b for a, b in zip(sym[s:s + n], SYNC)) > SYNC_MAX_ERRORS:
            continue
        payload = sym[s + n:s + n + 8 * (FRAME_LEN + 1)]
        if len(payload) >= 8 * FRAME_LEN:
            out.append(to_bytes(payload))
    return out


class EmaxSink(TwChannelSink):
    MAX_BURST_S = 0.6           # all copies of a transmission, if the gaps between them are short
    THRESHOLD_DB = 10.0
    SMOOTH_S = 0.0002

    def __init__(self, rx, fs, on_frame, rssi_offset=lambda: None, adc=None):
        super().__init__(rx, fs, on_frame, rssi_offset, adc, prefix="emax")
        self.sps = fs / BAUD
        self._tx: dict | None = None
        self.transmissions = self.copies = 0

    def work(self, input_items, output_items):
        n = super().work(input_items, output_items)
        if self._tx is not None and self._burst is None:
            now = self._t0 + (self.nitems_read(0) + n) / self.fs
            if now - self._tx["end"] > TX_TIMEOUT_S:
                self._flush()
        return n

    def _decode(self, samples: np.ndarray):
        dur = len(samples) / self.fs
        if dur < MIN_BURST_S:
            return
        self.bursts += 1
        f, cfo = discriminate(samples, self.fs)
        sym = symbols(f, self.sps)
        found = find_frames(sym)
        if not found:       # the tone assignment isn't known for every model: try the other one
            found = find_frames(sym.translate(str.maketrans("01", "10")))
        if not found:
            self.unsynced += 1
            return
        self.copies += len(found)
        t0 = self._t0 + self._burst_start / self.fs
        mid = samples[int(0.15 * len(samples)):int(0.85 * len(samples))]
        power = float(np.mean(np.abs(mid) ** 2)) + 1e-20
        good = [p for p in found if checksum_ok(p)]
        tx = self._tx
        if tx is not None and good and tx["good"] and good[0][:FRAME_LEN] != tx["good"][0][:FRAME_LEN]:
            self._flush()                       # a different frame: another sensor, or the next transmission
        if self._tx is None:
            self._tx = {"start": t0, "end": t0, "good": [], "bad": [], "power": power, "cfo": cfo}
        tx = self._tx
        if good and not tx["good"]:
            tx["power"], tx["cfo"] = power, cfo
        tx["good"] += good
        tx["bad"] += [p for p in found if not checksum_ok(p)]
        tx["end"] = t0 + dur

    def _flush(self):
        tx, self._tx = self._tx, None
        if tx is None:
            return
        ok = bool(tx["good"])
        data = (tx["good"] or tx["bad"])[0]
        f = RxFrame(data=bytes(data), crc_ok=ok, receiver=self.rx.name, frequency_hz=self.rx.frequency_hz, sf=0,
                    bw_hz=self.rx.bw_hz, protocol=self.rx.protocol, has_crc=True, timestamp=tx["start"])
        f.bits = "".join(f"{b:08b}" for b in data)
        f.rssi_dbfs = 10 * np.log10(tx["power"])
        f.noise_dbfs = 10 * np.log10(self.noise)
        sig = tx["power"] - self.noise
        f.snr_db = 10 * np.log10(sig / self.noise) if sig > 0 else -30.0
        f.freq_offset_hz = tx["cfo"]
        f.duration_ms = (tx["end"] - tx["start"]) * 1e3
        f.meta = {"copies": len(tx["good"]), "copies_bad": len(tx["bad"])}
        off = self.rssi_offset()
        if off is not None:
            f.rssi_dbm, f.noise_dbm = f.rssi_dbfs + off, f.noise_dbfs + off
        if self.adc is not None:
            f.clipped = bool(self.adc.clipped_since(time.time() - f.duration_ms / 1e3 - 0.5) or f.rssi_dbfs > -3)
        self.transmissions += 1
        self.frames += 1
        self.on_frame(f)
