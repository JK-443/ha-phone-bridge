from __future__ import annotations

import asyncio
import base64
import json

import pytest

from voicebridge.config import Settings
from voicebridge.providers.openai_realtime import (
    OpenAIRealtimeSession,
    build_openai_session_update,
    parse_openai_message,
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
        item = await self.queue.get()
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self):
        await self.queue.put(None)

    def push(self, payload):
        self.queue.put_nowait(payload if isinstance(payload, str) else json.dumps(payload))


def _settings(**updates) -> Settings:
    base = dict(
        provider="openai",
        openai_api_key="sk-test",
        openai_model="gpt-realtime-2.1-mini",
        openai_voice="marin",
        data_dir="/tmp",
    )
    base.update(updates)
    return Settings(**base)


def test_twilio_session_update_uses_pcmu_without_a_rate():
    message = build_openai_session_update(
        model="gpt-realtime-2.1-mini",
        voice="marin",
        instructions="Be brief.",
        tools=TOOL_SPECS,
        surface="twilio",
    )
    session = message["session"]
    assert message["type"] == "session.update"
    assert session["type"] == "realtime"
    assert session["model"] == "gpt-realtime-2.1-mini"
    assert session["output_modalities"] == ["audio"]
    assert session["audio"]["input"]["format"] == {"type": "audio/pcmu"}
    assert session["audio"]["output"]["format"] == {"type": "audio/pcmu"}
    assert "rate" not in session["audio"]["input"]["format"]
    assert "rate" not in session["audio"]["output"]["format"]
    assert session["audio"]["input"]["turn_detection"]["type"] == "server_vad"
    assert session["audio"]["output"]["voice"] == "marin"
    names = {tool["name"] for tool in session["tools"]}
    assert names == {
        "search_entities",
        "get_entity_state",
        "get_entity_history",
        "list_areas",
        "get_summary",
        "call_service",
    }
    assert all(tool["type"] == "function" for tool in session["tools"])


def test_browser_session_update_uses_24k_pcm():
    message = build_openai_session_update(
        model="gpt-realtime-2.1-mini",
        voice="marin",
        instructions="Be brief.",
        tools=TOOL_SPECS,
        surface="browser",
        transcription_model="gpt-4o-mini-transcribe",
    )
    audio = message["session"]["audio"]
    assert audio["input"]["format"] == {"type": "audio/pcm", "rate": 24000}
    assert audio["output"]["format"] == {"type": "audio/pcm", "rate": 24000}
    assert audio["input"]["transcription"]["model"] == "gpt-4o-mini-transcribe"


def test_parse_audio_transcript_speech_and_tool_call():
    audio = parse_openai_message(
        {"type": "response.output_audio.delta", "delta": base64.b64encode(b"\xff\x00").decode()}
    )
    assert audio[0].kind == "audio"
    assert audio[0].audio == b"\xff\x00"
    speech = parse_openai_message({"type": "input_audio_buffer.speech_started"})
    assert speech[0].kind == "speech_started"
    transcript = parse_openai_message(
        {"type": "response.output_audio_transcript.delta", "delta": "The kitchen "}
    )
    assert transcript[0].text == "The kitchen "
    assert transcript[0].role == "assistant"
    tool = parse_openai_message(
        {
            "type": "response.function_call_arguments.done",
            "call_id": "call_1",
            "name": "get_entity_state",
            "arguments": '{"entity_id":"light.kitchen"}',
        }
    )
    assert tool[0].tool_call.name == "get_entity_state"
    assert tool[0].tool_call.arguments == {"entity_id": "light.kitchen"}


async def _start(session: OpenAIRealtimeSession, socket: FakeSocket):
    task = asyncio.create_task(session.start())
    await asyncio.wait_for(socket.sent_event.wait(), 1)
    socket.push({"type": "session.updated"})
    await asyncio.wait_for(task, 1)


@pytest.mark.asyncio
async def test_session_sends_audio_tool_results_cancel_and_alert():
    socket = FakeSocket()

    async def connect():
        return socket

    session = OpenAIRealtimeSession(_settings(), "twilio", "Be brief.", TOOL_SPECS, connector=connect)
    await _start(session, socket)
    opening = json.loads(socket.sent[0])
    assert opening["session"]["audio"]["input"]["format"] == {"type": "audio/pcmu"}

    await session.send_audio(b"\xff\x7f")
    appended = json.loads(socket.sent[-1])
    assert appended["type"] == "input_audio_buffer.append"
    assert base64.b64decode(appended["audio"]) == b"\xff\x7f"

    await session.cancel()
    assert json.loads(socket.sent[-1])["type"] == "response.cancel"

    await session.speak("URGENT HOUSEHOLD ALERT. The kitchen leak sensor is wet.")
    spoken = "\n".join(socket.sent[-2:])
    assert "kitchen leak sensor" in spoken
    assert "response.create" in spoken

    await session.commit_tool_result("call_1", "get_entity_state", {"ok": True, "state": "on"})
    created = json.loads(socket.sent[-2])
    assert created["item"]["type"] == "function_call_output"
    assert created["item"]["call_id"] == "call_1"
    assert json.loads(socket.sent[-1])["type"] == "response.create"
    await session.close()


@pytest.mark.asyncio
async def test_duplicate_tool_call_ids_are_emitted_once():
    socket = FakeSocket()

    async def connect():
        return socket

    session = OpenAIRealtimeSession(_settings(), "twilio", "Be brief.", TOOL_SPECS, connector=connect)
    await _start(session, socket)
    socket.push(
        {
            "type": "response.function_call_arguments.done",
            "call_id": "call_9",
            "name": "get_summary",
            "arguments": "{}",
        }
    )
    socket.push(
        {
            "type": "response.done",
            "response": {
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "call_9",
                        "name": "get_summary",
                        "arguments": "{}",
                    }
                ]
            },
        }
    )
    events = session.events()
    first = await asyncio.wait_for(events.__anext__(), 1)
    second = await asyncio.wait_for(events.__anext__(), 1)
    assert {first.kind, second.kind} == {"tool_call", "response_done"}
    tool_events = [event for event in (first, second) if event.kind == "tool_call"]
    assert len(tool_events) == 1
    assert tool_events[0].tool_call.name == "get_summary"
    await session.close()
