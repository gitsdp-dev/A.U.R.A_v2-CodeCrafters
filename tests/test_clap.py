"""
tests/test_clap.py — Unit Tests for Two-Clap Transient DSP and Fast Wake
"""

import time
import numpy as np
import pytest
from aura_clap import ClapDetector


def make_transient(peak_amplitude: float = 22000.0, length: int = 1600) -> np.ndarray:
    """Synthesize a sharp broadband clap impulse with cavity resonance and rapid decay."""
    t = np.linspace(0, 25, length)
    s = np.arange(length) / 16000.0
    decay = np.exp(-t)
    sig = 0.45 * np.sin(2 * np.pi * 1250 * s) + 0.55 * np.random.uniform(-1, 1, length)
    samples = (sig * decay * peak_amplitude).astype(np.int16)
    return samples


def feed_clap(cd: ClapDetector) -> bool:
    res = cd.process_pcm_frame(make_transient())
    # Feed trailing silence to let the ring buffer extract the completed block
    silence_res = cd.process_pcm_frame(np.zeros(1600, dtype=np.int16))
    return res or silence_res


def _run_clap_pair(
    clap1: np.ndarray,
    clap2: np.ndarray,
    gap_s: float = 0.35,
    sr: int = 16000,
    sensitivity: float = 0.65,
    chunk: int = 1600,
    mid_noise: np.ndarray | None = None,
) -> list[int]:
    cd = ClapDetector(sensitivity=sensitivity)
    cd.set_away_callback(lambda: False)
    cd.set_input_activity_callback(lambda: 999.0)
    events: list[int] = []
    cd.double_clap_detected.connect(lambda: events.append(1))

    warmup = np.zeros(int(sr * 0.6), dtype=np.int16)
    for i in range(0, len(warmup), chunk):
        cd.process_pcm_frame(warmup[i:i + chunk], sr)

    gap_samples = max(0, int(round(gap_s * sr)) - len(clap1))
    gap = np.zeros(gap_samples, dtype=np.int16)
    if mid_noise is not None and len(mid_noise) < len(gap):
        off = len(gap) // 2 - len(mid_noise) // 2
        gap[off:off + len(mid_noise)] = mid_noise

    trail = np.zeros(int(sr * 0.25), dtype=np.int16)
    stream = np.concatenate([clap1, gap, clap2, trail])
    for i in range(0, len(stream), chunk):
        cd.process_pcm_frame(stream[i:i + chunk], sr)
    return events


def test_clap_detector_initialization():
    cd = ClapDetector(sensitivity=0.7)
    assert cd.sensitivity == pytest.approx(0.7)
    assert cd.enabled is True

    cd.sensitivity = 0.9
    assert cd.sensitivity == pytest.approx(0.9)

    cd.enabled = False
    assert cd.enabled is False


def test_silence_rejection():
    cd = ClapDetector(sensitivity=0.65)
    silence = np.zeros(1600, dtype=np.int16)
    assert not cd.process_pcm_frame(silence)
    assert not cd.process_pcm_frame(silence.tobytes())


def test_continuous_speech_rejection():
    cd = ClapDetector(sensitivity=0.65)
    # 440Hz sine wave has low crest factor (~1.41)
    t = np.linspace(0, 0.1, 1600, endpoint=False)
    sine = (np.sin(2 * np.pi * 440 * t) * 6000).astype(np.int16)
    assert not cd.process_pcm_frame(sine)


def test_single_and_double_clap_detection():
    cd = ClapDetector(sensitivity=0.75)
    cd.set_away_callback(lambda: False)
    cd.set_input_activity_callback(lambda: 999.0)
    # Establish pre-quiet period (0.5s)
    cd.process_pcm_frame(np.zeros(8000, dtype=np.int16))

    single_events = []
    double_events = []
    cd.single_clap_detected.connect(lambda: single_events.append(1))
    cd.double_clap_detected.connect(lambda: double_events.append(1))

    # First clap: should register candidate but return False
    res1 = feed_clap(cd)
    assert not res1
    assert len(single_events) == 1
    assert len(double_events) == 0

    # Wait 300ms in audio samples (4800 samples at 16kHz)
    cd.process_pcm_frame(np.zeros(4800, dtype=np.int16))

    # Second clap: should trigger double-clap and return True
    res2 = feed_clap(cd)
    assert res2
    assert len(double_events) == 1


def test_double_clap_timing_window():
    sr = 16000
    clap = make_transient(length=1600)

    # 1. Too fast (< 0.15s) must not wake (guards against key bounce / double-click)
    assert len(_run_clap_pair(clap, clap, gap_s=0.10, sr=sr, sensitivity=0.75, chunk=400)) == 0

    # 2. Fast deliberate double clap (0.20s) wakes
    assert len(_run_clap_pair(clap, clap, gap_s=0.20, sr=sr, sensitivity=0.75, chunk=400)) == 1

    # 3. Deliberate relaxed double clap (0.80s) wakes
    assert len(_run_clap_pair(clap, clap, gap_s=0.80, sr=sr, sensitivity=0.75)) == 1

    # 4. Too slow (> 0.90s) must not wake
    assert len(_run_clap_pair(clap, clap, gap_s=1.05, sr=sr, sensitivity=0.75)) == 0


def test_away_mode_suppression():
    cd = ClapDetector(sensitivity=0.75)
    cd.set_away_callback(lambda: True)
    cd.set_input_activity_callback(lambda: 999.0)

    hits = []
    cd.double_clap_detected.connect(lambda: hits.append(1))

    cd.process_pcm_frame(np.zeros(8000, dtype=np.int16))
    feed_clap(cd)
    cd.process_pcm_frame(np.zeros(4800, dtype=np.int16))
    res = feed_clap(cd)
    assert not res
    assert len(hits) == 0


def test_cooldown_enforcement():
    cd = ClapDetector(sensitivity=0.75)
    cd.set_away_callback(lambda: False)
    cd.set_input_activity_callback(lambda: 999.0)
    cd.process_pcm_frame(np.zeros(8000, dtype=np.int16))

    # Valid double clap
    feed_clap(cd)
    cd.process_pcm_frame(np.zeros(4800, dtype=np.int16))
    assert feed_clap(cd)

    # Immediate next claps during cooldown (2.0s) should be rejected
    time.sleep(0.2)
    assert not feed_clap(cd)


def test_cupped_and_flat_claps_wake():
    sr = 16000
    t = np.arange(1600) / sr

    # Cupped palm clap (Helmholtz cavity resonance ~1050 Hz)
    cupped = ((0.75 * np.sin(2 * np.pi * 1050 * t) * np.exp(-t / 0.015) +
               0.5 * np.random.uniform(-1, 1, 1600) * np.exp(-t / 0.007)) / 1.25 * 22000).astype(np.int16)

    # Flat palm clap (resonance ~1800 Hz)
    flat = ((0.7 * np.sin(2 * np.pi * 1800 * t) * np.exp(-t / 0.012) +
             0.5 * np.random.uniform(-1, 1, 1600) * np.exp(-t / 0.007)) / 1.2 * 22000).astype(np.int16)

    for clap in [cupped, flat]:
        assert len(_run_clap_pair(clap, clap, gap_s=0.35, sr=sr, sensitivity=0.75)) == 1


def test_realistic_clap_variations_wake():
    sr = 16000
    t = np.arange(1600) / sr
    rng = np.random.default_rng(7)

    # Natural broadband palm clap + room decay
    broadband = ((rng.normal(0, 1, 1600) * np.exp(-t / 0.010) * 0.7 +
                  0.4 * np.sin(2 * np.pi * 1200 * t) * np.exp(-t / 0.014) +
                  0.3 * np.sin(2 * np.pi * 2200 * t) * np.exp(-t / 0.008)) * 12000).astype(np.int16)
    assert len(_run_clap_pair(broadband, broadband, gap_s=0.40, sensitivity=0.65)) == 1

    # Softer clap at ~1.5 m
    soft = ((rng.normal(0, 1, 1600) * np.exp(-t / 0.012) * 0.6 +
             0.5 * np.sin(2 * np.pi * 1100 * t) * np.exp(-t / 0.014)) * 1500).astype(np.int16)
    assert len(_run_clap_pair(soft, soft, gap_s=0.45, sensitivity=0.65)) == 1

    # Reverberant room clap (tau = 20 ms)
    reverb = (rng.uniform(-1, 1, 1600) * np.exp(-t / 0.020) * 8000).astype(np.int16)
    assert len(_run_clap_pair(reverb, reverb, gap_s=0.50, sensitivity=0.65)) == 1


def test_snaps_do_not_wake():
    sr = 16000
    t = np.arange(1600) / sr
    snap = ((np.sin(2 * np.pi * 3200 * t) * np.exp(-t / 0.005) +
             0.3 * np.random.uniform(-1, 1, 1600) * np.exp(-t / 0.004)) / 1.3 * 22000).astype(np.int16)

    assert len(_run_clap_pair(snap, snap, gap_s=0.35, sensitivity=0.75)) == 0
    assert len(_run_clap_pair(snap, snap, gap_s=0.35, sensitivity=1.0)) == 0


def test_pen_and_mouse_clicks_do_not_wake():
    sr = 16000
    t = np.arange(1600) / sr

    # Pen click (narrow 3800 Hz transient, 3 ms decay)
    pen = ((np.sin(2 * np.pi * 3800 * t) * np.exp(-t / 0.003) +
            0.4 * np.random.uniform(-1, 1, 1600) * np.exp(-t / 0.002)) / 1.4 * 20000).astype(np.int16)

    # Mouse click (sharp 1.5 ms switch impulse)
    mouse = np.zeros(1600, dtype=np.float32)
    dur_m = int(sr * 0.0015)
    mouse[:dur_m] = np.sin(2 * np.pi * 4800 * t[:dur_m]) * np.exp(-t[:dur_m] * 2000)
    mouse = (mouse / (np.max(np.abs(mouse)) + 1e-5) * 18000).astype(np.int16)

    # Mouse click with plastic housing bounce
    mouse_body = (2500 * np.sin(2 * np.pi * 1400 * t) * np.exp(-t / 0.0018) +
                  4000 * np.sin(2 * np.pi * 4600 * t) * np.exp(-t / 0.0012)).astype(np.int16)

    for click in [pen, mouse, mouse_body]:
        for sens in (0.75, 1.0):
            assert len(_run_clap_pair(click, click, gap_s=0.30, sensitivity=sens)) == 0


def test_typing_and_desk_impacts_do_not_wake():
    sr = 16000
    t = np.arange(1600) / sr
    rng = np.random.default_rng(11)

    # Mechanical keystroke (bottom-out thump + switch click)
    mech_key = (2500 * np.sin(2 * np.pi * 280 * t) * np.exp(-t / 0.010) +
                3500 * np.sin(2 * np.pi * 4500 * t) * np.exp(-t / 0.002) +
                1500 * rng.normal(0, 1, 1600) * np.exp(-t / 0.004)).astype(np.int16)

    # Laptop keystroke
    laptop_key = (1500 * np.sin(2 * np.pi * 350 * t) * np.exp(-t / 0.008) +
                  800 * rng.normal(0, 1, 1600) * np.exp(-t / 0.004)).astype(np.int16)

    # Desk bump / footstep / mug set-down (low-frequency impact)
    desk_bump = (8000 * np.sin(2 * np.pi * 140 * t) * np.exp(-t / 0.020) +
                 3000 * np.sin(2 * np.pi * 280 * t) * np.exp(-t / 0.012)).astype(np.int16)
    mug = (4500 * np.sin(2 * np.pi * 220 * t) * np.exp(-t / 0.015) +
           1800 * np.sin(2 * np.pi * 1900 * t) * np.exp(-t / 0.025)).astype(np.int16)

    for sound in [mech_key, laptop_key, desk_bump, mug]:
        for sens in (0.65, 1.0):
            assert len(_run_clap_pair(sound, sound, gap_s=0.35, sensitivity=sens)) == 0


def test_speech_cough_and_movement_do_not_wake():
    sr = 16000
    t = np.arange(1600) / sr
    rng = np.random.default_rng(19)

    # Short speech syllable ("pa" / voiced burst)
    speech = (np.sin(np.pi * np.clip(t / 0.055, 0, 1)) * (
        4000 * np.sin(2 * np.pi * 150 * t) +
        3000 * np.sin(2 * np.pi * 300 * t) +
        2000 * np.sin(2 * np.pi * 600 * t) +
        1200 * np.sin(2 * np.pi * 1200 * t)
    )).astype(np.int16)

    # Cough
    cough = (np.sin(np.pi * np.clip(t / 0.080, 0, 1)) * (
        4000 * np.sin(2 * np.pi * 260 * t) +
        2500 * rng.normal(0, 1, 1600)
    )).astype(np.int16)

    # Cloth / mousepad rub or movement scrape
    movement = (np.sin(np.pi * np.clip(t / 0.060, 0, 1)) *
                rng.normal(0, 1, 1600) * 1200).astype(np.int16)

    # Quiet micro-rustle (must not trigger even at sensitivity=1.0)
    micro_rustle = (rng.uniform(-1, 1, 1600) * np.exp(-t / 0.015) * 280).astype(np.int16)

    for sound in [speech, cough, movement, micro_rustle]:
        for sens in (0.65, 1.0):
            assert len(_run_clap_pair(sound, sound, gap_s=0.40, sensitivity=sens)) == 0


def test_os_input_guard_rejects_even_with_later_key_overwrite(monkeypatch):
    """
    If keyboard/mouse input happens at onset and a subsequent key/mouse event
    updates GetLastInputInfo >200 ms later (before classification finishes),
    the earlier input must still reject the sound.
    """
    import aura_clap

    clock = [100.0]
    monkeypatch.setattr(aura_clap.time, "monotonic", lambda: clock[0])

    cd = ClapDetector(sensitivity=1.0)
    cd.set_away_callback(lambda: False)
    events: list[int] = []
    cd.double_clap_detected.connect(lambda: events.append(1))

    idle_val = [999.0]
    cd.set_input_activity_callback(lambda: idle_val[0])

    # Warmup (0.6 s)
    for _ in range(6):
        clock[0] += 0.1
        cd.process_pcm_frame(np.zeros(1600, dtype=np.int16))

    clap = make_transient()

    # Frame 1 (onset): key pressed 10 ms ago (t_in = clock - 0.01)
    clock[0] += 0.02
    idle_val[0] = 0.01
    cd.process_pcm_frame(clap[:320])

    # 210 ms later (simulated late buffer / key repeat): user hits another key (idle=0.00),
    # which overwrites GetLastInputInfo so live t_in is 0.21s after the first onset!
    clock[0] += 0.21
    idle_val[0] = 0.00
    cd.process_pcm_frame(clap[320:])
    cd.process_pcm_frame(np.zeros(1600, dtype=np.int16))

    # Gap 300 ms
    clock[0] += 0.30
    idle_val[0] = 0.30
    cd.process_pcm_frame(np.zeros(4800, dtype=np.int16))

    # Second sound also near a mouse click
    clock[0] += 0.02
    idle_val[0] = 0.02
    cd.process_pcm_frame(clap)
    clock[0] += 0.06
    idle_val[0] = 0.08
    cd.process_pcm_frame(np.zeros(1600, dtype=np.int16))
    assert len(events) == 0


def test_frequent_sharp_sounds_burst_rejected():
    sr = 16000
    t = np.arange(1600) / sr
    click = ((np.sin(2 * np.pi * 3800 * t) * np.exp(-t / 0.003) +
              0.4 * np.random.uniform(-1, 1, 1600) * np.exp(-t / 0.002)) / 1.4 * 20000).astype(np.int16)

    cd = ClapDetector(sensitivity=0.75)
    cd.set_away_callback(lambda: False)
    cd.set_input_activity_callback(lambda: 999.0)
    cd.process_pcm_frame(np.zeros(8000, dtype=np.int16))

    events = []
    cd.double_clap_detected.connect(lambda: events.append(1))

    # Burst of 6 sharp clicks 180 ms apart (e.g. typing or clicking burst)
    for _ in range(6):
        cd.process_pcm_frame(click)
        cd.process_pcm_frame(np.zeros(1600, dtype=np.int16))
        cd.process_pcm_frame(np.zeros(2880, dtype=np.int16))
    assert len(events) == 0


def test_intervening_non_clap_aborts_pair_and_mismatched_loudness_rejected():
    sr = 16000
    t = np.arange(1600) / sr
    clap = make_transient(peak_amplitude=18000.0)
    soft_clap = make_transient(peak_amplitude=2000.0)
    snap = ((np.sin(2 * np.pi * 3200 * t) * np.exp(-t / 0.005) +
             0.3 * np.random.uniform(-1, 1, 1600) * np.exp(-t / 0.004)) / 1.3 * 22000).astype(np.int16)

    # Intervening snap between two claps must abort the pair
    assert len(_run_clap_pair(clap, clap, gap_s=0.60, sensitivity=0.75, mid_noise=snap)) == 0

    # 9x loudness mismatch between two transients must not wake
    assert len(_run_clap_pair(soft_clap, clap, gap_s=0.40, sensitivity=0.75)) == 0


def test_claps_wake_under_cpu_fan_noise():
    sr = 16000
    t = np.arange(8000) / sr

    # Heavy CPU fan / motor noise (RMS ~800)
    fan_noise = (
        800 * np.sin(2 * np.pi * 150 * t) +
        600 * np.sin(2 * np.pi * 300 * t) +
        400 * np.sin(2 * np.pi * 900 * t) +
        1200 * np.random.uniform(-1, 1, 8000)
    ).astype(np.int16)

    cd = ClapDetector(sensitivity=0.65)
    cd.set_away_callback(lambda: False)
    cd.set_input_activity_callback(lambda: 999.0)

    # Establish elevated fan noise floor
    for _ in range(6):
        cd.process_pcm_frame(fan_noise)
    assert cd._floor > 400.0

    events = []
    cd.double_clap_detected.connect(lambda: events.append(1))

    # Moderate hand clap (1050 Hz cavity resonance) mixed into fan noise
    t_c = np.arange(1600) / sr
    clap_clean = ((0.75 * np.sin(2 * np.pi * 1050 * t_c) * np.exp(-t_c / 0.015) +
                   0.5 * np.random.uniform(-1, 1, 1600) * np.exp(-t_c / 0.007)) / 1.25 * 10000).astype(np.int16)
    clap_mixed = clap_clean + fan_noise[:1600]

    # Clap 1
    cd.process_pcm_frame(clap_mixed)
    cd.process_pcm_frame(fan_noise[:1600])
    assert len(events) == 0

    # Gap (300 ms of fan noise)
    cd.process_pcm_frame(fan_noise[:4800])

    # Clap 2
    res = cd.process_pcm_frame(clap_mixed) or cd.process_pcm_frame(fan_noise[:1600])
    assert res is True
    assert len(events) == 1


def test_48khz_and_large_chunk_wake():
    sr48 = 48000
    t48 = np.arange(4800) / sr48
    c48_cupped = ((0.75 * np.sin(2 * np.pi * 1050 * t48) * np.exp(-t48 / 0.015) +
                   0.5 * np.random.uniform(-1, 1, 4800) * np.exp(-t48 / 0.008)) / 1.25 * 16000).astype(np.int16)
    c48_flat = ((0.7 * np.sin(2 * np.pi * 1800 * t48) * np.exp(-t48 / 0.012) +
                 0.5 * np.random.uniform(-1, 1, 4800) * np.exp(-t48 / 0.008)) / 1.2 * 16000).astype(np.int16)
    assert len(_run_clap_pair(c48_cupped, c48_cupped, gap_s=0.45, sr=sr48, chunk=4800)) == 1
    assert len(_run_clap_pair(c48_flat, c48_flat, gap_s=0.45, sr=sr48, chunk=4800)) == 1

    # 250 ms chunks (4000 samples @ 16 kHz) with 0.80 s gap
    c16 = make_transient(length=1600)
    assert len(_run_clap_pair(c16, c16, gap_s=0.80, sr=16000, chunk=4000)) == 1


def test_pure_tonal_beep_rejected():
    sr = 16000
    t = np.arange(1600) / sr
    beep = (np.sin(2 * np.pi * 1000 * t) * np.exp(-t / 0.015) * 16000).astype(np.int16)
    assert len(_run_clap_pair(beep, beep, gap_s=0.35, sensitivity=0.75)) == 0


def test_natural_clap_styles_and_room_conditions_wake():
    sr = 16000
    t = np.arange(1600) / sr
    rng = np.random.default_rng(29)

    # Deep cupped palm clap (~550 Hz cavity resonance + broadband slap burst)
    deep_cupped = (
        (0.7 * np.sin(2 * np.pi * 550 * t) * np.exp(-t / 0.015)
         + 0.8 * rng.normal(0, 1, 1600) * np.exp(-t / 0.008)) * 10000
    ).astype(np.int16)
    assert len(_run_clap_pair(deep_cupped, deep_cupped, gap_s=0.35, sensitivity=0.65)) == 1

    # Semi-cupped clap (1.2-1.8 kHz palm cavity peak) with low-pass / muffled mic rolloff
    muffled_raw = (
        0.55 * np.sin(2 * np.pi * 1550 * t) * np.exp(-t / 0.014)
        + 0.45 * np.sin(2 * np.pi * 1300 * t) * np.exp(-t / 0.012)
        + 0.55 * rng.normal(0, 1, 1600) * np.exp(-t / 0.009)
    )
    # Apply simple moving-average low-pass to attenuate >3 kHz like a muffled laptop/phone mic
    muffled_lp = np.convolve(muffled_raw, np.ones(5) / 5.0, mode="same")
    muffled = (muffled_lp / (np.max(np.abs(muffled_lp)) + 1e-6) * 14000).astype(np.int16)
    assert len(_run_clap_pair(muffled, muffled, gap_s=0.35, sensitivity=0.65)) == 1

    # Bright flat-palm clap (2.4 kHz + 4.8 kHz slap harmonics)
    bright = (
        (0.7 * np.sin(2 * np.pi * 2400 * t) * np.exp(-t / 0.010)
         + 0.4 * np.sin(2 * np.pi * 4800 * t) * np.exp(-t / 0.005)
         + 0.8 * rng.normal(0, 1, 1600) * np.exp(-t / 0.008)) * 9000
    ).astype(np.int16)
    assert len(_run_clap_pair(bright, bright, gap_s=0.35, sensitivity=0.65)) == 1

    # Natural reverberant room clap (sharp attack + early reflections + decay tail)
    dry = (
        0.6 * np.sin(2 * np.pi * 1550 * t) * np.exp(-t / 0.012)
        + 0.8 * rng.normal(0, 1, 1600) * np.exp(-t / 0.008)
    )
    ir = np.zeros(int(sr * 0.15), dtype=np.float32)
    ir[0] = 1.0
    ir[int(sr * 0.018)] = 0.35
    ir[int(sr * 0.032)] = 0.22
    ir_t = np.arange(len(ir)) / sr
    ir[int(sr * 0.008):] += rng.normal(0, 1, len(ir) - int(sr * 0.008)) * np.exp(-ir_t[int(sr * 0.008):] / 0.045) * 0.07
    reverb_f = np.convolve(dry, ir)[:int(sr * 0.18)]
    reverb = (reverb_f / (np.max(np.abs(reverb_f)) + 1e-6) * 18000).astype(np.int16)
    assert len(_run_clap_pair(reverb, reverb, gap_s=0.25, sensitivity=0.65)) == 1

    # Moderately asymmetric natural pair (first clap softer, ~0.28x of second)
    soft_first = make_transient(peak_amplitude=5500.0)
    loud_second = make_transient(peak_amplitude=19000.0)
    assert len(_run_clap_pair(soft_first, loud_second, gap_s=0.35, sensitivity=0.65)) == 1


def test_door_knock_and_sustained_noise_burst_rejected():
    sr = 16000
    t = np.arange(1600) / sr
    rng = np.random.default_rng(31)

    knock = (
        12000 * np.sin(2 * np.pi * 300 * t) * np.exp(-t / 0.014)
        + 3000 * rng.normal(0, 1, 1600) * np.exp(-t / 0.008)
    ).astype(np.int16)
    noise_burst = (rng.normal(0, 1, 1600) * 6000).astype(np.int16)

    for sound in (knock, noise_burst):
        assert len(_run_clap_pair(sound, sound, gap_s=0.35, sensitivity=1.0)) == 0
