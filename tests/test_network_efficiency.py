from __future__ import annotations

import gzip
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import PIL.Image

from actions.screen_processor import _compress
from core import gemini
from core.audio_buffer import (
    AudioJitterBuffer,
    MicBandwidthGate,
    coalesce_realtime_audio,
)
from core.vision.imaging import prepare_image_bytes
from core.vision.models import VisionSource
from memory import config_manager
from model_router import ModelRouter


def _make_noisy_png(width: int = 1600, height: int = 900) -> bytes:
    """Create a high-entropy PNG so JPEG compression must work realistically."""
    img = PIL.Image.effect_noise((width, height), 64).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class NetworkEfficiencyTests(unittest.TestCase):
    def test_jitter_buffer_prebuffers_and_adapts_on_underrun(self):
        buf = AudioJitterBuffer(
            sample_rate=24000,
            channels=1,
            sample_width=2,
            initial_buffer_ms=200,
            max_buffer_ms=500,
            write_slice_ms=100,
            step_up_ms=120,
            step_down_ms=40,
            underrun_debounce_s=0.0,
        )
        # 50 ms chunk = 2400 bytes (< 200 ms = 9600 bytes)
        chunk_50ms = b"\x01\x00" * 1200
        buf.push(chunk_50ms, now=10.0)
        self.assertFalse(buf.ready_to_play(turn_done=False, now=10.05))

        # Pushing up to 200 ms primes the buffer; pops bounded 100 ms slices (4800 B).
        for _ in range(3):
            buf.push(chunk_50ms, now=10.08)
        self.assertTrue(buf.ready_to_play(turn_done=False, now=10.08))
        first_write = buf.pop_write_batch()
        self.assertEqual(len(first_write), 4800)
        self.assertEqual(buf.buffered_bytes, 4800)

        # Underrun scales up target buffer and forces re-priming.
        new_target = buf.note_underrun(now=11.0)
        self.assertEqual(new_target, 320)
        self.assertFalse(buf.primed)

        # First finish_turn closes the underrun turn; 3 subsequent smooth turns
        # decay target_ms gently toward baseline.
        buf.finish_turn()
        self.assertEqual(buf.target_ms, 320)
        for _ in range(3):
            buf.finish_turn()
        self.assertEqual(buf.target_ms, 280)

        # Short utterance flushes immediately on turn_done without waiting.
        buf.reset()
        buf.push(chunk_50ms, now=12.0)
        self.assertTrue(buf.ready_to_play(turn_done=True, now=12.0))
        self.assertEqual(buf.pop_write_batch(), chunk_50ms)

    def test_jitter_buffer_releases_after_max_wait(self):
        buf = AudioJitterBuffer(initial_buffer_ms=240, max_buffer_ms=600)
        chunk = b"\x02\x00" * 1200
        buf.push(chunk, now=1.0)
        self.assertFalse(buf.ready_to_play(turn_done=False, now=1.10))
        self.assertTrue(buf.ready_to_play(turn_done=False, now=1.45))

    def test_mic_bandwidth_gate_suppresses_idle_silence_and_keeps_preroll(self):
        gate = MicBandwidthGate(
            enabled=True,
            preroll_blocks=2,
            hangover_seconds=1.5,
            initial_warmup_seconds=0.5,
            created_at=0.0,
        )
        quiet = b"\x00\x00" * 1024
        loud = b"\x10\x05" * 1024

        # Warmup window passes initial audio.
        frames, end = gate.process(quiet, rms=10.0, now=0.1)
        self.assertEqual(frames, [quiet])
        self.assertFalse(end)

        # After warmup + hangover with silence, gate stops uploading and signals end once.
        frames, end = gate.process(quiet, rms=10.0, now=1.0)
        self.assertEqual(frames, [quiet])
        self.assertFalse(end)
        frames, end = gate.process(quiet, rms=10.0, now=2.0)
        self.assertEqual(frames, [])
        self.assertTrue(end)
        self.assertFalse(gate.is_streaming)

        # Subsequent idle silence produces zero frames and no duplicate end signal.
        frames, end = gate.process(quiet, rms=10.0, now=2.1)
        self.assertEqual(frames, [])
        self.assertFalse(end)

        # Speech onset prepends pre-roll frames before the active block.
        frames, end = gate.process(loud, rms=500.0, now=2.2)
        self.assertEqual(len(frames), 3)
        self.assertEqual(frames[-1], loud)
        self.assertFalse(end)
        self.assertTrue(gate.is_streaming)

        # Pausing while active returns True once.
        self.assertTrue(gate.pause())
        self.assertFalse(gate.pause())

    def test_coalesce_realtime_audio_respects_control_boundaries(self):
        c1 = {"data": b"aa", "mime_type": "audio/pcm;rate=16000", "source": "mic"}
        c2 = {"data": b"bb", "mime_type": "audio/pcm;rate=16000", "source": "mic"}
        end = {"audio_stream_end": True}
        c3 = {"data": b"cc", "mime_type": "audio/pcm;rate=16000"}

        merged, leftover = coalesce_realtime_audio(c1, [c2, end, c3], max_bytes=64)
        self.assertEqual(merged["data"], b"aabb")
        self.assertEqual(merged["source"], "mic")
        self.assertEqual(leftover, [end, c3])

    def test_network_efficiency_config_roundtrip_and_presets(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "api_keys.json"
            with patch.object(config_manager, "CONFIG_DIR", Path(tmp)), \
                 patch.object(config_manager, "CONFIG_FILE", cfg_file):
                config_manager.invalidate_config_cache()
                default_cfg = config_manager.get_network_efficiency_config()
                self.assertEqual(default_cfg["mode"], "auto")
                self.assertTrue(default_cfg["silence_suppression"])

                saved = config_manager.save_network_efficiency_config({
                    "mode": "low_bandwidth",
                    "jitter_buffer_ms": 420,
                })
                self.assertEqual(saved["mode"], "low_bandwidth")
                self.assertEqual(saved["jitter_buffer_ms"], 420)
                self.assertEqual(saved["vision_max_long_side"], 896)

    def test_list_models_decompresses_gzip_response(self):
        payload = json.dumps({
            "models": [
                {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
            ]
        }).encode("utf-8")
        gz_payload = gzip.compress(payload)
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = gz_payload
        response.headers = {"Content-Encoding": "gzip"}

        with patch("urllib.request.urlopen", return_value=response):
            models = ModelRouter._list_models("test-key")
        self.assertEqual(models, {"gemini-3.8-flash"})

    def test_router_and_gemini_reuse_cached_clients(self):
        created = []

        def fake_client_cls(*, api_key, http_options):
            obj = SimpleNamespace(api_key=api_key, http_options=http_options)
            created.append(obj)
            return obj

        fake_types = types.SimpleNamespace(
            HttpOptions=lambda **kw: SimpleNamespace(**kw)
        )
        fake_genai = types.SimpleNamespace(Client=fake_client_cls, types=fake_types)
        with patch.dict(sys.modules, {
            "google": types.SimpleNamespace(genai=fake_genai),
            "google.genai": fake_genai,
            "google.genai.types": fake_types,
        }):
            gemini._client_cache.clear()
            c1 = gemini.client(timeout_ms=25_000, key="same-key")
            c2 = gemini.client(timeout_ms=25_000, key="same-key")
            self.assertIs(c1, c2)
            self.assertEqual(len(created), 1)

        router = ModelRouter(key_provider=lambda: "k")
        with patch.object(ModelRouter, "_default_client", return_value=SimpleNamespace(id=1)) as factory:
            a = router._get_or_create_client("k", "kid", 25_000, True)
            b = router._get_or_create_client("k", "kid", 25_000, True)
            self.assertIs(a, b)
            factory.assert_called_once_with("k", 25_000)

    def test_vision_compression_enforces_byte_budget(self):
        raw = _make_noisy_png(1600, 900)
        unbounded = prepare_image_bytes(raw, source=VisionSource.SCREEN)
        compact = prepare_image_bytes(
            raw,
            source=VisionSource.SCREEN,
            max_long_side=896,
            jpeg_quality=70,
            max_bytes=80_000,
        )
        self.assertLess(len(compact.data), len(unbounded.data))
        self.assertLessEqual(len(compact.data), 80_000)

        compressed, mime = _compress(raw, "PNG")
        self.assertEqual(mime, "image/jpeg")
        self.assertLess(len(compressed), len(raw))


if __name__ == "__main__":
    unittest.main()
