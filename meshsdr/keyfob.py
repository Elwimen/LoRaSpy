"""
Decoder for a 433.92 MHz 2-FSK key fob (receiver: keyfob_rx.py).

The layout was worked out from captures of one 4-button remote (October 2026): field names
come from which bits changed between presses, not from a specification.

Long packet, 13 bytes, sent 4 times at the start of every press:

    offset size field
    0      1    type 0x26
    1      4    device ID (constant per fob)
    5      2    bits 11–8: button, one-hot (0x0800 = 1, 0x0400 = 2, 0x0200 = 3, 0x0100 = 4)
                bits 7–2:  frame number within the press (1–4; the short packets continue it)
                bits 1–0:  0 (1 in short packets)
    7      1    press counter, +1 per press, shared by all buttons
    8      4    hopping code: changes completely every press and is no linear function of
                counter and button (looks encrypted). Bits 7, 5, 3, 2 of byte 8 never changed
    12     1    XOR of bytes 0–11

Short packets (type 0x2a, every ~70 ms while the button is held) and the release packet
(type 0x2c, button bits cleared) carry bytes 0–6 of the same layout; the bits after them
(a check value?) are not understood.
"""

import time
from dataclasses import dataclass, field
from functools import reduce

from .decoder import RxFrame

TYPE_LONG, TYPE_SHORT, TYPE_RELEASE = 0x26, 0x2A, 0x2C
LONG_LEN = 13                # bytes
SHORT_LEN = 7                # bytes understood in short / release packets
BUTTONS = {0x0800: 1, 0x0400: 2, 0x0200: 3, 0x0100: 4}
SEEN_CODES = 4096            # (device, counter, hop) remembered for replay detection


def checksum_ok(data: bytes) -> bool:
    return len(data) >= LONG_LEN and reduce(lambda a, b: a ^ b, data[:LONG_LEN - 1], 0) == data[LONG_LEN - 1]


def buttons_of(word: int) -> list[int]:
    return [n for bit, n in sorted(BUTTONS.items(), reverse=True) if word & bit]


@dataclass
class Fob:
    label: str
    device_id: str
    presses: int = 0
    last_counter: int | None = None
    first: float = 0.0
    last: float = 0.0
    buttons: dict = field(default_factory=dict)     # button → presses


@dataclass
class KeyfobPacket:
    frame: RxFrame
    protocol: str = "keyfob"
    kind: str = ""               # "press", or "partial" when no long packet came through
    fob: str = ""                # F1, F2, … in order of appearance
    device_id: str = ""
    buttons: list = field(default_factory=list)
    frame_no: int | None = None
    counter: int | None = None
    counter_step: int | None = None   # counter − the fob's previous one (mod 256); 1 = no press missed
    hop: str = ""
    checksum_ok: bool = False
    replay: bool = False         # this exact counter + hopping code was received before
    decrypted: bool = False
    duplicate: int = 0
    error: str | None = None
    notes: list = field(default_factory=list)

    @property
    def button(self) -> str:
        return "+".join(map(str, self.buttons)) or "none"


class KeyfobDecoder:
    def __init__(self, *_):
        self.fobs: dict[str, Fob] = {}
        self._seen: dict[tuple, float] = {}

    def decode(self, frame: RxFrame) -> KeyfobPacket:
        d = frame.data
        pkt = KeyfobPacket(frame=frame)
        if len(d) < SHORT_LEN:
            pkt.kind, pkt.error = "partial", f"packet too short ({len(d)} bytes)"
            return pkt
        long = d[0] == TYPE_LONG and len(d) >= LONG_LEN
        pkt.kind = "press" if long else "partial"
        pkt.device_id = d[1:5].hex()
        word = int.from_bytes(d[5:7], "big")
        pkt.buttons = buttons_of(word)
        pkt.frame_no = (word >> 2) & 0x3F
        if not long:
            pkt.notes.append("only short/release packets received: no counter or hopping code")
        else:
            pkt.checksum_ok = checksum_ok(d)
            pkt.counter, pkt.hop = d[7], d[8:12].hex()
            if not pkt.checksum_ok:
                pkt.error = "checksum mismatch: contents unreliable"
        if long and not pkt.checksum_ok:
            return pkt                      # don't let corrupted bits create fobs or move counters
        fob = self.fobs.get(pkt.device_id)
        t = frame.timestamp
        if fob is None:
            fob = Fob(f"F{len(self.fobs) + 1}", pkt.device_id, first=t)
            self.fobs[pkt.device_id] = fob
        pkt.fob = fob.label
        fob.presses += 1
        fob.last = t
        for b in pkt.buttons:
            fob.buttons[b] = fob.buttons.get(b, 0) + 1
        if pkt.counter is not None:
            key = (pkt.device_id, pkt.counter, pkt.hop)
            if key in self._seen:
                pkt.replay = True
                pkt.notes.append("this counter and hopping code were received before: replayed transmission?")
            else:
                self._seen[key] = t
                if len(self._seen) > SEEN_CODES:
                    del self._seen[next(iter(self._seen))]
            if fob.last_counter is not None and not pkt.replay:
                pkt.counter_step = (pkt.counter - fob.last_counter) % 256
                if pkt.counter_step == 0:
                    pkt.notes.append("counter did not advance (new hopping code)")
                elif pkt.counter_step > 1:
                    pkt.notes.append(f"{pkt.counter_step - 1} press(es) not received since the last one")
            if not pkt.replay:
                fob.last_counter = pkt.counter
        if len(pkt.buttons) > 1:
            pkt.notes.append("several button bits set")
        return pkt

    def summary(self) -> list[dict]:
        now = time.time()
        return [{"fob": f.label, "device_id": f.device_id, "presses": f.presses, "counter": f.last_counter,
                 "buttons": dict(sorted(f.buttons.items())), "last_seen_s": round(now - f.last, 1)}
                for f in self.fobs.values()]
