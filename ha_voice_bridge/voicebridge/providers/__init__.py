"""Realtime provider factory."""

from __future__ import annotations

from voicebridge.providers.base import ProviderError
from voicebridge.providers.gemini_live import GeminiLiveSession
from voicebridge.providers.openai_realtime import OpenAIRealtimeSession
from voicebridge.tools import TOOL_SPECS


def build_provider(settings, surface: str, instructions: str, connector=None):
    if settings.provider == "openai":
        return OpenAIRealtimeSession(settings, surface, instructions, TOOL_SPECS, connector=connector)
    if settings.provider == "gemini":
        return GeminiLiveSession(settings, surface, instructions, TOOL_SPECS, connector=connector)
    raise ProviderError(f"unknown provider {settings.provider}")
