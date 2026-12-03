"""Live audio polish (silence trim, loudness leveling, peak limit, fades) and per-slide voice/speed."""

from __future__ import annotations

import numpy as np

from showntell.speech.base import SAMPLE_RATE, Token, contrast_voice
from showntell.speech.narrator import polish_audio


def test_polish_audio_trims_silence_and_shifts_tokens():
    sr = SAMPLE_RATE
    lead = np.zeros(int(0.30 * sr), dtype=np.float32)
    tail = np.zeros(int(0.30 * sr), dtype=np.float32)
    t = np.arange(int(0.40 * sr), dtype=np.float32) / sr
    tone = 0.1 * np.sin(2 * np.pi * 220 * t)
    audio = np.concatenate([lead, tone, tail])
    tokens = [Token("hello", 0.32, 0.50), Token("world", 0.52, 0.68)]

    out, shifted = polish_audio(audio, tokens, sr)
    assert len(out) < len(audio)
    # 0.30 s silence trimmed down to 0.04 s lead-in -> ~0.26 s shift
    assert 0.03 <= shifted[0].start <= 0.08
    assert abs((shifted[0].end - shifted[0].start) - 0.18) < 0.01
    assert shifted[1].end <= len(out) / sr + 1e-6


def test_polish_audio_levels_quiet_speech_and_caps_peaks():
    sr = SAMPLE_RATE
    t = np.arange(int(0.50 * sr), dtype=np.float32) / sr
    quiet = 0.02 * np.sin(2 * np.pi * 300 * t)
    out_q, _ = polish_audio(quiet, [Token("hi", 0.05, 0.45)], sr)
    assert float(np.sqrt(np.mean(out_q * out_q))) > float(np.sqrt(np.mean(quiet * quiet))) * 3.0

    hot = 1.5 * np.sin(2 * np.pi * 300 * t)
    out_h, _ = polish_audio(hot, [Token("loud", 0.05, 0.45)], sr)
    assert float(np.max(np.abs(out_h))) <= 0.85


def test_polish_audio_applies_edge_fades_and_handles_silence():
    sr = SAMPLE_RATE
    t = np.arange(int(0.30 * sr), dtype=np.float32) / sr
    tone = 0.2 * np.ones_like(t)
    out, _ = polish_audio(tone, [], sr)
    assert abs(float(out[0])) < 1e-4 and abs(float(out[-1])) < 1e-3

    silent = np.zeros(int(0.20 * sr), dtype=np.float32)
    out_s, toks_s = polish_audio(silent, [Token("x", 0.05, 0.10)], sr)
    assert len(out_s) == len(silent) and toks_s[0].start == 0.05


def test_contrast_voice_and_per_slide_voice_speed(build, store):
    assert contrast_voice("af_heart") == "am_michael"
    assert contrast_voice("am_adam") == "af_heart"
    assert contrast_voice("bf_emma") == "bm_george"
    assert contrast_voice("bm_lewis") == "bf_emma"

    w, b = build(
        "# T\n\nOpening.\n\n"
        '## Reply {#r voice="contrast" speed="0.9"}\n\nAnother speaker here.\n\n'
        '## Bad {#bad voice="martian" speed="fast"}\n\nIgnored options.\n'
    )
    r = next(s for s in w.slides if s.id == "r")
    assert r.attrs["voice"] == "am_michael" and r.attrs["speed"] == "0.9"
    opts = [i for i in b.issues if i.code == "slide_option"]
    assert len(opts) == 2

    # Session._voice uses slide attrs when present
    s = store.create("T", "landscape", "af_heart", 1.0, None)
    s.add('# T\n\nOpening.\n\n## Reply {#r voice="contrast" speed="1.2"}\n\nSecond slide.\n')
    open_say = s.w.slides[0].says[0]
    reply_say = s.w.slides[1].says[0]
    assert open_say.key != reply_say.key
    k_expected, _ = store.narrator.prepare("Second slide.", (), (), "am_michael", 1.2)
    assert reply_say.key == k_expected
