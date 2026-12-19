"""G.711 μ-law and streaming PCM resampling for telephony and browser audio.

Twilio Media Streams are 8 kHz G.711 μ-law. OpenAI Realtime accepts that
encoding directly (`audio/pcmu`, no sample-rate field). Gemini Live wants
16-bit little-endian PCM at 16 kHz in and produces 24 kHz PCM out, so the
telephony path resamples with a low-pass before decimation.
"""

from __future__ import annotations

import math

import numpy as np

BIAS = 0x84
CLIP = 32635

# Exponent lookup from the G.711 μ-law encoder used by CPython's audioop.
_EXP_LUT_VALUES = (
    [0, 0, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 3, 3, 3, 3]
    + [4] * 16
    + [5] * 32
    + [6] * 64
    + [7] * 128
)
EXP_LUT = np.asarray(_EXP_LUT_VALUES, dtype=np.int32)


def linear_to_mulaw(samples: np.ndarray) -> np.ndarray:
    """Encode int16 linear PCM to G.711 μ-law bytes (uint8)."""
    pcm = np.asarray(samples, dtype=np.int32)
    pcm = np.clip(pcm, -32768, 32767)
    sign = np.where(pcm < 0, np.int32(0x80), np.int32(0))
    magnitude = np.minimum(np.abs(pcm), np.int32(CLIP)) + np.int32(BIAS)
    exponent = EXP_LUT[(magnitude >> 7) & 0xFF]
    mantissa = (magnitude >> (exponent + np.int32(3))) & np.int32(0x0F)
    encoded = ~(sign | (exponent << np.int32(4)) | mantissa)
    return (encoded & np.int32(0xFF)).astype(np.uint8)


def mulaw_to_linear(data: np.ndarray) -> np.ndarray:
    """Decode G.711 μ-law bytes to int16 linear PCM."""
    ulaw = np.asarray(data, dtype=np.int32) & np.int32(0xFF)
    ulaw = (~ulaw) & np.int32(0xFF)
    sign = ulaw & np.int32(0x80)
    exponent = (ulaw >> 4) & np.int32(0x07)
    mantissa = ulaw & np.int32(0x0F)
    sample = ((mantissa << 3) + np.int32(BIAS)) << exponent
    linear = sample - np.int32(BIAS)
    linear = np.where(sign != 0, -linear, linear)
    return np.clip(linear, -32768, 32767).astype(np.int16)


def mulaw_bytes_to_pcm16(payload: bytes) -> bytes:
    if not payload:
        return b""
    samples = mulaw_to_linear(np.frombuffer(payload, dtype=np.uint8))
    return np.ascontiguousarray(samples).tobytes()


def pcm16_bytes_to_mulaw(payload: bytes) -> bytes:
    samples = pcm16_bytes_to_array(payload)
    if samples.size == 0:
        return b""
    return linear_to_mulaw(samples).tobytes()


def pcm16_bytes_to_array(payload: bytes) -> np.ndarray:
    if len(payload) < 2:
        return np.zeros(0, dtype=np.int16)
    usable = payload[: len(payload) - (len(payload) % 2)]
    return np.frombuffer(usable, dtype="<i2").copy()


def array_to_pcm16_bytes(samples: np.ndarray) -> bytes:
    if samples.size == 0:
        return b""
    clipped = np.clip(np.rint(samples), -32768, 32767).astype("<i2")
    return np.ascontiguousarray(clipped).tobytes()


def design_lowpass(num_taps: int, cutoff_hz: float, sample_rate: float) -> np.ndarray:
    """Windowed-sinc low-pass, unit DC gain, odd length."""
    if num_taps % 2 == 0:
        num_taps += 1
    n = np.arange(num_taps, dtype=np.float64)
    mid = (num_taps - 1) / 2.0
    norm = cutoff_hz / sample_rate
    kernel = np.sinc(2.0 * norm * (n - mid))
    window = 0.54 - 0.46 * np.cos(2.0 * math.pi * n / (num_taps - 1))
    kernel *= window
    total = np.sum(kernel)
    if total == 0:
        return kernel
    return kernel / total


class PcmResampler:
    """Streaming integer-ratio resampler with a low-pass and leftover phase.

    State is kept across chunks so 20 ms telephony frames do not click at the
    boundaries. `process` takes and returns int16 samples.
    """

    def __init__(self, source_rate: int, dest_rate: int, taps: int = 63):
        if source_rate <= 0 or dest_rate <= 0:
            raise ValueError("sample rates must be positive")
        self.source_rate = int(source_rate)
        self.dest_rate = int(dest_rate)
        divisor = math.gcd(self.source_rate, self.dest_rate)
        self.up = self.dest_rate // divisor
        self.down = self.source_rate // divisor
        upsampled_rate = self.source_rate * self.up
        cutoff = 0.90 * (min(self.source_rate, self.dest_rate) / 2.0)
        self.kernel = design_lowpass(taps, cutoff, upsampled_rate)
        self._history = np.zeros(len(self.kernel) - 1, dtype=np.float64)
        self._phase = 0

    def process(self, samples: np.ndarray) -> np.ndarray:
        if samples.size == 0:
            return np.zeros(0, dtype=np.int16)
        block = samples.astype(np.float64, copy=False)
        if self.up == 1:
            stretched = block
        else:
            stretched = np.zeros(block.size * self.up, dtype=np.float64)
            stretched[:: self.up] = block
            stretched *= float(self.up)
        data = np.concatenate([self._history, stretched])
        filtered = np.convolve(data, self.kernel, mode="valid")
        self._history = data[-(len(self.kernel) - 1) :].copy()
        if self.down == 1:
            picked = filtered
            self._phase = 0
        else:
            indices = np.arange(self._phase, filtered.size, self.down)
            if indices.size:
                self._phase = int(indices[-1] + self.down - filtered.size)
            else:
                self._phase = int((self._phase - filtered.size) % self.down)
            picked = filtered[indices] if indices.size else np.zeros(0, dtype=np.float64)
        return np.clip(np.rint(picked), -32768, 32767).astype(np.int16)

    def process_bytes(self, payload: bytes) -> bytes:
        return array_to_pcm16_bytes(self.process(pcm16_bytes_to_array(payload)))


def resample_pcm16(payload: bytes, resampler: PcmResampler) -> bytes:
    return resampler.process_bytes(payload)


class SurfaceCodec:
    """Convert between a voice surface and the provider's native audio."""

    def __init__(self, provider: str, surface: str):
        if provider not in {"openai", "gemini"}:
            raise ValueError(f"unknown provider {provider}")
        if surface not in {"twilio", "browser"}:
            raise ValueError(f"unknown surface {surface}")
        self.provider = provider
        self.surface = surface
        self._inbound: PcmResampler | None = None
        self._outbound: PcmResampler | None = None
        if provider == "gemini" and surface == "twilio":
            self._inbound = PcmResampler(8000, 16000)
            self._outbound = PcmResampler(24000, 8000)
        elif provider == "openai" and surface == "browser":
            self._inbound = PcmResampler(16000, 24000)

    @property
    def output_encoding(self) -> str:
        if self.surface == "twilio":
            return "mulaw8"
        return "pcm16"

    @property
    def output_rate(self) -> int:
        if self.surface == "twilio":
            return 8000
        return 24000

    def openai_format(self) -> tuple[dict, dict]:
        """Nested GA Realtime input/output format objects for this surface."""
        if self.surface == "twilio":
            pcmu = {"type": "audio/pcmu"}
            return pcmu, dict(pcmu)
        pcm = {"type": "audio/pcm", "rate": 24000}
        return dict(pcm), dict(pcm)

    def inbound(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        if self.provider == "openai" and self.surface == "twilio":
            return chunk
        if self.provider == "gemini" and self.surface == "browser":
            return chunk
        if self.provider == "openai" and self.surface == "browser":
            assert self._inbound is not None
            return resample_pcm16(chunk, self._inbound)
        assert self._inbound is not None
        pcm8 = mulaw_bytes_to_pcm16(chunk)
        return resample_pcm16(pcm8, self._inbound)

    def outbound(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        if self.surface == "browser" or (self.provider == "openai" and self.surface == "twilio"):
            return chunk
        assert self._outbound is not None
        pcm8 = resample_pcm16(chunk, self._outbound)
        return pcm16_bytes_to_mulaw(pcm8)
