#!/usr/bin/env python3
"""
A fake ESP32-S3 running stock ESP-SDR, on a pseudo-terminal: for testing LoRaSpy's 2.4 GHz
source without hardware. Speaks the host protocol subset LoRaSpy uses (SYNC, INFO, CAPS,
VERSION?, TRANSPORT?, SPECINFO?, LIMITS?, FREQ, BANDWIDTH, GAIN, RELEASE, SPEC with SPC1
frames, SPS1 statistics and SPECEND, stopped by any input byte).

With --sx caps|status it also answers the T3_UI firmware's SX1262 commands (SX INIT, SX STATUS?,
SX SCAN): RSSI sweeps with GSM-900 carriers, LTE-800 and bursty 868 / 433 MHz traffic.

Like the real S3 the bins are spectrally mirrored (RF = LO − f) and there is an LO spike at
the centre bin, so a viewer that forgets to un-mirror shows the 2450 MHz test tone in the wrong
place. Scene: Wi-Fi bursts on channels 1/6/11, BLE advertising on 37/38/39, a steady CW tone at
2450.0 MHz, a spur at 2448 MHz, the analog filter rolling off ±34.5 MHz from the LO.

  python tools/simulate_espsdr.py            prints the pty path, e.g. /dev/pts/7
  loraspy.py listen --gui --esp-sdr /dev/pts/7
"""
import argparse
import json
import os
import random
import select
import sys
import time
import tty
import zlib
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

RATES = {0: 80e6, 1: 40e6, 6: 16e6}
SIZES = [256, 512, 1024, 2048]
rng = np.random.default_rng(1)


def scene_db(rf_mhz: np.ndarray, lo: float, bw_mhz: float) -> np.ndarray:
    """dB (= code/2) per bin at these RF frequencies for one frame."""
    db = 30 + rng.normal(0, 2.0, rf_mhz.shape)
    for ch, level, duty in ((1, 25, 0.3), (6, 38, 0.5), (11, 18, 0.2)):
        if rng.random() < duty:
            fc = 2407 + 5 * ch
            db = np.maximum(db, np.where(np.abs(rf_mhz - fc) < 9, 30 + level + rng.normal(0, 1.5, rf_mhz.shape), 0))
    for f in (2402, 2426, 2480):
        if rng.random() < 0.1:
            db = np.maximum(db, np.where(np.abs(rf_mhz - f) < 0.6, 62, 0))
    db = np.maximum(db, np.where(np.abs(rf_mhz - 2450.0) < 0.05, 75, 0))       # CW test tone
    db = np.maximum(db, np.where(np.abs(rf_mhz - 2448.0) < 0.05, 50, 0))       # "USB clock" spur
    off = np.abs(rf_mhz - lo)
    db -= np.clip((off - bw_mhz / 2) * 3, 0, 40)                               # analog filter skirt
    db = np.where(off < 0.08, 90, db)                                          # LO leakage
    return db


SX_RXBW = [4.8, 5.8, 7.3, 9.7, 11.7, 14.6, 19.5, 23.4, 29.3, 39.0, 46.9, 58.6, 78.2, 93.8, 117.3,
           156.2, 187.2, 234.3, 312.0, 373.6, 467.0]


def subghz_dbm(f_mhz: np.ndarray, rbw_khz: float) -> np.ndarray:
    """SX1262 RSSI (dBm) per point: noise, GSM-900 carriers, LTE-800, bursty 868/433 MHz traffic."""
    floor = -112 + 10 * np.log10(rbw_khz / 117.3)
    p = 10 ** ((floor + rng.normal(0, 1.5, f_mhz.shape)) / 10)
    half = rbw_khz / 2000

    def add(fc, bw_mhz, dbm):
        nonlocal p
        hit = np.abs(f_mhz - fc) < bw_mhz / 2 + half
        p = p + np.where(hit, 10 ** (dbm / 10), 0)
    for fc in np.arange(925.2, 960, 0.2):
        if (int(fc * 5) * 7919) % 5 == 0:
            add(fc, 0.2, -60 - (int(fc * 5) % 15))           # GSM BCCH carriers, steady
    add(806, 30, -88)                                         # LTE B20 downlink
    for fc, bw, dbm, duty in ((868.1, 0.125, -70, 0.2), (868.3, 0.125, -78, 0.1), (868.5, 0.125, -75, 0.1),
                              (869.525, 0.25, -65, 0.15), (433.92, 0.05, -80, 0.08)):
        if rng.random() < duty:
            add(fc, bw, dbm)
    return 10 * np.log10(p)


EMAX_FRAME = bytes.fromhex("aa040ea0055940010101270102aaaaaa00aaaaaaaaaaaaaaaaaaaaaaaa16aadd") + b"\x07"


def meshtastic_frame(text: str, sender: int = 0x5137E57D) -> bytes:
    """A Meshtastic text broadcast on the default LongFast channel (PSK AQ==), as the PHY carries it."""
    from meshtastic.protobuf import mesh_pb2, portnums_pb2

    from meshsdr import crypto
    from meshsdr.config import expand_psk
    from meshsdr.packet import BROADCAST, RadioHeader, build_frame

    psk = expand_psk("AQ==")
    pid = random.getrandbits(32)
    data = mesh_pb2.Data(portnum=portnums_pb2.TEXT_MESSAGE_APP, payload=text.encode(), bitfield=1).SerializeToString()
    return build_frame(RadioHeader(BROADCAST, sender, pid, 3 | (3 << 5), crypto.channel_hash("LongFast", psk), 0,
                                   sender & 0xFF), crypto.aes_ctr(psk, pid, sender, data))


class Fake:
    def __init__(self, fd: int, fps: float, sx: str = "caps", bit: str = ""):
        self.fd, self.fps, self.sx, self.bit = fd, fps, sx, bit
        self.fasttune = 0.0
        self.sx_ready = False
        self.sx_mode = None            # ("lora", {k: v}) or ("fsk", {k: v}) after SX LORA / SX FSK
        self.buf = b""
        self.lo = 2442.0
        self.bw = 69.0
        self.gain = "HARDWARE"

    def send(self, data: bytes):
        while data:
            try:
                n = os.write(self.fd, data)
                data = data[n:]
            except BlockingIOError:
                select.select([], [self.fd], [], 0.5)

    def reply(self, text: str):
        self.send(text.encode() + b"\n")

    def readline(self) -> str | None:
        while b"\n" not in self.buf:
            r, _, _ = select.select([self.fd], [], [], 0.5)
            if not r:
                return None
            try:
                self.buf += os.read(self.fd, 4096)
            except OSError:
                time.sleep(0.2)          # no client attached
                return None
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode(errors="replace").strip()

    def specinfo(self) -> dict:
        return {"continuous": True, "transports": ["USB"],
                "profiles": [[int(RATES[c]), c, n, 1, 1, 1] for c in (0, 1, 6) for n in SIZES]}

    def handle(self, line: str):
        a = line.split()
        if not a:
            self.reply("ERR empty")
            return
        cmd = a[0].upper()
        if cmd == "SYNC":
            self.reply(line)
        elif cmd == "INFO":
            self.reply("S3SDR 6 burst 16380")
        elif cmd == "CAPS":
            if self.bit:      # the Bit's host mode: no SPEC (its ring would overlap BLE memory)
                self.reply("CAPS VERSION GPIO UARTBAUD RXLIMITS SERIALLEASE TUNEEXT RX40 RX16 LPFANA GAIN HWAGC IQ8 BITHOST")
            else:
                self.reply("CAPS SPEC SPECN SPECCAPS SPECSTAT DCT IQS" + (" SX1262" if self.sx == "caps" else ""))
        elif cmd == "VERSION?":
            self.reply('VERSION {"git":"simulated","built":"now"}')
        elif cmd == "TRANSPORT?":
            self.reply("TRANSPORT USB 0")
        elif cmd == "SPECINFO?":
            self.reply("SPECINFO " + json.dumps(self.specinfo(), separators=(",", ":")))
        elif cmd == "LIMITS?":
            self.reply('LIMITS {"gain":[0,78,1],"bandwidth":[13,69,1,20],"rates":[0,1,6],"bits":[10]}')
        elif cmd == "RELEASE":
            self.reply("OK")
        elif cmd == "FREQ" and len(a) == 2:
            self.retune(int(a[1]))
            self.reply("OK")
        elif cmd == "CAP16" and len(a) == 3 and self.bit:
            self.cap16(int(a[1]))
        elif cmd == "FASTTUNE" and len(a) == 2 and self.bit == "fast":
            self.fasttune = float(a[1])
            self.reply("OK")
        elif cmd == "FREQCAP" and len(a) == 3 and self.bit == "fast":
            self.retune(int(a[1]))
            self.cap16(int(a[2]))
        elif cmd == "BANDWIDTH" and len(a) == 2:
            self.bw = 69.0 if float(a[1]) == 0 else min(max(float(a[1]), 13), 69)
            self.reply("OK")
        elif cmd == "GAIN":
            self.gain = " ".join(a[1:])
            self.reply("OK")
        elif cmd == "SX" and self.sx != "none":
            self.sx_command(a[1:])
        elif cmd == "SPEC" and len(a) >= 7:
            self.spec(*[int(x) for x in a[1:7]])
        else:
            self.reply(f"ERR unknown {cmd}")

    def retune(self, mhz: int):
        """~22 ms on the Bit with an RX recalibration; FASTTUNE skips it within its distance."""
        if self.bit:
            time.sleep(0.004 if self.fasttune and abs(mhz - self.lo) <= self.fasttune else 0.022)
        else:
            time.sleep(0.04)                         # PLL + DC recalibration
        self.lo = float(mhz)

    def cap16(self, n: int):
        """n samples at 80 MS/s as (I, -Q) int8 pairs: noise, the 2450.0 MHz test tone, a little DC."""
        n = max(1, min(n, 16380))
        t = np.arange(n) / 80e6
        x = rng.normal(0, 3, n) + 1j * rng.normal(0, 3, n) + 2 + 1j
        if abs(2450.0 - self.lo) < 34:
            x = x + 40 * np.exp(2j * np.pi * (2450.0 - self.lo) * 1e6 * t)
        iq = np.empty(2 * n, np.int8)
        iq[0::2] = np.clip(np.rint(x.real), -127, 127)
        iq[1::2] = np.clip(np.rint(-x.imag), -127, 127)
        raw = iq.tobytes()
        time.sleep(len(raw) / 0.7e6)                 # ~0.7 MB/s over the Bit's USB
        self.reply(f"DATA {n} {zlib.crc32(raw):08x} 102")
        self.send(raw)

    def sx_command(self, a):
        sub = a[0].upper() if a else ""
        if sub == "INIT":
            time.sleep(0.05)
            self.sx_ready = True
            self.reply("SX OK mode=3 errors_por=0x0020 errors=0x0000 regtest=ok")
        elif sub == "STATUS?":
            self.reply('SX STATUS {"ready":%s,"mode":3}' % ("true" if self.sx_ready else "false"))
        elif not self.sx_ready:
            self.reply("ERR sx_not_ready (send SX INIT)")
        elif sub in ("LORA", "FSK"):
            kv = dict(t.split("=", 1) for t in a[1:] if "=" in t)
            self.sx_mode = (sub.lower(), kv)
            self.reply(f"OK {sub} " + " ".join(f"{k}={v}" for k, v in kv.items()))
        elif sub == "RX":
            self.sx_rx(int(a[1]) if len(a) > 1 else 0)
        elif sub == "SCAN" and len(a) >= 4:
            f0, f1, step = int(a[1]), int(a[2]), int(a[3])
            bw = float(a[4]) if len(a) > 4 else 117.3
            if f0 < 150_000_000 or f1 > 960_000_000 or f1 <= f0 or step < 1000 or (f1 - f0) // step > 20000:
                self.reply("ERR args")
                return
            if not any(abs(b - bw) < 0.6 for b in SX_RXBW):
                bw = 117.3                                  # as the firmware: unknown filter → default
            n = (f1 - f0) // step + 1
            dwell = 20000 / bw + 25
            us = int(n * (dwell + 130))
            time.sleep(us / 1e6)
            dbm = subghz_dbm((f0 + np.arange(n) * step) / 1e6, bw)
            raw = np.clip(np.rint(-dbm * 2), 0, 255).astype(np.uint8).tobytes()
            self.reply(f"SXSCAN {n} {f0} {step} {zlib.crc32(raw):08x} {us} mode=5 ptype=0")
            self.send(raw)
        else:
            self.reply("ERR command")

    def sx_rx(self, ms: int):
        """Packets every ~1.5 s until ms passes or any byte arrives (consumed as the stop request):
        LoRa with sync 2B → Meshtastic texts (every 4th one with a CRC error), FSK → Emax frames
        (three copies per transmission, like the station)."""
        if self.sx_mode is None:
            self.reply("ERR sx_no_config")
            return
        self.reply("OK RX")
        kind, kv = self.sx_mode
        t0, n, nxt = time.monotonic(), 0, time.monotonic() + 1.0
        while not (ms and time.monotonic() - t0 >= ms / 1000):
            r, _, _ = select.select([self.fd], [], [], 0.05)
            if r:
                self.buf += os.read(self.fd, 4096)
            if self.buf:
                self.buf = self.buf[1:]
                break
            if time.monotonic() < nxt:
                continue
            nxt = time.monotonic() + 1.5
            if kind == "lora" and kv.get("sync", "").upper() == "2B":
                n += 1
                frame, ok = meshtastic_frame(f"sim packet {n} via SX1262"), n % 4 != 0
                if not ok:
                    frame = frame[:20] + bytes(b ^ 0x5A for b in frame[20:30]) + frame[30:]
                self.reply(f"SXPKT {len(frame)} {-80 - n % 7:.1f} {7.25 - n % 3:.2f} {int(ok)} {frame.hex()}")
            elif kind == "fsk":
                for _ in range(3):
                    n += 1
                    self.reply(f"SXPKT {len(EMAX_FRAME)} -84.0 0.00 1 {EMAX_FRAME.hex()}")
        self.reply(f"SXEND {n}")

    def spec(self, ms, stride, units, detector, rate, n):
        if rate not in RATES or n not in SIZES:
            self.reply("ERR profile")
            return
        fs = RATES[rate]
        self.reply(f"SPEC {n} {int(fs)} {n} {int(self.lo)}")
        k = np.arange(n)
        f_off = np.where(k < n // 2, k, k - n) * fs / n / 1e6     # natural FFT order
        rf = self.lo - f_off                                       # S3: mirrored
        t0 = time.monotonic()
        seq, sample, frames = 0, 0, 0
        stopped = False
        last_stats = t0
        while True:
            if ms and time.monotonic() - t0 >= ms / 1000:
                break
            r, _, _ = select.select([self.fd], [], [], 0)
            if r:
                self.buf += os.read(self.fd, 4096)
            if self.buf:                                           # any byte stops the run
                self.buf = self.buf[1:]
                stopped = True
                break
            ffts = 8
            db = np.max([scene_db(rf, self.lo, self.bw) for _ in range(2)], axis=0) if detector else \
                scene_db(rf, self.lo, self.bw)
            codes = np.clip(np.rint(db * 2), 0, 255).astype(np.uint8)
            hdr = (b"SPC1" + seq.to_bytes(4, "little") + sample.to_bytes(8, "little") +
                   (n * ffts).to_bytes(4, "little") + ffts.to_bytes(2, "little") +
                   bytes([detector & 1, 0]) + (0).to_bytes(2, "little") + bytes([n.bit_length() - 1, 2]))
            body = hdr + codes.tobytes()
            self.send(body + zlib.crc32(body).to_bytes(4, "little"))
            seq += 1
            sample += n * ffts
            frames += 1
            if time.monotonic() - last_stats > 0.25:
                st = (b"SPS1" + (300).to_bytes(2, "little") + (700).to_bytes(2, "little") +
                      (150).to_bytes(2, "little") + (1).to_bytes(2, "little") + bytes(20) + (5000).to_bytes(4, "little"))
                self.send(st + zlib.crc32(st).to_bytes(4, "little"))
                last_stats = time.monotonic()
            time.sleep(1 / self.fps)
        us = int((time.monotonic() - t0) * 1e6)
        self.reply(f"SPECEND 0 0 {n} {sample} {us} 0 0 {frames} 0 0 {frames * 8} {int(stopped)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fps", type=float, default=60.0, help="spectrum frames per second in a SPEC run")
    ap.add_argument("--link", help="also make this symlink to the pty (e.g. /tmp/espsdr-sim)")
    ap.add_argument("--bit", choices=["host", "fast"],
                    help="act as the CircuitMess Bit's host mode instead: no SPEC, CAP16 bursts; 'fast' adds "
                         "FASTTUNE / FREQCAP (bit-spectrum 9fd7f19+)")
    ap.add_argument("--sx", choices=["caps", "status", "none"], default="caps",
                    help="SX1262 commands (T3_UI firmware): advertised in CAPS, only via SX STATUS?, or absent")
    args = ap.parse_args()
    master, slave = os.openpty()
    tty.setraw(slave)
    os.set_blocking(master, False)
    path = os.ttyname(slave)
    if args.link:
        if os.path.islink(args.link):
            os.unlink(args.link)
        os.symlink(path, args.link)
    print(path, flush=True)
    fake = Fake(master, args.fps, "none" if args.bit else args.sx, args.bit or "")
    try:
        while True:
            line = fake.readline()
            if line is not None:
                fake.handle(line)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
