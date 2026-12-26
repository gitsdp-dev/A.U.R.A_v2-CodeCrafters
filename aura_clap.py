"""
aura_clap.py — Double-Clap Wake Detection & Transient DSP for A.U.R.A. v2

Pure-numpy transient classifier that subscribes to existing audio streams
(no competing audio device streams).

Strict Clap-Only Wake & Anti-False-Trigger Discrimination
---------------------------------------------------------
Mechanical clicks (keyboard, mouse), mouse movements/scrapes, desk thumps,
speech syllables, finger snaps, and pen clicks produce transients that can fool
naive peak/SNR detectors. This detector uses multi-layer discrimination to wake
ONLY on deliberate human hand claps:

  1. OS input guard      - Continuously samples keyboard/mouse activity on each
                           audio frame so later key-ups or mouse jitter cannot
                           overwrite the input timestamp before classification.
                           Rejects any sound near keyboard/mouse activity.
  2. Pre-emphasized DSP  - Uses sample-rate-scaled pre-emphasis (268 Hz corner)
                           to suppress low-frequency desk thumps, footsteps,
                           handling noise, and CPU fan rumble.
  3. Strict envelope     - Fast attack (<=14 ms), impulsive crest factor (>=2.6),
                           clap duration (3.5-44 ms; up to 52 ms for sharp-attack
                           reverberant room claps), and clean exponential decay.
                           Rejects ultra-short switch clicks (<3.5 ms) and
                           sustained speech, rubs, scrapes, and movements.
  4. Clap body spectrum  - Verifies broadband noise character (spectral flatness
                           including the 400-4500 Hz core band) and real palm /
                           cavity body resonance (500-3000 Hz, centered around
                           typical 1000-2000 Hz claps), rejecting tonal beeps /
                           whistles, sub-clap thumps (<450 Hz), high switch
                           clicks (>4000 Hz), and snaps/pen clicks (2600-5000 Hz).
  5. Isolation & integrity - First clap requires preceding quiet (0.35 s) and
                           low recent transient density. Decaying reverb tails
                           from a clap are suppressed so they cannot abort the
                           pair; any non-clap transient between two claps
                           immediately aborts the pair.
  6. Pair consistency    - Both claps must occur within 0.15-0.90 s with
                           matching loudness (0.24-4.2x) and duration (<=34 ms).
  7. Adaptive floor      - Dynamic noise tracking scales thresholds with room
                           ambient noise.

Wake pattern
------------
  * Two deliberate claps 0.15-0.90 s apart.
  * Emits ``double_clap_detected`` and ``wake_detected("double_clap")``.
"""

from __future__ import annotations

import logging
import math
import re
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Deque, List, Optional

import numpy as np
from PyQt6.QtCore import QObject, pyqtSignal

_LOG = logging.getLogger("aura.clap")

# ── "AURA, You Up?" voice wake upgrade ──────────────────────────────────────
YOU_UP_REPLY = "As Always, Waiting For Your Commands, Sir"

_YOU_UP_PATTERN = re.compile(
    r"\b(?:hey\s+|hi\s+|ok\s+|okay\s+)?"
    r"(?:aura|ora|orra|aurora|a\s*\.?\s*u\s*\.?\s*r\s*\.?\s*a\.?)"
    r"\s*[,.;:!?-]*\s*(?:are\s+)?(?:you|u)\s+up\b"
    r"(?!\s+(?:for|to|date)\b)",
    re.IGNORECASE,
)

_YOU_UP_PREFIX_PATTERN = re.compile(
    r"\b(?:hey\s+|hi\s+|ok\s+|okay\s+)?"
    r"(?:aura|ora|orra|aurora|a\s*\.?\s*u\s*\.?\s*r\s*\.?\s*a\.?)"
    r"\s*[,.;:!?-]*(?:\s+(?:are|you|u|are\s+you|are\s+u))?\s*$",
    re.IGNORECASE,
)


def is_you_up_phrase(text: str) -> bool:
    """Return True when text matches the 'AURA, You Up?' wake command."""
    return bool(_YOU_UP_PATTERN.search(str(text or "")))


def is_you_up_partial_prefix(text: str) -> bool:
    """Return True if a streaming transcript could still complete into 'AURA, You Up?'."""
    return bool(_YOU_UP_PREFIX_PATTERN.search(str(text or "").strip()))


# ── "Wake Up, Daddy's Home" voice wake phrase ───────────────────────────────
DADDYS_HOME_REPLY = "Welcome Home, Sir"

_DADDYS_HOME_PATTERN = re.compile(
    r"\b(?:(?:hey\s+|hi\s+|ok\s+|okay\s+)?"
    r"(?:aura|ora|orra|aurora|a\s*\.?\s*u\s*\.?\s*r\s*\.?\s*a\.?)"
    r"\s*[,.;:!?-]*\s*)?"
    r"wake\s+up\s*[,.;:!?-]*\s*dadd(?:y\s*'?\s*s|y\s+is|ys|y)\s+home\b",
    re.IGNORECASE,
)

_DADDYS_HOME_PREFIX_PATTERN = re.compile(
    r"^(?:(?:hey\s+|hi\s+|ok\s+|okay\s+)?"
    r"(?:aura|ora|orra|aurora|a\s*\.?\s*u\s*\.?\s*r\s*\.?\s*a\.?)"
    r"\s*[,.;:!?-]*\s*)?"
    r"wake(?:\s+up(?:\s*[,.;:!?-]*\s*dadd(?:y(?:\s*'?\s*s|\s+is)?|ys))?)?\s*$",
    re.IGNORECASE,
)


def is_daddys_home_phrase(text: str) -> bool:
    """Return True when text matches the 'Wake Up, Daddy's Home' wake phrase."""
    return bool(_DADDYS_HOME_PATTERN.search(str(text or "")))


def is_daddys_home_partial_prefix(text: str) -> bool:
    """Return True if a streaming transcript could still complete into 'Wake Up, Daddy's Home'."""
    return bool(_DADDYS_HOME_PREFIX_PATTERN.search(str(text or "").strip()))

# ── DSP constants ───────────────────────────────────────────────────────────
_BLOCK_MS = 2.0            # analysis block length
_EVENT_MS = 52.0           # observation window after an onset
_PRE_EMPH_16K = 0.90       # pre-emphasis coefficient at 16 kHz (scaled for other rates)
_WARMUP_BLOCKS = 250       # ~0.5 s of noise-floor calibration, no detections
_REFRACTORY_S = 0.095      # ignore re-triggers inside one clap's reverb (> _EVENT_MS)
_TAIL_TAU_S = 0.045        # decay time constant for suppressing reverb-tail ripples
_TAIL_MAX_S = 0.28         # max window for reverb-tail suppression after a strong transient
_PRE_QUIET_S = 0.35        # required quiet before the first clap
_MAX_RECENT_TRANSIENTS = 2 # max non-weak transients in 2.0 s before the 1st clap

_DEFAULTS = {
    "enabled": True,
    "allow_in_foreground": False,
    "snap_enabled": False,
    "input_guard": True,
    "input_guard_ms": 280,   # Keyboard/mouse input window (absorbs audio driver latency)
    "min_gap_s": 0.15,       # Min gap (150 ms) - excludes double-clicks & key bounces
    "max_gap_s": 0.90,       # Max gap (900 ms) - deliberate double-clap window
    "cooldown_s": 2.0,
    "debug": False,
}


# ── Keyboard / mouse activity (OS level) ────────────────────────────────────
def _system_idle_seconds() -> Optional[float]:
    """Seconds since the last keyboard/mouse input, or None if unknown."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        tick = ctypes.windll.kernel32.GetTickCount()
        return ((tick - info.dwTime) & 0xFFFFFFFF) / 1000.0
    except Exception:
        return None


@dataclass
class _Candidate:
    onset: int            # absolute sample index of the onset block
    wall: float           # estimated monotonic wall time of the onset
    floor_ac: float       # full-band AC noise floor at onset
    floor_pre: float      # pre-emphasized noise floor at onset
    rms_ac: List[float]
    rms_pre: List[float]
    peak: List[float]


@dataclass
class _Event:
    t: float              # onset time on the stream's sample clock (s)
    kind: str             # "clap" | "weak" | "rejected"
    peak: float
    snr: float
    dur_ms: float = 0.0
    reason: str = ""
    info: str = ""


class ClapDetector(QObject):
    """
    Subscribes to audio frames from the active microphone stream and emits
    double_clap_detected when a double clap is heard.
    """

    double_clap_detected = pyqtSignal()      # wake (double clap)
    single_clap_detected = pyqtSignal()      # first clap of a possible pair
    wake_detected = pyqtSignal(str)          # "double_clap"

    def __init__(
        self,
        sensitivity: float = 0.65,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._sensitivity = float(np.clip(sensitivity, 0.1, 1.0))
        self._enabled = True
        self._is_away_cb: Callable[[], bool] | None = None
        self._is_foreground_cb: Callable[[], bool] | None = None
        self._input_idle_cb: Callable[[], Optional[float]] | None = None

        self._lock = threading.Lock()
        self._cfg: dict = dict(_DEFAULTS)
        self._cfg_ts = -10.0
        self._cfg_sens_seen: Optional[float] = None
        self._p: dict = {}

        self._sr = 0
        self._pre_emph = _PRE_EMPH_16K
        self._blk = 32
        self._event_blocks = 26
        self._cooldown_until = 0.0
        self._events: Deque[_Event] = deque()
        self._hist_pre: Deque[float] = deque(maxlen=8)
        self._input_times: Deque[float] = deque(maxlen=64)
        self._reset_stream()

    # ── properties / callbacks ──────────────────────────────────────────────
    @property
    def sensitivity(self) -> float:
        return self._sensitivity

    @sensitivity.setter
    def sensitivity(self, val: float) -> None:
        self._sensitivity = float(np.clip(val, 0.1, 1.0))

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, val: bool) -> None:
        val = bool(val)
        if val and not self._enabled:
            with self._lock:
                self._reset_stream()  # stale audio must not leak in
        self._enabled = val

    def set_away_callback(self, cb: Callable[[], bool]) -> None:
        """Callback returning True if user is in Away Mode / screen is locked."""
        self._is_away_cb = cb

    def set_foreground_callback(self, cb: Callable[[], bool]) -> None:
        """Callback returning True if main window is already foreground and active."""
        self._is_foreground_cb = cb

    def set_input_activity_callback(self, cb: Callable[[], Optional[float]]) -> None:
        """
        Callback returning seconds since the last keyboard/mouse input (or None).
        Only needed on non-Windows platforms; Windows uses GetLastInputInfo.
        """
        self._input_idle_cb = cb

    # ── public API ──────────────────────────────────────────────────────────
    def process_pcm_frame(self, pcm_data: bytes | np.ndarray, sample_rate: int = 16000) -> bool:
        """
        Process a short 16-bit PCM buffer (typically 20 ms - 100 ms).
        Returns True if a wake gesture (double clap / snap) fired on this frame.
        """
        if not self._enabled:
            return False
        cfg = self._config()
        if not cfg.get("enabled", True):
            return False
        samples = self._to_float(pcm_data)
        if samples is None or sample_rate < 8000:
            return False
        with self._lock:
            try:
                return self._process_locked(samples, int(sample_rate), cfg)
            except Exception:  # never let DSP errors kill the audio thread
                _LOG.exception("Clap detector error; resetting state")
                self._reset_stream()
                return False

    def stop(self) -> None:
        """Reset all state."""
        with self._lock:
            self._reset_stream()
            self._cooldown_until = 0.0

    # ── config ──────────────────────────────────────────────────────────────
    def _config(self) -> dict:
        now = time.monotonic()
        if now - self._cfg_ts > 1.0:
            cfg = dict(_DEFAULTS)
            try:
                from memory.config_manager import get_clap_config
                cfg.update(get_clap_config() or {})
            except Exception:
                pass
            if "sensitivity" in cfg:
                cfg_sens = float(np.clip(cfg["sensitivity"], 0.1, 1.0))
                if self._cfg_sens_seen is not None and cfg_sens != self._cfg_sens_seen:
                    self._sensitivity = cfg_sens
                self._cfg_sens_seen = cfg_sens
            self._cfg, self._cfg_ts = cfg, now
        return self._cfg

    def _build_params(self, cfg: dict) -> dict:
        sens = self._sensitivity
        return {
            # Even at sensitivity=1.0, require clear transient loudness and SNR
            "snr": 2.2 + (1.0 - sens) * 2.2,
            "peak_min": 550.0 + (1.0 - sens) * 1650.0,
            "min_gap": float(cfg.get("min_gap_s", 0.15)),
            "max_gap": float(cfg.get("max_gap_s", 0.90)),
            "cooldown": float(cfg.get("cooldown_s", 2.0)),
            "snap": bool(cfg.get("snap_enabled", False)),
            "guard": bool(cfg.get("input_guard", True)),
            "guard_s": float(cfg.get("input_guard_ms", 280)) / 1000.0,
            "fg": bool(cfg.get("allow_in_foreground", False)),
            "debug": bool(cfg.get("debug", False)),
        }

    # ── state ───────────────────────────────────────────────────────────────
    def _reset_stream(self) -> None:
        self._buf = np.zeros(0, dtype=np.float32)
        self._buf_start = 0
        self._next_block = 0
        self._prev_sample = 0.0
        self._last_frame_wall = 0.0
        self._hist_pre.clear()
        self._input_times.clear()
        self._cand: Optional[_Candidate] = None
        self._refractory_until = 0
        self._tail_onset = 0
        self._tail_peak_rms = 0.0
        self._blocks_seen = 0
        self._floor_ac = 30.0
        self._floor_pre = 30.0
        self._floor = 30.0
        self._first: Optional[_Event] = None
        self._events.clear()

    @staticmethod
    def _to_float(pcm: bytes | np.ndarray) -> Optional[np.ndarray]:
        if isinstance(pcm, (bytes, bytearray, memoryview)):
            if len(pcm) < 64:
                return None
            n = len(pcm) // 2
            a = np.frombuffer(pcm, dtype=np.int16, count=n).astype(np.float32)
        elif isinstance(pcm, np.ndarray):
            a = pcm
            if a.ndim > 1:
                a = a.reshape(a.shape[0], -1).mean(axis=1)
            is_float = pcm.dtype.kind == "f"
            a = a.astype(np.float32, copy=False)
            if is_float and a.size and float(np.max(np.abs(a))) <= 1.5:
                a = a * 32768.0  # normalised float PCM -> int16 scale
        else:
            return None
        return a if a.size >= 32 else None

    # ── OS input activity sampling ──────────────────────────────────────────
    def _poll_input_time(self, now: float) -> Optional[float]:
        try:
            idle = self._input_idle_cb() if self._input_idle_cb else _system_idle_seconds()
        except Exception:
            idle = None
        if idle is None:
            return None
        idle_s = max(0.0, float(idle))
        t_in = now - idle_s
        while self._input_times and now - self._input_times[0] > 2.5:
            self._input_times.popleft()
        if idle_s <= 2.5:
            if not self._input_times or abs(t_in - self._input_times[-1]) > 0.005:
                self._input_times.append(t_in)
        return t_in

    # ── main pipeline ───────────────────────────────────────────────────────
    def _process_locked(self, samples: np.ndarray, sr: int, cfg: dict) -> bool:
        if sr != self._sr:
            self._reset_stream()
            self._sr = sr
            self._pre_emph = float(_PRE_EMPH_16K ** (16000.0 / float(sr)))
            self._blk = max(16, int(round(sr * _BLOCK_MS / 1000.0)))
            self._event_blocks = max(8, int(round(_EVENT_MS / _BLOCK_MS)))
        self._p = self._build_params(cfg)

        now = time.monotonic()
        if self._last_frame_wall > 0.0 and (now - self._last_frame_wall) > 1.5:
            # Stream paused/restarted: discard stale partial candidates and pairs
            self._cand = None
            self._first = None
            self._tail_peak_rms = 0.0
            self._hist_pre.clear()
            self._prev_sample = 0.0
        self._last_frame_wall = now

        if self._p["guard"]:
            self._poll_input_time(now)

        self._buf = np.concatenate((self._buf, samples))
        end = self._buf_start + self._buf.size
        blk = self._blk
        fired = False

        nb = (end - self._next_block) // blk
        if nb > 0:
            s = self._next_block - self._buf_start
            seg = self._buf[s:s + nb * blk]
            ext = np.concatenate((np.array([self._prev_sample], np.float32), seg))
            y = (ext[1:] - self._pre_emph * ext[:-1]).reshape(nb, blk)
            xb = seg.reshape(nb, blk)
            xb = xb - xb.mean(axis=1, keepdims=True)
            rms_ac = np.sqrt(np.mean(xb * xb, axis=1))
            rms_pre = np.sqrt(np.mean(y * y, axis=1))
            peaks = np.max(np.abs(xb), axis=1)
            self._prev_sample = float(seg[-1])
            for i in range(nb):
                start = self._next_block + i * blk
                wall = now - (end - start) / float(sr)
                if self._on_block(
                    start, wall, float(rms_ac[i]), float(rms_pre[i]), float(peaks[i])
                ):
                    fired = True
            self._next_block += nb * blk

        if self._tick(end / float(sr)):
            fired = True

        # keep ~0.5 s of raw audio for spectral analysis
        keep = int(sr * 0.5)
        drop = self._buf.size - keep
        if drop > 0:
            self._buf = self._buf[drop:]
            self._buf_start += drop
        return fired

    @staticmethod
    def _update_floor(floor: float, rms: float, warm: bool) -> float:
        if warm:
            floor = 0.98 * floor + 0.02 * rms
        elif rms < floor:
            floor = 0.90 * floor + 0.10 * rms          # drops fast
        elif rms < floor * 2.0:
            floor = 0.995 * floor + 0.005 * rms        # follows slowly
        else:
            floor += 0.0005 * (rms - floor)            # very slow rise
        return float(np.clip(floor, 6.0, 5000.0))

    @staticmethod
    def _pre_onset_base(hist: Deque[float], floor: float) -> float:
        # Exclude the most recent ~4 ms (2 blocks) so fast clap attacks do not
        # inflate the baseline before crossing the onset threshold.
        if len(hist) > 2:
            older = list(hist)[:-2]
            return max(floor, sum(older) / len(older))
        return floor

    def _on_block(
        self, start: int, wall: float, rms_ac: float, rms_pre: float, peak: float
    ) -> bool:
        fired = False
        self._blocks_seen += 1
        cand = self._cand

        if cand is not None:
            cand.rms_ac.append(rms_ac)
            cand.rms_pre.append(rms_pre)
            cand.peak.append(peak)
            if len(cand.rms_pre) >= self._event_blocks:
                self._cand = None
                self._refractory_until = cand.onset + int(_REFRACTORY_S * self._sr)
                ev = self._classify(cand)
                if ev.kind == "clap":
                    self._tail_onset = cand.onset + int(np.argmax(cand.rms_pre)) * self._blk
                    self._tail_peak_rms = float(max(cand.rms_pre))
                fired = self._handle_event(ev)
            self._hist_pre.append(rms_pre)
            return fired

        floor_pre = self._floor_pre
        base_pre = self._pre_onset_base(self._hist_pre, floor_pre)
        tail_floor = 0.0
        if self._tail_peak_rms > 0.0 and self._sr > 0:
            dt = (start - self._tail_onset) / float(self._sr)
            if 0.0 < dt < _TAIL_MAX_S:
                tail_floor = self._tail_peak_rms * math.exp(-dt / _TAIL_TAU_S)
            elif dt >= _TAIL_MAX_S:
                self._tail_peak_rms = 0.0
        warm = self._blocks_seen <= _WARMUP_BLOCKS
        is_onset = (
            not warm
            and start >= self._refractory_until
            and peak >= 220.0
            and rms_pre >= floor_pre * 2.2
            and rms_pre >= 2.2 * base_pre
            and rms_pre >= tail_floor
        )
        if is_onset:
            self._cand = _Candidate(
                onset=start,
                wall=wall,
                floor_ac=self._floor_ac,
                floor_pre=floor_pre,
                rms_ac=[rms_ac],
                rms_pre=[rms_pre],
                peak=[peak],
            )
        else:
            self._floor_ac = self._update_floor(self._floor_ac, rms_ac, warm)
            self._floor_pre = self._update_floor(floor_pre, rms_pre, warm)
            self._floor = self._floor_pre
        self._hist_pre.append(rms_pre)
        return False

    # ── transient classification ────────────────────────────────────────────
    def _spectrum(self, c: _Candidate, peak_idx: int = 0):
        sr, blk = self._sr, self._blk
        nfft = 1 << int(np.ceil(np.log2(sr * 0.032)))
        win_len = max(nfft // 2, int(round(sr * 0.032)))
        # Center the analysis window around the energy peak (with ~1/3 pre-roll)
        # so claps with a brief ramp-up keep full Hanning weight on the slap + cavity body.
        a = c.onset + peak_idx * blk - (win_len // 3) - self._buf_start
        a = max(0, min(a, max(0, self._buf.size - win_len)))
        seg = self._buf[a:a + win_len]
        if seg.size < nfft // 2:
            return None
        seg = (seg - seg.mean()) * np.hanning(seg.size).astype(np.float32)
        spec = np.abs(np.fft.rfft(seg, nfft)) ** 2
        freqs = np.fft.rfftfreq(nfft, 1.0 / sr)
        cap = min(8000.0, sr / 2.0)

        def band(lo: float, hi: float) -> float:
            m = (freqs >= lo) & (freqs < min(hi, cap))
            return float(spec[m].sum())

        m_all = (freqs >= 150.0) & (freqs < cap)
        sp_all = spec[m_all]
        fr_all = freqs[m_all]
        tot = float(sp_all.sum()) + 1e-9
        centroid = float((fr_all * sp_all).sum() / tot)
        pk_freq = float(fr_all[int(np.argmax(sp_all))]) if sp_all.size else 0.0
        pk_band = float(sp_all[np.abs(fr_all - pk_freq) <= 80.0].sum()) / tot
        m_fl = (freqs >= 300.0) & (freqs < cap)
        sp = spec[m_fl] + 1e-9
        flat = float(np.exp(np.mean(np.log(sp))) / np.mean(sp))
        # Core clap flatness (400-4500 Hz) avoids false tonal rejections on muffled /
        # low-pass / off-axis mics whose response rolls off above 3-4 kHz.
        m_fc = (freqs >= 400.0) & (freqs < min(4500.0, cap))
        if np.any(m_fc):
            sp_c = spec[m_fc] + 1e-9
            flat_core = float(np.exp(np.mean(np.log(sp_c))) / np.mean(sp_c))
        else:
            flat_core = flat
        return {
            "sub": band(150, 450) / tot,
            "low": band(150, 600) / tot,
            "body": band(500, 3000) / tot,
            "sharp": band(2600, 5000) / tot,
            "high": band(4000, cap) / tot if cap > 4000 else 0.0,
            "centroid": centroid,
            "pk_freq": pk_freq,
            "pk_band_ratio": pk_band,
            "flat": flat,
            "flat_core": flat_core,
        }

    def _classify(self, c: _Candidate) -> _Event:
        p, sr = self._p, self._sr
        rms = np.asarray(c.rms_pre, dtype=np.float32)
        floor = c.floor_pre
        raw_peak = float(max(c.peak))
        peak_rms = float(rms.max())
        pi = int(rms.argmax())
        snr = peak_rms / max(floor, 1.0)
        blk_ms = self._blk * 1000.0 / sr

        # Baseline-relative excess: prevents ambient noise floor from inflating duration
        peak_excess = max(1.0, peak_rms - floor)
        dur_thresh = floor + 0.25 * peak_excess
        dur_ms = float((rms >= dur_thresh).sum()) * blk_ms
        ev = _Event(t=c.onset / float(sr), kind="rejected", peak=raw_peak, snr=snr, dur_ms=dur_ms)

        if raw_peak < p["peak_min"] or snr < p["snr"]:
            ev.kind, ev.reason = "weak", "below loudness threshold"
            return ev
        if pi * blk_ms > 14.0:
            ev.reason = "slow attack (not impulsive)"
            return ev
        late = float(rms[(len(rms) * 2) // 3:].mean())
        late_excess = max(0.0, late - floor)
        # Allow sharp-attack claps (<=10 ms to peak) a longer decay tail in
        # reverberant rooms while still rejecting flat sustained noise/speech/rubs.
        sharp_attack = pi * blk_ms <= 10.0
        late_limit = 0.55 if sharp_attack else 0.35
        dur_max = 52.0 if sharp_attack else 44.0
        if late_excess > late_limit * peak_excess:
            ev.reason = "sustained sound (speech/music/noise)"
            return ev
        if dur_ms < 3.5:
            ev.reason = "too short (mechanical click)"
            return ev
        if dur_ms > dur_max:
            ev.reason = "too long (rub/scrape/voice)"
            return ev

        # Full-band noise-compensated crest factor check to reject continuous / speech sounds
        win_ac = np.asarray(c.rms_ac, dtype=np.float32)
        ac_msq = float(np.mean(win_ac * win_ac))
        excess_rms_ac = float(np.sqrt(max(1.0, ac_msq - min(c.floor_ac * c.floor_ac, 0.5 * ac_msq))))
        crest = raw_peak / excess_rms_ac
        if crest < 2.6:
            ev.reason = f"low crest factor ({crest:.1f})"
            return ev

        sp = self._spectrum(c, peak_idx=pi)
        if sp is None:
            ev.kind, ev.reason = "weak", "not enough audio"
            return ev
        flat_eff = max(sp["flat"], sp["flat_core"])
        ev.info = (
            f"peak={raw_peak:.0f} snr={snr:.1f} dur={dur_ms:.0f}ms crest={crest:.1f} "
            f"sub={sp['sub']:.2f} low={sp['low']:.2f} body={sp['body']:.2f} "
            f"sharp={sp['sharp']:.2f} high={sp['high']:.2f} cen={sp['centroid']:.0f}Hz "
            f"pk={sp['pk_freq']:.0f}Hz pk_ratio={sp['pk_band_ratio']:.2f} "
            f"flat={sp['flat']:.3f}/{sp['flat_core']:.3f}"
        )

        if flat_eff < 0.015 or sp["pk_band_ratio"] >= 0.985:
            ev.reason = "tonal sound / beep / whistle"
        elif sp["sub"] > 0.45:
            ev.reason = "low-frequency thump"
        elif sp["high"] > 0.72:
            ev.reason = "high-frequency click / switch / rustle"
        elif not p["snap"] and sp["sharp"] > 0.65:
            ev.reason = "sharp snap / pen click"
        elif sp["body"] < 0.12:
            ev.reason = "insufficient clap body resonance (500-3000 Hz)"
        elif not (550.0 <= sp["centroid"] <= 4800.0):
            ev.reason = f"centroid {sp['centroid']:.0f}Hz outside clap range"
        else:
            ev.kind = "clap"

        # OS input guard: reject if physical keyboard/mouse activity was detected near onset
        if ev.kind == "clap" and p["guard"] and self._input_near(c.wall):
            ev.kind, ev.reason = "rejected", "keyboard/mouse input at the same moment"
        return ev

    def _input_near(self, onset_wall: float) -> bool:
        now = time.monotonic()
        t_live = self._poll_input_time(now)
        guard_before = self._p["guard_s"]
        guard_after = max(0.16, guard_before * 0.7)
        lo = onset_wall - guard_before
        hi = onset_wall + guard_after
        if t_live is not None and lo <= t_live <= hi:
            return True
        return any(lo <= t_in <= hi for t_in in self._input_times)

    # ── gesture logic ───────────────────────────────────────────────────────
    def _handle_event(self, ev: _Event) -> bool:
        p = self._p
        prior = [
            e for e in self._events
            if e.kind != "weak" and ev.t - _PRE_QUIET_S <= e.t < ev.t
        ]
        recent = [
            e for e in self._events
            if e.kind != "weak" and ev.t - 2.0 <= e.t < ev.t
        ]
        self._events.append(ev)
        while self._events and ev.t - self._events[0].t > 4.0:
            self._events.popleft()

        _LOG.log(
            logging.INFO if p["debug"] else logging.DEBUG,
            "transient t=%.3f -> %s%s | %s",
            ev.t, ev.kind, f" ({ev.reason})" if ev.reason else "", ev.info,
        )

        first = self._first
        if first is not None and ev.t - first.t > p["max_gap"]:
            first = self._first = None

        if ev.kind == "weak":
            return False

        # Pattern integrity: any non-clap transient immediately aborts an in-flight pair
        if ev.kind != "clap":
            if first is not None:
                self._first = None
            return False

        if time.monotonic() < self._cooldown_until:
            self._first = None
            return False

        if first is not None:
            gap = ev.t - first.t
            if gap < p["min_gap"]:
                self._first = None
                return False
            ratio = ev.peak / max(first.peak, 1.0)
            dur_diff = abs(ev.dur_ms - first.dur_ms)
            if 0.24 <= ratio <= 4.2 and dur_diff <= 34.0:
                _LOG.info(
                    "double_clap detected (gap=%.3fs, ratio=%.2f, dur_diff=%.1fms)",
                    gap, ratio, dur_diff,
                )
                return self._fire("double_clap")
            self._first = None
            return False

        # First clap validation: require preceding quiet and low transient density
        if prior or len(recent) > _MAX_RECENT_TRANSIENTS:
            return False

        self._first = ev
        self.single_clap_detected.emit()
        return False

    def _tick(self, t_now: float) -> bool:
        f = self._first
        if f is None:
            return False
        age = t_now - f.t
        if self._cand is None and age > self._p["max_gap"] + 0.05:
            self._first = None
        return False

    def _fire(self, kind: str) -> bool:
        p = self._p
        self._first = None
        now = time.monotonic()
        if now < self._cooldown_until:
            return False
        if self._is_away_cb:  # Away Mode / locked screen
            try:
                if self._is_away_cb():
                    return False
            except Exception:
                pass
        if not p["fg"] and self._is_foreground_cb:  # already in front
            try:
                if self._is_foreground_cb():
                    return False
            except Exception:
                pass
        self._cooldown_until = now + p["cooldown"]
        self.wake_detected.emit("double_clap")
        self.double_clap_detected.emit()
        return True
