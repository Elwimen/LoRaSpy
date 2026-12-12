"""
Decoder for Emax-protocol 433.92 MHz weather sensors (receiver: emax_rx.py), e.g. the Lidl
TRONIC / Auriol HG11911 multisensor (rtl_433 model "Emax-EM3551H").

The layout follows rtl_433's src/devices/emax.c (decoder 215), checked against that decoder's
output for one Lidl station (December 2026). After the sync word CA CA 54 come 32 bytes
(33 with the trailing counter):

    offset  field
    0       0xAA
    1       bits 7–4: kind (0 = rain/wind station, else temperature/humidity sensor)
            bits 3–0: channel (4 for the station)
    2–3     12-bit ID (byte 2, high nibble of byte 3)
    3       bit 3: battery low, bit 2: pairing button
    31      checksum: sum of bytes 0–30, mod 256

Station (kind 0), most values sent +1 per byte (0x01 = 0):
    4–5     temperature, 12 bits: °F × 10 + 900
    6       humidity, %
    7–8     average wind, 0.2 km/h steps
    9–10    wind direction, degrees (9 bits)
    11–12   rain total, 0.2 mm steps
    29      0x16: model with gust (byte 16 = gust × 1.5 km/h)
            0x17: model with UV (byte 13, 5 bits) and light (bytes 14–15: bit 15 ×10, 15 bits lux)
    30      counter, +1 per transmission (byte 32 = byte 30 + 1)

Temperature/humidity sensor (kind ≠ 0): temperature in nibbles 4.lo, 5.hi, 6.lo (°F × 10 + 900),
humidity in byte 7, unused bytes 0xAA.
"""

import time
from dataclasses import dataclass, field

from .decoder import RxFrame

FRAME_LEN = 32               # bytes after the sync word up to the checksum
STATION_GUST, STATION_UV = 0x16, 0x17
MAX_RAIN_STEP_MM = 50.0      # a bigger jump in one transmission is a reset, not rain


def checksum_ok(b: bytes) -> bool:
    return len(b) >= FRAME_LEN and sum(b[:FRAME_LEN - 1]) & 0xFF == b[FRAME_LEN - 1]


def _m1(x: int) -> int:
    """Station bytes are sent +1 (0x01 = 0, 0x00 = 255)."""
    return (x - 1) & 0xFF


def f_to_c(f: float) -> float:
    return (f - 32) / 1.8


@dataclass
class Station:
    label: str
    key: tuple
    model: str
    frames: int = 0
    first: float = 0.0
    last: float = 0.0
    last_counter: int | None = None
    rain_start_mm: float | None = None
    last_rain_mm: float | None = None
    values: dict = field(default_factory=dict)


@dataclass
class EmaxPacket:
    frame: RxFrame
    protocol: str = "emax"
    kind: str = ""               # "station", "sensor" or "unknown"
    model: str = ""
    station: str = ""            # W1, W2, … in order of appearance
    device_id: int | None = None
    channel: int | None = None
    battery_ok: bool | None = None
    pairing: bool = False
    counter: int | None = None
    counter_step: int | None = None   # transmissions since the station's previous one (1 = none missed)
    values: dict = field(default_factory=dict)   # temperature_C, humidity, wind_avg_km_h, …
    checksum_ok: bool = False
    decrypted: bool = False
    duplicate: int = 0
    error: str | None = None
    notes: list = field(default_factory=list)


def parse(b: bytes) -> tuple[str, str, dict]:
    """(kind, model, values) of a 32/33-byte frame whose checksum is already known to be good."""
    kind = b[1] >> 4
    if kind != 0:
        raw = ((b[4] & 0x0F) << 8) | (b[5] & 0xF0) | (b[6] & 0x0F)
        temp_f = (raw - 900) * 0.1
        return "sensor", "Altronics-X7064", {"temperature_C": round(f_to_c(temp_f), 2),
                                             "temperature_F": round(temp_f, 1), "humidity": b[7]}
    temp_f = ((((b[4] & 0x0F) << 8) | b[5]) - 900) * 0.1
    v = {"temperature_C": round(f_to_c(temp_f), 2), "temperature_F": round(temp_f, 1), "humidity": b[6],
         "wind_avg_km_h": round(((_m1(b[7]) << 8) | _m1(b[8])) * 0.2, 1),
         "wind_dir_deg": ((_m1(b[9]) & 0x0F) << 8) | _m1(b[10]),
         "rain_mm": round(((_m1(b[11]) << 8) | _m1(b[12])) * 0.2, 1)}
    if b[29] == STATION_GUST:
        v["wind_max_km_h"] = round(b[16] / 1.5, 1)
        return "station", "Emax-EM3551H", v
    if b[29] == STATION_UV:
        tag = (_m1(b[13]) & 0xC0) >> 6
        if tag == 3:
            return "station", "IMETEO-X6", v
        lux_hi, lux_lo = _m1(b[14]), _m1(b[15])
        lux = ((lux_hi & 0x7F) << 8) | lux_lo
        v["uvi"] = _m1(b[13]) & 0x1F
        v["light_lux"] = lux * 10 if lux_hi & 0x80 else lux
        return "station", "Emax-W6", v
    return "unknown", "Emax station?", v


class EmaxDecoder:
    def __init__(self, *_):
        self.stations: dict[tuple, Station] = {}

    def decode(self, frame: RxFrame) -> EmaxPacket:
        b = frame.data
        pkt = EmaxPacket(frame=frame)
        if len(b) < FRAME_LEN:
            pkt.kind, pkt.error = "unknown", f"frame too short ({len(b)} bytes)"
            return pkt
        pkt.checksum_ok = checksum_ok(b)
        pkt.channel = b[1] & 0x0F
        pkt.device_id = (b[2] << 4) | (b[3] >> 4)
        pkt.battery_ok = not b[3] & 0x08
        pkt.pairing = bool(b[3] & 0x04)
        if not pkt.checksum_ok:
            pkt.kind, pkt.error = "unknown", "checksum mismatch: contents unreliable"
            return pkt                      # corrupted bits must not create stations
        pkt.kind, pkt.model, pkt.values = parse(b)
        if pkt.kind == "unknown":
            pkt.notes.append(f"byte 29 = 0x{b[29]:02x}: neither the gust (0x16) nor the UV/light (0x17) "
                             "station variant; wind/rain/temperature decoded as for those")
        if pkt.kind != "sensor":
            pkt.counter = b[30]
        if pkt.pairing:
            pkt.notes.append("pairing button pressed")
        if not pkt.battery_ok:
            pkt.notes.append("battery low")

        t = frame.timestamp
        key = (b[1] >> 4, pkt.channel, pkt.device_id)
        st = self.stations.get(key)
        if st is None:
            st = Station(f"W{len(self.stations) + 1}", key, pkt.model, first=t)
            self.stations[key] = st
        pkt.station = st.label
        st.frames += 1
        st.last = t
        st.model = pkt.model
        st.values = dict(pkt.values)
        if pkt.counter is not None:
            if st.last_counter is not None:
                pkt.counter_step = (pkt.counter - st.last_counter) % 256
                if pkt.counter_step == 0:
                    pkt.notes.append("counter did not advance")
                elif pkt.counter_step > 1:
                    pkt.notes.append(f"{pkt.counter_step - 1} transmission(s) not received since the last one")
            st.last_counter = pkt.counter
        rain = pkt.values.get("rain_mm")
        if rain is not None:
            if st.last_rain_mm is not None and not 0 <= rain - st.last_rain_mm <= MAX_RAIN_STEP_MM:
                pkt.notes.append(f"rain total jumped {st.last_rain_mm:g} → {rain:g} mm (sensor reset?)")
                st.rain_start_mm = rain
            if st.rain_start_mm is None:
                st.rain_start_mm = rain
            st.last_rain_mm = rain
            pkt.values["rain_since_start_mm"] = round(rain - st.rain_start_mm, 1)
        return pkt

    def summary(self) -> list[dict]:
        now = time.time()
        return [{"station": s.label, "model": s.model, "kind": s.key[0], "channel": s.key[1], "id": s.key[2],
                 "frames": s.frames, "counter": s.last_counter, **s.values, "last_seen_s": round(now - s.last, 1)}
                for s in self.stations.values()]
