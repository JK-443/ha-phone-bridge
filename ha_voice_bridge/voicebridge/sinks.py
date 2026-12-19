"""Audio sinks for the browser voice page and Twilio Media Streams."""

from __future__ import annotations

import base64
import logging

logger = logging.getLogger(__name__)


class BrowserSink:
    def __init__(self, websocket, provider: str, model: str):
        self.ws = websocket
        self.provider = provider
        self.model = model
        self._hold_audio = False

    async def started(self, meta: dict) -> None:
        await self.ws.send_json(
            {
                "type": "ready",
                "provider": self.provider,
                "model": self.model,
                "inputRate": 16000,
                "outputRate": meta.get("output_rate", 24000),
                "outputEncoding": meta.get("output_encoding", "pcm16"),
            }
        )

    async def audio(self, payload: bytes) -> None:
        if self._hold_audio or not payload:
            return
        await self.ws.send_bytes(payload)

    async def barge_in(self) -> None:
        self._hold_audio = True
        await self.ws.send_json({"type": "barge_in"})

    async def resume_audio(self) -> None:
        self._hold_audio = False

    async def transcript(self, role: str, text: str, final: bool) -> None:
        await self.ws.send_json({"type": "transcript", "role": role, "text": text, "final": final})

    async def status_message(self, message: str) -> None:
        await self.ws.send_json({"type": "error", "message": message})

    async def ended(self, reason: str) -> None:
        try:
            await self.ws.send_json({"type": "ended", "reason": reason})
        except Exception:
            logger.debug("browser end frame skipped")

    async def hangup(self) -> None:
        try:
            await self.ws.close()
        except Exception:
            logger.debug("browser socket already closed")


class TwilioMediaSink:
    def __init__(self, websocket, stream_sid: str, call_sid: str, hangup):
        self.ws = websocket
        self.stream_sid = stream_sid
        self.call_sid = call_sid
        self._hangup = hangup
        self._hold_audio = False
        # AMD voicemail takeover replaces the live TwiML. Completing the call
        # here would cut off the greeting we are about to leave.
        self.complete_on_close = True

    async def started(self, meta: dict) -> None:
        return None

    async def audio(self, payload: bytes) -> None:
        if self._hold_audio or not payload or not self.stream_sid:
            return
        await self.ws.send_json(
            {
                "event": "media",
                "streamSid": self.stream_sid,
                "media": {"payload": base64.b64encode(payload).decode("ascii")},
            }
        )

    async def barge_in(self) -> None:
        # Hold before the clear so a chunk already queued behind this await
        # cannot start playback again after Twilio empties its buffer.
        self._hold_audio = True
        if not self.stream_sid:
            return
        await self.ws.send_json({"event": "clear", "streamSid": self.stream_sid})

    async def resume_audio(self) -> None:
        self._hold_audio = False

    async def transcript(self, role: str, text: str, final: bool) -> None:
        return None

    async def status_message(self, message: str) -> None:
        return None

    async def ended(self, reason: str) -> None:
        return None

    async def hangup(self) -> None:
        if self.complete_on_close:
            try:
                await self._hangup(self.call_sid)
            except Exception:
                logger.warning("twilio call completion failed")
        try:
            await self.ws.close()
        except Exception:
            logger.debug("twilio socket already closed")
