"""OpenAI Realtime API (GA) session.

Twilio uses nested `audio/pcmu` with no rate field so μ-law passes through.
Browser audio uses 24 kHz `audio/pcm`.
"""

from __future__ import annotations

import base64
import json
from urllib.parse import quote

from voicebridge.audio import SurfaceCodec
from voicebridge.callers import pickup_greeting_instruction
from voicebridge.providers.base import (
    ALERT_SPEAK_INSTRUCTIONS,
    ProviderError,
    ProviderEvent,
    RealtimeConnection,
    ToolCall,
    connect_websocket,
    parse_tool_arguments,
)
from voicebridge.tools import openai_tool


def openai_websocket_url(base_url: str, model: str) -> str:
    separator = "&" if "?" in base_url else "?"
    return f"{base_url}{separator}model={quote(model)}"


_VAD_EAGERNESS = {"auto", "low", "medium", "high"}
_NOISE_REDUCTION = {"near_field", "far_field"}


def build_openai_session_update(
    *,
    model: str,
    voice: str,
    instructions: str,
    tools: list[dict],
    surface: str,
    transcription_model: str = "",
    vad_eagerness: str = "auto",
    noise_reduction: str = "near_field",
) -> dict:
    codec = SurfaceCodec("openai", surface)
    input_format, output_format = codec.openai_format()
    eagerness = (vad_eagerness or "auto").strip().lower()
    if eagerness not in _VAD_EAGERNESS:
        eagerness = "auto"
    reduction = (noise_reduction or "near_field").strip().lower()
    if reduction in {"off", "none", "false", "disabled"}:
        noise: dict | None = None
    elif reduction in _NOISE_REDUCTION:
        noise = {"type": reduction}
    else:
        noise = {"type": "near_field"}
    # Semantic VAD waits for the end of a thought instead of a short silence,
    # which is what was making phone turns cut the caller off. Near-field
    # noise reduction is the phone / handset profile.
    audio_input: dict = {
        "format": input_format,
        "noise_reduction": noise,
        "turn_detection": {
            "type": "semantic_vad",
            "eagerness": eagerness,
            "create_response": True,
            "interrupt_response": True,
        },
    }
    if transcription_model.strip():
        audio_input["transcription"] = {"model": transcription_model.strip()}
    return {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "model": model,
            "output_modalities": ["audio"],
            "instructions": instructions,
            "tools": [openai_tool(tool) for tool in tools],
            "tool_choice": "auto",
            "audio": {
                "input": audio_input,
                "output": {
                    "format": output_format,
                    "voice": voice,
                },
            },
        },
    }


def _decode_audio(delta: str) -> bytes:
    if not delta:
        return b""
    try:
        return base64.b64decode(delta)
    except Exception:
        return b""


def _tool_event(call_id, name, arguments) -> ProviderEvent | None:
    if not call_id or not name:
        return None
    return ProviderEvent(
        kind="tool_call",
        tool_call=ToolCall(call_id=str(call_id), name=str(name), arguments=parse_tool_arguments(arguments)),
    )


def parse_openai_message(message: dict) -> list[ProviderEvent]:
    kind = str(message.get("type") or "")
    events: list[ProviderEvent] = []
    if kind in {"response.output_audio.delta", "response.audio.delta"}:
        audio = _decode_audio(str(message.get("delta") or ""))
        if audio:
            events.append(ProviderEvent(kind="audio", audio=audio))
    elif kind in {"response.output_audio_transcript.delta", "response.audio_transcript.delta"}:
        text = str(message.get("delta") or "")
        if text:
            events.append(ProviderEvent(kind="transcript", role="assistant", text=text, final=False))
    elif kind in {"response.output_audio_transcript.done", "response.audio_transcript.done"}:
        text = str(message.get("transcript") or "")
        if text:
            events.append(ProviderEvent(kind="transcript", role="assistant", text=text, final=True))
    elif kind in {
        "conversation.item.input_audio_transcription.completed",
        "conversation.item.input_audio_transcription.done",
    }:
        text = str(message.get("transcript") or "")
        if text:
            events.append(ProviderEvent(kind="transcript", role="user", text=text, final=True))
    elif kind == "conversation.item.input_audio_transcription.delta":
        text = str(message.get("delta") or message.get("transcript") or "")
        if text:
            events.append(ProviderEvent(kind="transcript", role="user", text=text, final=False))
    elif kind == "input_audio_buffer.speech_started":
        events.append(ProviderEvent(kind="speech_started"))
    elif kind == "response.created":
        events.append(ProviderEvent(kind="response_started"))
    elif kind == "response.function_call_arguments.done":
        event = _tool_event(message.get("call_id"), message.get("name"), message.get("arguments"))
        if event:
            events.append(event)
    elif kind == "response.done":
        events.append(ProviderEvent(kind="response_done"))
        output = (message.get("response") or {}).get("output") or []
        if isinstance(output, list):
            for item in output:
                if isinstance(item, dict) and item.get("type") == "function_call":
                    event = _tool_event(item.get("call_id"), item.get("name"), item.get("arguments"))
                    if event:
                        events.append(event)
    elif kind == "error":
        detail = message.get("error")
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("code") or "error"
        events.append(ProviderEvent(kind="error", detail=str(detail or "error")))
    return events


class OpenAIRealtimeSession(RealtimeConnection):
    def __init__(self, settings, surface: str, instructions: str, tools: list[dict], connector=None):
        self.settings = settings
        self.surface = surface
        self.instructions = instructions
        self.tools = tools
        super().__init__(connector or self._default_connect)

    def opening_message(self) -> dict:
        return build_openai_session_update(
            model=self.settings.openai_model,
            voice=self.settings.openai_voice,
            instructions=self.instructions,
            tools=self.tools,
            surface=self.surface,
            transcription_model=self.settings.resolved_transcription_model(),
            vad_eagerness=self.settings.openai_vad_eagerness,
            noise_reduction=self.settings.openai_noise_reduction,
        )

    def is_ready_message(self, message: dict) -> bool:
        return message.get("type") == "session.updated"

    def parse_message(self, message: dict) -> list[ProviderEvent]:
        return parse_openai_message(message)

    def websocket_url(self) -> str:
        return openai_websocket_url(self.settings.openai_base_url, self.settings.openai_model)

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.settings.openai_api_key}"}

    async def _default_connect(self):
        try:
            return await connect_websocket(self.websocket_url(), self.headers())
        except Exception:
            raise ProviderError("OpenAI realtime connection failed")

    async def send_audio(self, payload: bytes) -> None:
        if not payload:
            return
        await self.send_json(
            {
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(payload).decode("ascii"),
            }
        )

    async def commit_tool_result(self, call_id: str, name: str, result: dict) -> None:
        await self.send_json(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": json.dumps(result),
                },
            }
        )
        await self.send_json({"type": "response.create"})

    async def greet(self, caller_name: str | None = None) -> None:
        await self.send_json(
            {
                "type": "response.create",
                "response": {
                    "instructions": pickup_greeting_instruction(caller_name),
                    "tool_choice": "none",
                },
            }
        )

    async def speak(self, text: str) -> None:
        await self.send_json(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            }
        )
        await self.send_json(
            {
                "type": "response.create",
                "response": {
                    "instructions": (
                        "Respond out loud to the latest user message immediately. "
                        "Keep it brief and natural."
                    )
                },
            }
        )

    async def announce_alert(self, text: str) -> None:
        await self.send_json(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            }
        )
        await self.send_json(
            {
                "type": "response.create",
                "response": {
                    "instructions": ALERT_SPEAK_INSTRUCTIONS,
                    "tool_choice": "none",
                },
            }
        )

    async def cancel(self) -> None:
        await self.send_json({"type": "response.cancel"})
