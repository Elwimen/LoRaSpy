"""
MonitorCore: the flowgraph, the protocol decoders and the node databases, shared by the
text, TUI and GUI front-ends.

Frames arrive from GNU Radio threads and are decoded on one worker thread; front-ends
either register callbacks (text mode) or poll `drain_events` / `take_spectrum` (UIs).
meshsdr.server shares one MonitorCore with other processes; meshsdr.remote.RemoteCore is
the client-side stand-in with the same interface, so GUI, TUI and Wireshark can all run
on one RTL-SDR at once.
"""

import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import crypto
from .bands import Band, band_for, receiver_bands, regulatory_bands
from .config import Config
from .decoder import Decoder, RxFrame
from .formatter import Formatter, summarize
from .lorawan import LoRaWANDecoder
from .meshcore import MeshCoreDB, MeshCoreDecoder
from .nodedb import NodeDB

log = logging.getLogger(__name__)


KEY_ATTRS = ("channels", "private_keys", "public_keys", "meshcore_channels", "meshcore_identities",
             "meshcore_public_keys", "lorawan_sessions", "lorawan_otaa")


def _static_public_keys(cfg: Config) -> dict[int, bytes]:
    """Pinned Meshtastic public keys, plus those of our own nodes (from their private keys)."""
    static_pub = dict(cfg.public_keys)
    for pk in cfg.private_keys:
        static_pub.setdefault(pk.node, crypto.derive_public_key(pk.key))
    return static_pub


@dataclass
class ReceiverStats:
    frames: int = 0
    crc_errors: int = 0
    decrypted: int = 0
    last_snr: float | None = None
    last_rssi: float | None = None       # dBm when calibrated, else dBFS
    last_time: float | None = None
    enabled: bool = True


@dataclass
class Event:
    """One decoded frame as seen by the front-ends."""
    pkt: object
    frame: RxFrame
    seq: int
    received: float = field(default_factory=time.time)


class NullFlowgraph:
    """Stands in for MonitorFlowgraph when there is no RTL-SDR (MonitorCore(no_sdr=True)): the
    decoders still run, on frames injected by other sources (the T3-S3's SX1262). No GNU Radio."""

    class _Spectrum:
        active = False

        def nitems_read(self, _port):
            return 0

        def adc_stats(self) -> dict:
            return {}

    class _Tap:
        def add(self, job):
            raise ValueError("no SDR: nothing to record IQ from")

        def stop_all(self, reason: str = ""):
            pass

    def __init__(self, receivers, sdr):
        self._topo_lock = threading.Lock()
        self.running = False
        self._rtl = None
        self.in_range: set[str] = set()
        self.center_hz = float(sdr.center_frequency_hz or (receivers[0].frequency_hz if receivers else 868e6))
        self.sample_rate = float(sdr.sample_rate)
        self.spectrum = self._Spectrum()
        self.iq_tap = self._Tap()
        self.spectrum_window_gain = 1.0

    def start(self):
        pass

    def stop(self):
        pass

    def wait(self):
        pass

    def close(self):
        pass

    def set_enabled(self, names):
        pass

    def set_center(self, hz):
        raise ValueError("no SDR to tune")

    def channels(self) -> list:
        return []

    def set_channel_frequency(self, receiver, hz):
        raise ValueError("no SDR: channels can't be moved")

    def gain_info(self) -> dict:
        return {"supported": False}

    def set_gain(self, value):
        raise ValueError("no SDR")

    def rebuild_spectrum(self, fft_size, window):
        pass

    def set_spectrum_active(self, on):
        pass


class MonitorCore:
    def __init__(self, cfg: Config, *, iq_file: str | None = None, iq_format: str = "cu8",
                 iq_center_hz: float | None = None, soft_decoding: bool = True,
                 fft_size: int = 1024, realtime: bool = False, iq_loop: bool = False, history: int = 2000,
                 spectrum_window: str = "Blackman-Harris", no_sdr: bool = False):
        self.cfg = cfg
        self.no_sdr = no_sdr      # no RTL-SDR: decoders only, fed by inject_frame (e.g. the SX1262)
        self.node_db = NodeDB(cfg.node_db_file, _static_public_keys(cfg))
        self.mc_db = MeshCoreDB(cfg.node_db_file.replace(".json", "") + "_meshcore.json"
                                if cfg.node_db_file else None, cfg.meshcore_public_keys)
        from .emax import EmaxDecoder
        from .keyfob import KeyfobDecoder
        from .trustedwireless import TrustedWirelessDecoder
        self.decoders = {"meshtastic": Decoder(cfg, self.node_db), "lorawan": LoRaWANDecoder(cfg),
                         "meshcore": MeshCoreDecoder(cfg, self.mc_db), "trustedwireless": TrustedWirelessDecoder(),
                         "keyfob": KeyfobDecoder(), "emax": EmaxDecoder()}
        self.formatter = Formatter("hextext", False, self.node_db, True, True)
        self.bands: list[Band] = receiver_bands(cfg.receivers)
        self.regulatory: list[Band] = regulatory_bands(cfg.region)
        self.stats = {rx.name: ReceiverStats() for rx in cfg.receivers}
        self.protocol_enabled = {p: True for p in {rx.protocol for rx in cfg.receivers}}
        self.totals = {"frames": 0, "crc_err": 0, "decrypted": 0}
        self.per_protocol: dict[str, int] = {}

        self.packets: deque[Event] = deque(maxlen=history)
        self._events: queue.Queue[Event] = queue.Queue()
        self._frames: queue.Queue[RxFrame] = queue.Queue()
        self._seq = 0
        self._lock = threading.Lock()
        self.latest_spectrum: np.ndarray | None = None
        self.spectrum_seq = 0
        # per-consumer detector state: name → [max |X|², sum |X|², count] since that consumer's last take
        self._spec_acc: dict[str, list] = {}
        self._spec_lock = threading.Lock()
        self.callbacks = []   # fn(Event), called on the worker thread
        self.on_change = []   # fn(), after receivers were enabled/disabled or the FFT changed
        self.on_keys = []     # fn(), after keys/channels were edited (keys.jsonc) and reloaded
        self.bands_version = 0
        self._recordings: dict = {}
        self._rec_id = 0
        self.keys_version = 0
        self._reconf_lock = threading.Lock()
        self.server = None    # meshsdr.server.Server when this core is shared

        self._fg_args = dict(iq_file=iq_file, iq_format=iq_format, iq_center_hz=iq_center_hz,
                             soft_decoding=soft_decoding, realtime=realtime, iq_loop=iq_loop)
        self._rebuilding = False
        self.receivers_version = 0
        self.on_rebuild = []  # fn(), after the decoder set changed (flowgraph rebuilt)
        if no_sdr:
            self.tb = NullFlowgraph(cfg.receivers, cfg.sdr)
        else:
            from .flowgraph import MonitorFlowgraph

            self.tb = MonitorFlowgraph(cfg.receivers, cfg.sdr, self._frames.put, iq_file=iq_file,
                                       iq_format=iq_format, iq_center_hz=iq_center_hz, soft_decoding=soft_decoding,
                                       on_spectrum=self._on_spectrum, fft_size=fft_size,
                                       realtime=realtime, iq_loop=iq_loop, spectrum_window=spectrum_window)
        self.center_hz = self.tb.center_hz
        self.sample_rate = self.tb.sample_rate
        self.fft_size = fft_size
        self.window = spectrum_window
        # Decoders start from the persisted "enabled" set (decoders.jsonc); none when it was never set.
        initial = cfg.enabled_decoders if cfg.enabled_decoders is not None else set()
        for name, st in self.stats.items():
            st.enabled = name in initial
        self.tb.set_enabled(initial)
        self.started = time.time()
        self._running = False
        self.finished = threading.Event()   # file source ran out
        self._finite = bool(iq_file) and not iq_loop   # only a non-looping IQ file can end
        self.restarts = 0                               # flowgraph restarts by the watchdog
        self._stop = threading.Event()
        self._worker = threading.Thread(target=self._run, name="decoder", daemon=True)

    # ------------------------------------------------------------------ lifecycle

    def start(self):
        self._running = True
        with self.tb._topo_lock:
            self.tb.running = True
            self.tb.start()
        self._worker.start()
        threading.Thread(target=self._wait_tb, name="tb-wait", daemon=True).start()
        threading.Thread(target=self._watchdog, name="watchdog", daemon=True).start()

    STALL_S = 2.0

    def _watchdog(self):
        """
        Restart the flowgraph when the source stops delivering samples for STALL_S (e.g. a USB
        hiccup of a live SDR). A finite IQ file legitimately stops, so it isn't watched.
        """
        if self._finite or self.no_sdr:
            return
        last, since = None, time.time()
        while not self._stop.wait(0.5):
            if self._rebuilding:
                last, since = None, time.time()
                continue
            try:
                n = self.tb.spectrum.nitems_read(0)   # the tap sees every source sample
            except Exception:
                continue
            if n != last:
                last, since = n, time.time()
                continue
            if time.time() - since < self.STALL_S:
                continue
            log.warning("no samples from the source for %.0f s — restarting the flowgraph", self.STALL_S)
            self.restarts += 1
            with self.tb._topo_lock:
                if self._stop.is_set():
                    break
                self.tb.stop()
                self.tb.wait()
                self.tb.start()
            last, since = None, time.time()

    def _wait_tb(self):
        """Sets `finished` when a non-looping IQ file has been played to the end."""
        if not self._finite:
            return
        tb = self.tb
        tb.wait()
        if self.tb is not tb:                  # replaced by a rebuild, not finished
            return
        if not self._stop.is_set():
            log.info("source finished")
            self.finished.set()

    def stop(self):
        self._stop.set()
        if self.server is not None:
            self.server.stop()
        self.tb.iq_tap.stop_all()      # close running recordings (sidecar written)
        with self.tb._topo_lock:
            self.tb.stop()
            self.tb.wait()
            self.tb.running = False
        self._worker.join(timeout=2)
        while not self._frames.empty():
            self._process(self._frames.get_nowait())
        self.save()

    def set_receivers_enabled(self, names: set[str], persist: bool = False):
        """Enable exactly these receivers; the rest (and filters nobody uses) are gated off (~no CPU).
        With persist=True the choice is saved to decoders.jsonc and restored at the next start."""
        with self._reconf_lock:
            for name, st in self.stats.items():
                st.enabled = name in names
            self.tb.set_enabled(names)
        if persist and self.cfg.source_path is not None:
            try:
                self._decoder_store().set_enabled(n for n in names if n in self.stats)
            except ValueError:
                log.exception("could not save the enabled decoders")
        self._changed()

    def _changed(self):
        for cb in self.on_change:
            try:
                cb()
            except Exception:
                log.exception("change listener failed")

    # ------------------------------------------------------------------ keys and channels (keys.jsonc)

    def _store(self):
        from .keystore import KeyStore

        if self.cfg.source_path is None:
            raise ValueError("no config file: keys can't be edited")
        return KeyStore(self.cfg.source_path)

    def keys_list(self) -> list[dict]:
        return self._store().entries()

    def keys_add(self, kind: str, fields: dict):
        self._store().add(kind, fields)
        self.reload_keys()

    def keys_update(self, kind: str, index: int, fields: dict):
        self._store().update(kind, index, fields)
        self.reload_keys()

    def keys_remove(self, kind: str, index: int):
        self._store().remove(kind, index)
        self.reload_keys()

    def reload_keys(self):
        """Re-read config.jsonc + keys.jsonc and hand the keys to the running decoders. Only the
        key sections are taken over; receivers and SDR settings need a restart."""
        from .config import ConfigError, load_config

        try:
            fresh = load_config(self.cfg.source_path)
        except ConfigError as e:
            raise ValueError(str(e)) from e
        for attr in KEY_ATTRS:
            setattr(self.cfg, attr, getattr(fresh, attr))
        self.node_db.set_static_keys(_static_public_keys(self.cfg))
        self.decoders["meshtastic"].set_keys(self.cfg)
        self.decoders["lorawan"].set_keys(self.cfg)
        self.decoders["meshcore"].set_keys(self.cfg)
        self.keys_version += 1
        log.info("keys reloaded")
        for cb in self.on_keys:
            try:
                cb()
            except Exception:
                log.exception("keys listener failed")

    # ------------------------------------------------------------------ IQ recordings

    def record_iq(self, freq_hz: float | None = None, bw_hz: float | None = None, duration_s: float = 10,
                  fmt: str = "cf32", name: str | None = None) -> dict:
        """Start recording IQ (whole band, or bw_hz around freq_hz) into recordings/ next to the
        config; returns its status. Decoding continues meanwhile."""
        import re

        from .iqrec import IqRecording

        base = (self.cfg.source_path.resolve().parent if self.cfg.source_path else Path.cwd()) / "recordings"
        if name:
            name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name).strip("._") or "recording"
        else:
            f = (freq_hz or self.center_hz) / 1e6
            name = time.strftime("%Y%m%d-%H%M%S") + f"_{f:.4f}MHz" + (f"_{bw_hz / 1e3:g}k" if bw_hz else "_full")
        path = base / (name if name.endswith("." + fmt) else f"{name}.{fmt}")
        g = self.gain_info
        meta = {"source": "LoRaSpy", "tuner_center_hz": self.center_hz, "tuner_sample_rate": self.sample_rate,
                "gain": "AGC" if g.get("mode") == "auto" else g.get("gain"), "supported_gain": g.get("supported")}
        with self._lock:
            self._rec_id += 1
            job = IqRecording(self._rec_id, path, self.center_hz, self.sample_rate, freq_hz, bw_hz,
                              float(duration_s), fmt, meta)
            self._recordings[job.rid] = job
        self.tb.iq_tap.add(job)
        log.info("IQ recording %s: %.4f MHz, %s, %g s → %s", job.rid, job.freq / 1e6,
                 "full band" if bw_hz is None else f"{bw_hz / 1e3:g} kHz", duration_s, path)
        return job.status()

    def recordings(self) -> list[dict]:
        return [j.status() for j in self._recordings.values()]

    # ------------------------------------------------------------------ tuning

    def set_center(self, hz: float):
        """Retune the SDR (shared). Decoders stay on their channels; those outside the new
        window go idle."""
        with self._reconf_lock:
            self.tb.set_center(hz)
            self.center_hz = self.tb.center_hz
        self._changed()

    def channels(self) -> list[dict]:
        """Channel groups (decoders sharing a filter), with frequency, reachable range, configured."""
        return self.tb.channels()

    def set_channel_frequency(self, receiver: str, hz: float) -> list[str]:
        """Move a decoder's channel (all decoders on the same filter move with it). Runtime only:
        config.jsonc is not changed."""
        with self._reconf_lock:
            names = self.tb.set_channel_frequency(receiver, hz)
            self.bands = receiver_bands(self.cfg.receivers)
            self.bands_version += 1
        self._changed()
        return names

    # ------------------------------------------------------------------ decoder set (decoders.jsonc)

    def _decoder_store(self):
        from .decoderstore import DecoderStore

        if self.cfg.source_path is None:
            raise ValueError("no config file: decoders can't be edited")
        return DecoderStore(self.cfg.source_path)

    def decoder_list(self) -> list[dict]:
        """Every decoder with its parameters, origin and which channel it shares."""
        chans = {n: c for c in self.channels() for n in c["receivers"]}
        out = []
        for rx in self.cfg.receivers:
            ch = chans.get(rx.name, {})
            out.append({"name": rx.name, "protocol": rx.protocol, "frequency_hz": rx.frequency_hz, "bw_hz": rx.bw_hz,
                        "sf": rx.sf, "cr": rx.cr, "sync_word": rx.sync_word, "invert_iq": rx.invert_iq,
                        "origin": rx.origin, "spec_index": rx.spec_index, "overridden": rx.overridden,
                        "channel_mates": [n for n in ch.get("receivers", []) if n != rx.name],
                        "spec_mates": [r.name for r in self.cfg.receivers if rx.origin == "added"
                                       and r.spec_index == rx.spec_index and r.name != rx.name]})
        return out

    def decoder_add(self, spec: dict) -> list[str]:
        names = self._decoder_store().add(spec)
        self.rebuild()
        return names

    def decoder_remove(self, name: str) -> list[str]:
        rx = next((r for r in self.cfg.receivers if r.name == name), None)
        if rx is None:
            raise ValueError(f"unknown decoder '{name}'")
        if rx.origin == "added":
            names = self._decoder_store().remove(rx.spec_index)
        else:                                          # config.jsonc: hidden, restored by reset_all
            names = self._decoder_store().remove_config(name)
        self.rebuild()
        return names

    def decoder_reset_all(self) -> str:
        """Drop every UI addition, override and removal and switch all decoders off."""
        self._decoder_store().reset_all()
        self.rebuild()
        self.set_receivers_enabled(set(), persist=False)
        return "reset to the config.jsonc decoders (all idle)"

    def decoder_update(self, name: str, params: dict) -> str:
        """Change a decoder's parameters (persisted in decoders.jsonc). A frequency change of a
        decoder that has its channel filter to itself is applied live; anything else (SF, BW,
        CR, sync word, IQ, or moving one decoder off a shared channel) rebuilds the flowgraph."""
        rx = next((r for r in self.cfg.receivers if r.name == name), None)
        if rx is None:
            raise ValueError(f"unknown decoder '{name}'")
        params = {k: v for k, v in params.items() if getattr(rx, k, None) != v}
        if not params:
            return "unchanged"
        self._decoder_store().set_override(name, params)
        mates = next((c["receivers"] for c in self.channels() if name in c["receivers"]), [name])
        if set(params) == {"frequency_hz"} and mates == [name]:
            try:
                self.set_channel_frequency(name, float(params["frequency_hz"]))
                rx.overridden = True
                return "applied live"
            except ValueError:
                pass                                   # outside the live range: rebuild instead
        self.rebuild()
        return "decoders restarted"

    def decoder_reset(self, name: str) -> str:
        self._decoder_store().reset(name)
        self.rebuild()
        return "decoders restarted"

    def rebuild(self):
        """Restart the radio flowgraph with the current decoder set (config.jsonc + decoders.jsonc).
        Keeps tuning, gain, FFT, spectrum, enabled/disabled choices, statistics and history;
        about a second of samples is lost."""
        import dataclasses
        import gc

        from .config import ConfigError, load_config

        try:
            fresh = load_config(self.cfg.source_path)
        except ConfigError as e:
            raise ValueError(str(e)) from e
        with self._reconf_lock:
            self._rebuilding = True
            try:
                old = self.tb
                enabled_before = self.enabled
                g, center = old.gain_info(), old.center_hz
                spectrum_on = old.spectrum.active
                old.iq_tap.stop_all("stopped: the decoders were reconfigured")
                with old._topo_lock:
                    old.stop()
                    old.wait()
                    old.running = False
                    old.close()                       # release the SDR before opening it again
                old = None
                sdr = self.cfg.sdr
                if g.get("supported"):
                    sdr = dataclasses.replace(sdr, gain="auto" if g["mode"] == "auto" else g["gain"])
                args = self._fg_args

                def build(receivers):
                    if self.no_sdr:
                        return NullFlowgraph(receivers, sdr)
                    from .flowgraph import MonitorFlowgraph

                    for attempt in range(10):         # libusb may need a moment to let go
                        try:
                            return MonitorFlowgraph(receivers, sdr, self._frames.put, on_spectrum=self._on_spectrum,
                                                    fft_size=self.fft_size, spectrum_window=self.window,
                                                    center_hz=None if args["iq_file"] else center, **args)
                        except RuntimeError:
                            if attempt == 9:
                                raise
                            gc.collect()
                            time.sleep(0.3)

                try:
                    tb = build(fresh.receivers)
                except Exception:
                    log.exception("the new decoder set failed to start — restoring the previous one")
                    tb = build(self.cfg.receivers)
                    fresh = self.cfg
                names = {r.name for r in fresh.receivers}
                enabled = enabled_before & names       # keep current choices; new decoders start idle
                tb.set_enabled(enabled)
                tb.spectrum.active = spectrum_on
                self.cfg.receivers = fresh.receivers
                stats = {r.name: self.stats.get(r.name) or ReceiverStats() for r in fresh.receivers}
                for n, st in stats.items():
                    st.enabled = n in enabled
                self.stats = stats                     # swapped whole: readers iterate it unlocked
                for r in fresh.receivers:
                    self.protocol_enabled.setdefault(r.protocol, True)
                self.bands = receiver_bands(fresh.receivers)
                self.bands_version += 1
                self.receivers_version += 1
                with tb._topo_lock:
                    tb.running = True
                    tb.start()
                self.tb = tb
                self.center_hz = tb.center_hz
            finally:
                self._rebuilding = False
        if self._finite:
            threading.Thread(target=self._wait_tb, name="tb-wait", daemon=True).start()
        log.info("decoders reconfigured: %d receivers", len(self.cfg.receivers))
        for cb in self.on_rebuild:
            try:
                cb()
            except Exception:
                log.exception("rebuild listener failed")
        self._changed()

    @property
    def tunable(self) -> bool:
        return self.tb._rtl is not None

    @property
    def in_range(self) -> set[str]:
        return set(self.tb.in_range)

    @property
    def active(self) -> set[str]:
        """Receivers really running: enabled and inside the tuned window."""
        return self.enabled & self.tb.in_range

    @property
    def gain_info(self) -> dict:
        """{'supported', 'mode': 'auto'|'manual', 'gain': dB or None, 'steps': [dB, …]}"""
        return self.tb.gain_info()

    def set_gain(self, value):
        """'auto' (tuner AGC) or dB (snapped to a tuner step). Shared by every front-end."""
        with self._reconf_lock:
            self.tb.set_gain(value)
        self._changed()

    @property
    def adc(self) -> dict:
        """ADC level over the last second: peak_dbfs, clipped, clip_ratio, clipping."""
        return self.tb.spectrum.adc_stats()

    @property
    def enabled(self) -> set[str]:
        return {n for n, st in self.stats.items() if st.enabled}

    @property
    def role(self) -> str:
        n = self.server.client_count if self.server else 0
        role = f"sharing SDR with {n} client{'s' * (n != 1)}" if self.server else "own SDR"
        return role + (f" · {self.restarts} stall restart{'s' * (self.restarts != 1)}" if self.restarts else "")

    def save(self):
        self.node_db.save()
        self.mc_db.save()

    def apply_spectrum(self, fft_size: int, window: str):
        """Change the FFT size or window (name, ui_settings.WINDOWS).
        Shared by everybody looking at this core."""
        with self._reconf_lock:
            if fft_size == self.fft_size and window == self.window:
                return
            self.tb.rebuild_spectrum(fft_size, window)
            self.fft_size = fft_size
            self.window = window
            with self._spec_lock:
                for acc in self._spec_acc.values():
                    acc[:] = [None, None, 0]
            self.latest_spectrum = None
        self._changed()

    @property
    def freq_axis_hz(self) -> np.ndarray:
        n = self.fft_size
        return self.center_hz + (np.arange(n) - n / 2) * self.sample_rate / n

    # ------------------------------------------------------------------ data flow

    def _on_spectrum(self, power: np.ndarray):
        """power: (k, fft_size) |X|² frames covering every sample since the previous call."""
        mx, sm, n = power.max(axis=0), power.sum(axis=0), len(power)
        with self._spec_lock:
            for acc in self._spec_acc.values():
                if acc[0] is None or len(acc[0]) != len(mx):
                    acc[:] = [mx.copy(), sm.copy(), n]
                else:
                    np.maximum(acc[0], mx, out=acc[0])
                    acc[1] += sm
                    acc[2] += n
        self.latest_spectrum = self.to_dbfs(mx)
        self.spectrum_seq += 1

    def to_dbfs(self, power: np.ndarray) -> np.ndarray:
        return 10 * np.log10(power / self.tb.spectrum_window_gain + 1e-20)

    def take_spectrum(self, consumer: str, detector: str = "peak") -> np.ndarray | None:
        """
        dBFS spectrum over everything received since this consumer's previous call, using a
        peak (max) or mean detector — as SDRangel/SDR# do per display frame. None if no data.
        """
        with self._spec_lock:
            acc = self._spec_acc.get(consumer)
            if acc is None:
                acc = self._spec_acc[consumer] = [None, None, 0]
                first = len(self._spec_acc) == 1
            else:
                first = False
        if first:
            self.tb.set_spectrum_active(True)   # the FFT runs only while someone looks
        with self._spec_lock:
            if acc[0] is None or acc[2] == 0:
                return None
            mx, sm, n = acc
            acc[:] = [None, None, 0]
        return self.to_dbfs(mx if detector == "peak" else sm / n)

    def release_spectrum(self, *consumers: str):
        """Forget these spectrum consumers; the FFT stops when none are left."""
        with self._spec_lock:
            for c in consumers:
                self._spec_acc.pop(c, None)
            idle = not self._spec_acc
        if idle:
            self.tb.set_spectrum_active(False)

    # ------------------------------------------------------------------ rendering (same API as RemoteCore)

    def summarize(self, ev: Event) -> dict:
        return summarize(ev.pkt, self.node_db)

    def details(self, ev: Event) -> str:
        return self.formatter.format(ev.pkt)

    @staticmethod
    def to_json(ev: Event) -> str:
        return Formatter.to_json(ev.pkt)

    @staticmethod
    def record(ev: Event) -> tuple[float, bytes, str]:
        from .pcap import record

        return record(ev.pkt)

    def _run(self):
        last_save = time.time()
        while not self._stop.is_set():
            try:
                frame = self._frames.get(timeout=0.25)
            except queue.Empty:
                frame = None
            if frame is not None:
                self._process(frame)
            if time.time() - last_save > 30:
                self.save()
                last_save = time.time()

    def _process(self, frame: RxFrame):
        st = self.stats.get(frame.receiver)
        if st is not None and not st.enabled:
            return
        if not self.protocol_enabled.get(frame.protocol, True):
            return
        pkt = self.decoders[frame.protocol].decode(frame)
        with self._lock:
            self._seq += 1
            ev = Event(pkt, frame, self._seq)
            self.totals["frames"] += 1
            self.per_protocol[frame.protocol] = self.per_protocol.get(frame.protocol, 0) + 1
            if not frame.crc_ok:
                self.totals["crc_err"] += 1
            if pkt.decrypted:
                self.totals["decrypted"] += 1
            if st is not None:
                st.frames += 1
                st.crc_errors += not frame.crc_ok
                st.decrypted += bool(pkt.decrypted)
                st.last_snr, st.last_time = frame.snr_db, frame.timestamp
                st.last_rssi = frame.rssi_dbm if frame.rssi_dbm is not None else frame.rssi_dbfs
            self.packets.append(ev)
        self._events.put(ev)
        for cb in self.callbacks:
            try:
                cb(ev)
            except Exception:
                log.exception("packet callback failed")

    def inject_frame(self, frame: RxFrame):
        """A frame demodulated elsewhere (the T3-S3's SX1262): decoded like the RTL-SDR's own."""
        self._frames.put(frame)

    def drain_events(self, limit: int = 500) -> list[Event]:
        out = []
        while len(out) < limit:
            try:
                out.append(self._events.get_nowait())
            except queue.Empty:
                break
        return out

    def band_for(self, frame: RxFrame) -> Band | None:
        return band_for(self.bands, frame)
