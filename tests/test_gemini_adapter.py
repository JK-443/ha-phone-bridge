from __future__ import annotations

import asyncio
import base64
import json

import pytest

from voicebridge.config import Settings
from voicebridge.providers.gemini_live import (
    GeminiLiveSession,
    build_gemini_setup,
    parse_gemini_message,
)
from voicebridge.tools import TOOL_SPECS


class FakeSocket:
    def __init__(self):
        self.sent = []
        self.queue = asyncio.Queue()
        self.sent_event = asyncio.Event()

    async def send(self, data):
        self.sent.append(data)
        self.sent_event.set()

    async def recv(self):
        return await self.queue.get()

    async def close(self):
        await self.queue.put(None)

    def push(self, payload):
        self.queue.put_nowait(payload if isinstance(payload, str) else json.dumps(payload))


def _settings() -> Settings:
    return Settings(
        provider="gemini",
        gemini_api_key="gem-test",
        gemini_model="gemini-live-1",
        gemini_voice="Puck",
        data_dir="/tmp",
    )


def test_setup_message_selects_audio_tools_and_model():
    message = build_gemini_setup(
        model="gemini-live-1",
        voice="Puck",
        instructions="Be brief.",
        tools=TOOL_SPECS,
    )
    setup = message["setup"]
    assert setup["model"] == "models/gemini-live-1"
    assert setup["generationConfig"]["responseModalities"] == ["AUDIO"]
    assert setup["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Puck"
    names = {item["name"] for item in setup["tools"][0]["functionDeclarations"]}
    assert "call_service" in names
    assert "get_entity_state" in names
    assert setup["realtimeInputConfig"]["automaticActivityDetection"] == {}
    assert setup["systemInstruction"]["parts"][0]["text"] == "Be brief."


def test_parse_audio_interruption_and_tool_call():
    audio_bytes = b"\x01\x02\x03\x04"
    events = parse_gemini_message(
        {
            "serverContent": {
                "modelTurn": {
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": "audio/pcm;rate=24000",
                                "data": base64.b64encode(audio_bytes).decode(),
                            }
                        }
                    ]
                },
                "outputTranscription": {"text": "Checking the alarm.", "finished": True},
            }
        }
    )
    assert events[0].kind == "transcript"
    assert any(event.kind == "audio" and event.audio == audio_bytes for event in events)
    interrupted = parse_gemini_message({"serverContent": {"interrupted": True}})
    assert interrupted[0].kind == "interrupted"
    assert interrupted[-1].kind == "response_done"
    speech = parse_gemini_message({"server_content": {"speech_state": "SPEECH"}})
    assert speech[0].kind == "speech_started"
    tool = parse_gemini_message(
        {
            "toolCall": {
                "functionCalls": [
                    {"id": "fn_1", "name": "search_entities", "args": {"domain": "sensor", "query": "battery"}}
                ]
            }
        }
    )
    assert tool[0].tool_call.call_id == "fn_1"
    assert tool[0].tool_call.arguments["query"] == "battery"


async def _start(session, socket):
    task = asyncio.create_task(session.start())
    await asyncio.wait_for(socket.sent_event.wait(), 1)
    socket.push({"setupComplete": {}})
    await asyncio.wait_for(task, 1)


@pytest.mark.asyncio
async def test_session_sends_16k_pcm_tool_responses_and_alerts():
    socket = FakeSocket()

    async def connect():
        return socket

    session = GeminiLiveSession(_settings(), "twilio", "Be brief.", TOOL_SPECS, connector=connect)
    await _start(session, socket)
    setup = json.loads(socket.sent[0])["setup"]
    assert setup["model"] == "models/gemini-live-1"
    assert setup["generationConfig"]["responseModalities"] == ["AUDIO"]

    await session.send_audio(b"\x00\x01" * 16)
    audio = json.loads(socket.sent[-1])
    assert audio["realtimeInput"]["audio"]["mimeType"] == "audio/pcm;rate=16000"
    assert base64.b64decode(audio["realtimeInput"]["audio"]["data"]) == b"\x00\x01" * 16

    await session.cancel()
    assert len(socket.sent) == 2

    await session.announce_alert("URGENT HOUSEHOLD ALERT. Speak this now.")
    spoken = json.loads(socket.sent[-1])
    assert spoken["clientContent"]["turnComplete"] is True
    alert_text = spoken["clientContent"]["turns"][0]["parts"][0]["text"]
    assert "URGENT HOUSEHOLD ALERT" in alert_text
    assert "Do not call any tools" in alert_text
    assert "Speak the alert text out loud immediately" in alert_text

    await session.greet("Alex")
    greeted = json.loads(socket.sent[-1])
    assert greeted["clientContent"]["turnComplete"] is True
    greet_text = greeted["clientContent"]["turns"][0]["parts"][0]["text"]
    assert "Hey Alex, what can I do for you?" in greet_text
    assert "Always greet" not in greet_text

    socket.push(
        {"toolCall": {"functionCalls": [{"id": "fn_2", "name": "get_summary", "args": {}}]}}
    )
    event = await asyncio.wait_for(session.events().__anext__(), 1)
    assert event.kind == "tool_call"
    await session.commit_tool_result("fn_2", event.tool_call.name, {"ok": True, "summary": {}})
    response = json.loads(socket.sent[-1])
    function_response = response["toolResponse"]["functionResponses"][0]
    assert function_response["id"] == "fn_2"
    assert function_response["name"] == "get_summary"
    assert function_response["response"]["ok"] is True
    await session.close()
