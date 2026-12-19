from __future__ import annotations

import numpy as np

from voicebridge.audio import (
    SurfaceCodec,
    PcmResampler,
    linear_to_mulaw,
    mulaw_to_linear,
    pcm16_bytes_to_mulaw,
)


def _correlation(left: np.ndarray, right: np.ndarray) -> float:
    count = min(left.size, right.size)
    a = left[:count].astype(np.float64)
    b = right[:count].astype(np.float64)
    a -= a.mean()
    b -= b.mean()
    denom = np.linalg.norm(a) * np.linalg.norm(b)
    if denom == 0:
        return 0.0
    return float(np.dot(a, b) / denom)


def _aligned_correlation(signal: np.ndarray, reference: np.ndarray, max_lag: int = 160) -> float:
    best = -1.0
    length = min(signal.size, reference.size)
    for lag in range(max_lag + 1):
        if length - lag < 80:
            break
        best = max(best, _correlation(signal[lag:length], reference[: length - lag]))
        best = max(best, _correlation(signal[: length - lag], reference[lag:length]))
    return best


def test_mulaw_round_trip_is_identity_except_negative_zero():
    codes = np.arange(256, dtype=np.uint8)
    encoded = linear_to_mulaw(mulaw_to_linear(codes))
    mismatches = np.where(encoded != codes)[0]
    assert mismatches.tolist() == [127]
    assert int(mulaw_to_linear(np.array([127], dtype=np.uint8))[0]) == 0
    assert int(linear_to_mulaw(np.array([0], dtype=np.int16))[0]) == 255


def test_silence_byte_is_mulaw_0xff():
    assert int(linear_to_mulaw(np.array([0], dtype=np.int16))[0]) == 0xFF
    assert int(mulaw_to_linear(np.array([0xFF], dtype=np.uint8))[0]) == 0


def test_downsample_24k_to_8k_preserves_a_low_sine():
    source_rate = 24000
    seconds = np.arange(source_rate, dtype=np.float64) / source_rate
    sine = np.rint(np.sin(2 * np.pi * 440 * seconds) * 8000).astype(np.int16)
    converted = PcmResampler(24000, 8000).process(sine)
    assert converted.size == 8000
    target_t = np.arange(8000, dtype=np.float64) / 8000
    reference = np.sin(2 * np.pi * 440 * target_t)
    assert _aligned_correlation(converted, reference) > 0.98


def test_chunked_resample_matches_one_shot():
    source_rate = 24000
    seconds = np.arange(source_rate, dtype=np.float64) / source_rate
    sine = np.rint(np.sin(2 * np.pi * 440 * seconds) * 6000).astype(np.int16)
    whole = PcmResampler(24000, 8000).process(sine)
    chunked_resampler = PcmResampler(24000, 8000)
    pieces = [chunked_resampler.process(sine[index : index + 480]) for index in range(0, sine.size, 480)]
    chunked = np.concatenate(pieces)
    assert chunked.size == whole.size
    assert _correlation(whole, chunked) > 0.999


def test_constant_level_survives_integer_ratios():
    down = PcmResampler(24000, 8000).process(np.full(2400, 1000, dtype=np.int16))
    assert abs(float(down[80:].mean()) - 1000) < 5
    up = PcmResampler(8000, 16000).process(np.full(800, 1000, dtype=np.int16))
    assert up.size == 1600
    assert abs(float(up[40:].mean()) - 1000) < 5


def test_gemini_telephony_transcode_changes_rate_and_encoding():
    codec = SurfaceCodec("gemini", "twilio")
    tone = np.rint(np.sin(2 * np.pi * 300 * np.arange(160) / 8000) * 5000).astype(np.int16)
    mulaw = pcm16_bytes_to_mulaw(tone.tobytes())
    pcm16 = codec.inbound(mulaw)
    assert len(mulaw) == 160
    assert len(pcm16) == 640
    assert pcm16 != mulaw

    outbound_pcm = np.rint(np.sin(2 * np.pi * 300 * np.arange(480) / 24000) * 5000).astype(np.int16)
    back = codec.outbound(outbound_pcm.tobytes())
    assert len(back) == 160
    restored = mulaw_to_linear(np.frombuffer(back, dtype=np.uint8)).astype(np.float64)
    reference = np.sin(2 * np.pi * 300 * np.arange(restored.size) / 8000)
    assert _aligned_correlation(restored, reference, max_lag=80) > 0.9


def test_openai_pcmu_format_has_no_rate_and_browser_pcm_is_24k():
    twilio_in, twilio_out = SurfaceCodec("openai", "twilio").openai_format()
    assert twilio_in == {"type": "audio/pcmu"}
    assert twilio_out == {"type": "audio/pcmu"}
    assert "rate" not in twilio_in
    assert "rate" not in twilio_out
    browser_in, browser_out = SurfaceCodec("openai", "browser").openai_format()
    assert browser_in == {"type": "audio/pcm", "rate": 24000}
    assert browser_out == {"type": "audio/pcm", "rate": 24000}


def test_openai_telephony_is_mulaw_passthrough():
    codec = SurfaceCodec("openai", "twilio")
    payload = bytes([0xFF, 0x7F, 0x00, 0x80])
    assert codec.inbound(payload) == payload
    assert codec.outbound(payload) == payload
