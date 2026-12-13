"""
Packets demodulated by the LilyGO T3-S3's SX1262 (T3_UI firmware), fed to LoRaSpy's decoders.

The SX1262 demodulates one configuration at a time: one LoRa channel (frequency, SF, BW, sync
word) or one FSK setup. SxReceiver turns one of LoRaSpy's receivers into that configuration
(`SX LORA …` / `SX FSK …`), runs `SX RX` on the board through EspSdrSource (which owns the port)
and hands every `SXPKT` to MonitorCore.inject_frame as an RxFrame, so it is decoded, listed,
logged and shared like a frame from the RTL-SDR. The SX1262 reports the raw PHY payload (no PHY
header), the same bytes gr-lora_sdr delivers.

While it receives, the board's spectrum views (2.4 GHz, sub-GHz sweeps) pause: one radio, one
port. No transmitting here.
"""

from __future__ import annotations

import logging
import threading

from .decoder import RxFrame
from .radio import MESHTASTIC_PREAMBLE_LEN, ReceiverParams

log = logging.getLogger(__name__)

LORA_PROTOCOLS = {"meshtastic", "meshcore", "lorawan"}
# the bandwidths the firmware takes, as it spells them (kHz)
LORA_BW = {7_810: "7.81", 10_420: "10.42", 15_630: "15.63", 20_830: "20.83", 31_250: "31.25",
           41_670: "41.67", 62_500: "62.5", 125_000: "125", 250_000: "250", 500_000: "500"}
# Emax / Lidl TRONIC station (rtl_433 #215): verified on air with the T3-S3 by the firmware side;
# 33 bytes after the CA CA 54 sync word = what meshsdr.emax decodes
EMAX_FSK = "SX FSK f={f} br=11111 fdev=35000 rxbw=117.3 sync=CACA54 len=33 pre=16 inv=0"
EMAX_TX_S = 0.5              # the station repeats each frame within a few ms: one frame per transmission,
                             # with meta["copies"], as meshsdr.emax_rx does


def supported(rx: ReceiverParams) -> bool:
    return rx.protocol in LORA_PROTOCOLS or rx.protocol == "emax"


def config_line(rx: ReceiverParams) -> str:
    """The SX LORA / SX FSK command that receives what this LoRaSpy receiver decodes."""
    if rx.protocol == "emax":
        return EMAX_FSK.format(f=int(round(rx.frequency_hz)))
    if rx.protocol not in LORA_PROTOCOLS:
        raise ValueError(f"{rx.name}: the SX1262 can only stand in for LoRa decoders (Meshtastic, MeshCore, "
                         f"LoRaWAN) and the Emax weather station, not {rx.protocol}")
    bw = next((v for k, v in LORA_BW.items() if abs(k - rx.bw_hz) <= 0.01 * k), None)
    if bw is None:
        raise ValueError(f"{rx.name}: the SX1262 has no {rx.bw_hz / 1e3:g} kHz LoRa bandwidth")
    if not 5 <= rx.sf <= 12:
        raise ValueError(f"{rx.name}: SF{rx.sf} is outside the SX1262's SF5–12")
    # The preamble length is a minimum for the receiver: 8 also catches longer ones. [Inference,
    # from the SX126x behaviour of detecting a preamble of at least the configured length]
    pre = MESHTASTIC_PREAMBLE_LEN if rx.protocol == "meshtastic" else 8
    crc = 0 if rx.invert_iq else 1          # LoRaWAN downlinks carry no payload CRC
    return (f"SX LORA f={int(round(rx.frequency_hz))} sf={rx.sf} bw={bw} cr={rx.cr} sync={rx.sync_word:02X} "
            f"pre={pre} crc={crc} iq={int(rx.invert_iq)} hdr=0 ldro=auto")


def describe(rx: ReceiverParams) -> str:
    if rx.protocol == "emax":
        return f"{rx.name} ({rx.frequency_hz / 1e6:.3f} MHz FSK)"
    return f"{rx.name} ({rx.frequency_hz / 1e6:.3f} MHz SF{rx.sf} BW{rx.bw_hz / 1e3:g})"


def to_frame(rx: ReceiverParams, pkt: dict, receiver: str) -> RxFrame:
    """An SXPKT (len, rssi, snr, crc_ok, hex, t) as the RxFrame the decoders expect."""
    lora = rx.protocol in LORA_PROTOCOLS
    f = RxFrame(data=bytes.fromhex(pkt["hex"]), crc_ok=bool(pkt["crc_ok"]), receiver=receiver,
                frequency_hz=rx.frequency_hz, sf=rx.sf if lora else 0, bw_hz=rx.bw_hz,
                snr_db=pkt["snr"] if lora else None, protocol=rx.protocol,
                has_crc=not rx.invert_iq if lora else True, invert_iq=rx.invert_iq, timestamp=pkt["t"])
    f.rssi_dbm = pkt["rssi"]               # the SX1262's own packet RSSI (FSK: at the sync word)
    if lora:
        f.snr_lora_db = pkt["snr"]
    else:
        f.bits = "".join(f"{b:08b}" for b in f.data)
    f.meta["source"] = "SX1262"
    return f


class SxReceiver:
    """One of the core's receivers, received by the T3-S3's SX1262 (esp: EspSdrSource)."""

    def __init__(self, esp, core):
        self.esp, self.core = esp, core
        self.rx: ReceiverParams | None = None
        self.packets = 0
        self.repeats = 0
        self._pending: RxFrame | None = None       # an Emax transmission still collecting copies
        self._plock = threading.Lock()
        esp.packet_callbacks.append(self._on_packet)
        esp.sx_rx = self                   # for the views (receiver choice, status)

    def choices(self) -> list[str]:
        return [rx.name for rx in self.core.cfg.receivers if supported(rx)]

    @property
    def name(self) -> str:
        return f"SX1262 {self.rx.name}" if self.rx else ""

    def select(self, name: str | None):
        """Receive this receiver's channel ('' / None / 'off' = stop). ValueError if it can't."""
        if not name or name == "off":
            self.rx = None
            self.esp.set_rx("", "")
            return
        rx = next((r for r in self.core.cfg.receivers if r.name == name), None)
        if rx is None:
            raise ValueError(f"no receiver named {name!r}; the SX1262 can take: {', '.join(self.choices())}")
        line = config_line(rx)
        self.rx = rx
        log.info("SX1262 receiver: %s → %s", rx.name, line)
        self.esp.set_rx(line, describe(rx))

    def _on_packet(self, pkt: dict):
        rx = self.rx
        if rx is None:
            return
        try:
            frame = to_frame(rx, pkt, self.name)
        except ValueError:
            log.warning("SX1262 packet with bad hex: %r", pkt)
            return
        if rx.protocol == "emax":
            with self._plock:
                p = self._pending
                if p is not None and p.data[:32] == frame.data[:32] and frame.timestamp - p.timestamp < EMAX_TX_S:
                    p.meta["copies"] += 1
                    self.repeats += 1
                    return
                self._flush_locked()
                frame.meta.update(copies=1, copies_bad=0)
                self._pending = frame
            t = threading.Timer(EMAX_TX_S, self._flush, args=(frame,))
            t.daemon = True
            t.start()
            return
        self.packets += 1
        self.core.inject_frame(frame)

    def _flush(self, frame: RxFrame):
        """Timer: the transmission that began with this frame is over (unless already flushed)."""
        with self._plock:
            if self._pending is frame:
                self._flush_locked()

    def _flush_locked(self):
        p, self._pending = self._pending, None
        if p is not None:
            self.packets += 1
            self.core.inject_frame(p)

    def status(self) -> str:
        if not self.rx:
            return "SX1262 receiver off"
        return f"{describe(self.rx)}: {self.packets} packets" + (f" (+{self.repeats} repeats)" if self.repeats else "")
