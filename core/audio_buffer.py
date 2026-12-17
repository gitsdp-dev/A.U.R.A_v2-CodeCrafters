"""Adaptive audio jitter buffering and upstream bandwidth helpers."""

from __future__ import annotations

from collections import deque
import time


class AudioJitterBuffer:
    """Adaptive PCM jitter buffer to keep voice playback smooth on slow/jittery links.

    Buffers incoming audio slices until a target pre-buffer depth is reached (or the
    server signals turn completion, or a bounded max wait expires), then releases
    bounded slices so playback interruption stays responsive while absorbing network
    delivery jitter. When mid-turn underruns occur, the target depth scales up
    automatically and relaxes back down after consecutive smooth turns.
    """

    def __init__(
        self,
        *,
        sample_rate: int = 24000,
        channels: int = 1,
        sample_width: int = 2,
        initial_buffer_ms: int = 240,
        max_buffer_ms: int = 600,
        write_slice_ms: int = 140,
        step_up_ms: int = 120,
        step_down_ms: int = 40,
        underrun_debounce_s: float = 0.5,
    ) -> None:
        self._sample_rate = max(8000, int(sample_rate))
        self._frame_bytes = max(1, int(channels)) * max(1, int(sample_width))
        self._bytes_per_sec = self._sample_rate * self._frame_bytes
        self._initial_ms = max(0, int(initial_buffer_ms))
        self._max_ms = max(self._initial_ms, int(max_buffer_ms))
        self._target_ms = self._initial_ms
        self._write_slice_bytes = self._align(
            max(1, int(write_slice_ms)) * self._bytes_per_sec // 1000
        )
        self._step_up_ms = max(20, int(step_up_ms))
        self._step_down_ms = max(10, int(step_down_ms))
        self._underrun_debounce_s = max(0.0, float(underrun_debounce_s))

        self._buf = bytearray()
        self._primed = False
        self._prime_started_at: float | None = None
        self._turn_had_underrun = False
        self._smooth_turns = 0
        self._underrun_count = 0
        self._last_step_up_at = 0.0

    def _align(self, nbytes: int) -> int:
        if nbytes <= 0:
            return 0
        rem = nbytes % self._frame_bytes
        return nbytes - rem if rem else nbytes

    @property
    def buffered_bytes(self) -> int:
        return len(self._buf)

    @property
    def buffered_ms(self) -> float:
        return (len(self._buf) / self._bytes_per_sec) * 1000.0

    @property
    def target_ms(self) -> int:
        return self._target_ms

    @property
    def primed(self) -> bool:
        return self._primed

    @property
    def underrun_count(self) -> int:
        return self._underrun_count

    def max_wait_s(self) -> float:
        """Maximum seconds to wait for pre-buffer before starting playback anyway."""
        if self._target_ms <= 0:
            return 0.0
        return min(0.85, max(0.28, self._target_ms / 1000.0 + 0.14))

    def target_bytes(self) -> int:
        return self._align(int(self._target_ms * self._bytes_per_sec / 1000.0))

    def push(self, data: bytes, now: float | None = None) -> None:
        if not data:
            return
        if now is None:
            now = time.monotonic()
        self._buf.extend(data)
        if not self._primed and self._prime_started_at is None:
            self._prime_started_at = now

    def ready_to_play(self, *, turn_done: bool = False, now: float | None = None) -> bool:
        """Return True when buffered audio should be written to the output device."""
        if not self._buf:
            return False
        if self._primed:
            return True
        if turn_done or self._target_ms <= 0:
            self._primed = True
            return True
        if len(self._buf) >= self.target_bytes():
            self._primed = True
            return True
        if now is None:
            now = time.monotonic()
        if (
            self._prime_started_at is not None
            and (now - self._prime_started_at) >= self.max_wait_s()
        ):
            self._primed = True
            return True
        return False

    def pop_write_batch(self) -> bytes:
        """Pop up to one write slice (frame-aligned) for audio device playback."""
        if not self._buf:
            return b""
        take = min(len(self._buf), self._write_slice_bytes)
        take = self._align(take)
        if take <= 0:
            return b""
        out = bytes(self._buf[:take])
        del self._buf[:take]
        return out

    def note_underrun(self, now: float | None = None) -> int | None:
        """Record a mid-turn buffer starvation and step up the target cushion.

        Returns the new target_ms if it increased, else None.
        """
        if now is None:
            now = time.monotonic()
        self._primed = False
        self._prime_started_at = now if self._buf else None
        self._turn_had_underrun = True
        self._smooth_turns = 0
        self._underrun_count += 1

        if (now - self._last_step_up_at) < self._underrun_debounce_s:
            return None
        new_target = min(self._max_ms, self._target_ms + self._step_up_ms)
        if new_target > self._target_ms:
            self._target_ms = new_target
            self._last_step_up_at = now
            return new_target
        return None

    def finish_turn(self) -> None:
        """Mark the current spoken turn complete once all queued audio has drained."""
        self._primed = False
        self._prime_started_at = None
        if not self._turn_had_underrun:
            self._smooth_turns += 1
            if self._smooth_turns >= 3 and self._target_ms > self._initial_ms:
                self._target_ms = max(self._initial_ms, self._target_ms - self._step_down_ms)
                self._smooth_turns = 0
        else:
            self._smooth_turns = 0
        self._turn_had_underrun = False

    def reset(self) -> None:
        """Drop all buffered audio and priming state (e.g. on user interrupt)."""
        self._buf.clear()
        self._primed = False
        self._prime_started_at = None
        self._turn_had_underrun = False


class MicBandwidthGate:
    """Suppress prolonged room-silence uploads while keeping server VAD intact.

    Streams audio immediately on speech onset (with a short pre-roll so word
    starts are preserved) and continues through a generous hangover tail after
    speech ends so server-side end-of-speech detection triggers cleanly before
    emitting ``audio_stream_end=True`` and idling at zero upstream bytes.
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        preroll_blocks: int = 3,
        hangover_seconds: float = 2.0,
        initial_warmup_seconds: float = 1.5,
        noise_floor_init: float = 18.0,
        min_speech_rms: float = 42.0,
        speech_multiplier: float = 2.4,
        created_at: float | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self._preroll: deque[bytes] = deque(maxlen=max(0, int(preroll_blocks)))
        self._hangover_seconds = max(0.5, float(hangover_seconds))
        self._initial_warmup_seconds = max(0.0, float(initial_warmup_seconds))
        self._noise_rms = float(noise_floor_init)
        self._min_speech_rms = float(min_speech_rms)
        self._speech_multiplier = float(speech_multiplier)
        self._created_at = time.monotonic() if created_at is None else created_at
        self._streaming = False
        self._last_active_at = self._created_at

    @property
    def is_streaming(self) -> bool:
        return self._streaming

    @property
    def noise_rms(self) -> float:
        return self._noise_rms

    def process(
        self,
        pcm_bytes: bytes,
        rms: float,
        now: float | None = None,
    ) -> tuple[list[bytes], bool]:
        """Decide which PCM blocks to upload and whether to signal stream end."""
        if not self.enabled:
            self._streaming = True
            return [pcm_bytes], False

        if now is None:
            now = time.monotonic()

        threshold = max(self._min_speech_rms, self._noise_rms * self._speech_multiplier)
        in_warmup = (now - self._created_at) < self._initial_warmup_seconds

        if rms > threshold or in_warmup:
            if not self._streaming:
                frames = list(self._preroll)
                frames.append(pcm_bytes)
                self._preroll.clear()
                self._streaming = True
            else:
                frames = [pcm_bytes]
            self._last_active_at = now
            return frames, False

        # Quiet room block: slowly adapt noise floor without letting loud noise run away.
        clamped_rms = max(12.0, min(250.0, float(rms)))
        self._noise_rms = max(12.0, min(250.0, self._noise_rms * 0.96 + clamped_rms * 0.04))

        if self._streaming:
            if (now - self._last_active_at) < self._hangover_seconds:
                return [pcm_bytes], False
            self._streaming = False
            self._preroll.append(pcm_bytes)
            return [], True

        self._preroll.append(pcm_bytes)
        return [], False

    def pause(self) -> bool:
        """Pause an active upstream mic stream (e.g., muted or assistant speaking).

        Returns True if an active stream was ended and ``audio_stream_end``
        should be sent once.
        """
        self._preroll.clear()
        if self._streaming:
            self._streaming = False
            return True
        return False


def coalesce_realtime_audio(
    first_msg: dict,
    pending_msgs: list[dict],
    *,
    max_bytes: int = 16384,
) -> tuple[dict, list[dict]]:
    """Merge contiguous audio messages sharing a mime_type to cut WS framing overhead.

    Returns ``(merged_audio_msg, remaining_unmerged_msgs)``. Non-audio messages
    or messages with a different ``mime_type`` stop coalescing immediately so
    ``audio_stream_end`` ordering is strictly preserved.
    """
    if first_msg.get("audio_stream_end") or "data" not in first_msg:
        return first_msg, pending_msgs

    mime = first_msg.get("mime_type", "audio/pcm")
    buf = bytearray(first_msg["data"])
    has_mic_source = first_msg.get("source") == "mic"
    consumed = 0

    for item in pending_msgs:
        if item.get("audio_stream_end") or "data" not in item:
            break
        if item.get("mime_type", "audio/pcm") != mime:
            break
        chunk = item["data"]
        if len(buf) + len(chunk) > max_bytes and len(buf) > 0:
            break
        buf.extend(chunk)
        if item.get("source") == "mic":
            has_mic_source = True
        consumed += 1

    merged = {"data": bytes(buf), "mime_type": mime}
    if has_mic_source:
        merged["source"] = "mic"
    elif "source" in first_msg:
        merged["source"] = first_msg["source"]
    return merged, pending_msgs[consumed:]
