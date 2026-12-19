"""Gemini Live API session over the BidiGenerateContent WebSocket."""

from __future__ import annotations

import base64
from urllib.parse import quote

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
from voicebridge.tools import gemini_tool


def gemini_model_resource(model: str) -> str:
    name = (model or "").strip()
    if name.startswith("models/") or "/models/" in name:
        return name
    return f"models/{name}"


def gemini_websocket_url(base_url: str, api_key: str) -> str:
    separator = "&" if "?" in base_url else "?"
    return f"{base_url}{separator}key={quote(api_key, safe='')}"


def build_gemini_setup(
    *,
    model: str,
    voice: str,
    instructions: str,
    tools: list[dict],
) -> dict:
    return {
        "setup": {
            "model": gemini_model_resource(model),
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}},
                },
            },
            "systemInstruction": {"parts": [{"text": instructions}]},
            "tools": [{"functionDeclarations": [gemini_tool(tool) for tool in tools]}],
            "realtimeInputConfig": {"automaticActivityDetection": {}},
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
        }
    }


def _pick(mapping: dict | None, *keys):
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def _transcription_events(blob, role: str) -> list[ProviderEvent]:
    if not isinstance(blob, dict):
        return []
    text = blob.get("text") or ""
    if not text:
        return []
    return [
        ProviderEvent(
            kind="transcript",
            role=role,
            text=str(text),
            final=bool(blob.get("finished")),
        )
    ]


def parse_gemini_message(message: dict) -> list[ProviderEvent]:
    events: list[ProviderEvent] = []
    server = _pick(message, "serverContent", "server_content")
    if isinstance(server, dict):
        if server.get("interrupted") is True:
            events.append(ProviderEvent(kind="interrupted"))
        speech = _pick(server, "speechState", "speech_state")
        if speech in {"SPEECH", "speech"}:
            events.append(ProviderEvent(kind="speech_started"))
        events.extend(
            _transcription_events(
                _pick(server, "inputTranscription", "input_transcription", "interimInputTranscription"),
                "user",
            )
        )
        events.extend(
            _transcription_events(
                _pick(server, "outputTranscription", "output_transcription"),
                "assistant",
            )
        )
        model_turn = _pick(server, "modelTurn", "model_turn") or {}
        parts = model_turn.get("parts") if isinstance(model_turn, dict) else None
        if isinstance(parts, list):
            for part in parts:
                if not isinstance(part, dict):
                    continue
                inline = _pick(part, "inlineData", "inline_data")
                if isinstance(inline, dict) and inline.get("data"):
                    try:
                        audio = base64.b64decode(str(inline["data"]))
                    except Exception:
                        audio = b""
                    if audio:
                        events.append(ProviderEvent(kind="audio", audio=audio))
                if part.get("text"):
                    events.append(
                        ProviderEvent(
                            kind="transcript",
                            role="assistant",
                            text=str(part["text"]),
                            final=False,
                        )
                    )
        turn_done = server.get("turnComplete") is True or server.get("turn_complete") is True
        # Interruption ends the model turn. Emitting response_done after any
        # audio in this same message lets the session drop that tail, then play
        # the next reply.
        if turn_done or server.get("interrupted") is True:
            events.append(ProviderEvent(kind="response_done"))

    events.extend(_transcription_events(message.get("inputTranscription"), "user"))
    events.extend(_transcription_events(message.get("outputTranscription"), "assistant"))

    tool_call = _pick(message, "toolCall", "tool_call")
    if isinstance(tool_call, dict):
        calls = tool_call.get("functionCalls") or tool_call.get("function_calls") or []
        if isinstance(calls, list):
            for call in calls:
                if not isinstance(call, dict) or not call.get("id") or not call.get("name"):
                    continue
                events.append(
                    ProviderEvent(
                        kind="tool_call",
                        tool_call=ToolCall(
                            call_id=str(call["id"]),
                            name=str(call["name"]),
                            arguments=parse_tool_arguments(call.get("args") if "args" in call else call.get("arguments")),
                        ),
                    )
                )

    cancelled = _pick(message, "toolCallCancellation", "tool_call_cancellation")
    if isinstance(cancelled, dict):
        for call_id in cancelled.get("ids") or []:
            events.append(ProviderEvent(kind="tool_cancelled", detail=str(call_id)))
    return events


class GeminiLiveSession(RealtimeConnection):
    def __init__(self, settings, surface: str, instructions: str, tools: list[dict], connector=None):
        self.settings = settings
        self.surface = surface
        self.instructions = instructions
        self.tools = tools
        super().__init__(connector or self._default_connect)

    def opening_message(self) -> dict:
        return build_gemini_setup(
            model=self.settings.gemini_model,
            voice=self.settings.gemini_voice,
            instructions=self.instructions,
            tools=self.tools,
        )

    def is_ready_message(self, message: dict) -> bool:
        return "setupComplete" in message or "setup_complete" in message

    def parse_message(self, message: dict) -> list[ProviderEvent]:
        events = parse_gemini_message(message)
        for event in events:
            if event.kind == "tool_call" and event.tool_call is not None:
                self._tool_names[event.tool_call.call_id] = event.tool_call.name
        return events

    def websocket_url(self) -> str:
        return gemini_websocket_url(self.settings.gemini_ws_url, self.settings.gemini_api_key)

    async def _default_connect(self):
        try:
            return await connect_websocket(self.websocket_url(), {})
        except Exception:
            # Do not chain the socket error: its text can contain the request URL.
            raise ProviderError("Gemini Live connection failed")

    async def send_audio(self, payload: bytes) -> None:
        if not payload:
            return
        await self.send_json(
            {
                "realtimeInput": {
                    "audio": {
                        "data": base64.b64encode(payload).decode("ascii"),
                        "mimeType": "audio/pcm;rate=16000",
                    }
                }
            }
        )

    async def commit_tool_result(self, call_id: str, name: str, result: dict) -> None:
        function_name = name or self._tool_names.get(call_id) or "tool"
        body = result if isinstance(result, dict) else {"result": result}
        await self.send_json(
            {
                "toolResponse": {
                    "functionResponses": [
                        {"id": call_id, "name": function_name, "response": body},
                    ]
                }
            }
        )

    async def greet(self, caller_name: str | None = None) -> None:
        await self.send_json(
            {
                "clientContent": {
                    "turns": [
                        {
                            "role": "user",
                            "parts": [{"text": pickup_greeting_instruction(caller_name)}],
                        }
                    ],
                    "turnComplete": True,
                }
            }
        )

    async def speak(self, text: str) -> None:
        await self.send_json(
            {
                "clientContent": {
                    "turns": [{"role": "user", "parts": [{"text": text}]}],
                    "turnComplete": True,
                }
            }
        )

    async def announce_alert(self, text: str) -> None:
        spoken = f"{ALERT_SPEAK_INSTRUCTIONS} Alert: {text}"
        await self.send_json(
            {
                "clientContent": {
                    "turns": [{"role": "user", "parts": [{"text": spoken}]}],
                    "turnComplete": True,
                }
            }
        )

    async def cancel(self) -> None:
        # Gemini Live interrupts from the server (`serverContent.interrupted`).
        # Clearing the local playback buffer is the client-side half of barge-in.
        return None
