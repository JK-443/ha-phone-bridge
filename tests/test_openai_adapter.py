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
from voicebridge.session import detail_logging_enabled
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
    assert session["audio"]["input"]["turn_detection"] == {
        "type": "semantic_vad",
        "eagerness": "auto",
        "create_response": True,
        "interrupt_response": True,
    }
    assert session["audio"]["input"]["noise_reduction"] == {"type": "near_field"}
    assert session["audio"]["output"]["voice"] == "marin"
    names = {tool["name"] for tool in session["tools"]}
    assert names == {
        "search_entities",
        "get_entity_state",
        "get_entity_history",
        "list_areas",
        "get_summary",
        "get_service_schema",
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
    assert audio["input"]["turn_detection"]["type"] == "semantic_vad"
    assert audio["input"]["noise_reduction"] == {"type": "near_field"}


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

    await session.speak("Please say goodbye.")
    spoken = "\n".join(socket.sent[-2:])
    assert "Please say goodbye." in spoken
    assert "response.create" in spoken

    await session.announce_alert("URGENT HOUSEHOLD ALERT. The kitchen leak sensor is wet.")
    alert_item = json.loads(socket.sent[-2])
    alert_response = json.loads(socket.sent[-1])
    assert "kitchen leak sensor" in alert_item["item"]["content"][0]["text"]
    assert alert_response["type"] == "response.create"
    assert alert_response["response"]["tool_choice"] == "none"
    assert "Do not call any tools" in alert_response["response"]["instructions"]
    assert "Speak the alert text out loud immediately" in alert_response["response"]["instructions"]

    await session.greet("Alex")
    greeted = json.loads(socket.sent[-1])
    assert greeted["type"] == "response.create"
    assert greeted["response"]["tool_choice"] == "none"
    assert "Hey Alex, what can I do for you?" in greeted["response"]["instructions"]
    assert "Always greet" not in greeted["response"]["instructions"]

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


def test_semantic_vad_eagerness_and_noise_reduction_are_configurable():
    low = build_openai_session_update(
        model="gpt-realtime-2.1-mini",
        voice="marin",
        instructions="Be brief.",
        tools=TOOL_SPECS,
        surface="twilio",
        vad_eagerness="low",
        noise_reduction="far_field",
    )
    audio = low["session"]["audio"]["input"]
    assert audio["turn_detection"]["type"] == "semantic_vad"
    assert audio["turn_detection"]["eagerness"] == "low"
    assert audio["turn_detection"]["interrupt_response"] is True
    assert audio["noise_reduction"] == {"type": "far_field"}
    off = build_openai_session_update(
        model="gpt-realtime-2.1-mini",
        voice="marin",
        instructions="Be brief.",
        tools=[],
        surface="browser",
        vad_eagerness="nope",
        noise_reduction="off",
    )
    assert off["session"]["audio"]["input"]["turn_detection"]["eagerness"] == "auto"
    assert off["session"]["audio"]["input"]["noise_reduction"] is None


def test_log_transcripts_defaults_the_transcription_model():
    assert Settings(log_transcripts=False).resolved_transcription_model() == ""
    assert Settings(log_transcripts=True).resolved_transcription_model() == "gpt-4o-mini-transcribe"
    explicit = Settings(log_transcripts=True, openai_transcription_model="gpt-4o-transcribe")
    assert explicit.resolved_transcription_model() == "gpt-4o-transcribe"
    assert Settings(openai_vad_eagerness="nope").openai_vad_eagerness == "auto"
    assert Settings(openai_noise_reduction="").openai_noise_reduction == "near_field"
    assert detail_logging_enabled(log_transcripts=False, log_level="info") is False
    assert detail_logging_enabled(log_transcripts=True, log_level="warning") is True
    assert detail_logging_enabled(log_transcripts=False, log_level="debug") is True
    session = OpenAIRealtimeSession(
        _settings(log_transcripts=True, openai_vad_eagerness="low"),
        "twilio",
        "Be brief.",
        TOOL_SPECS,
    )
    opening = session.opening_message()
    audio = opening["session"]["audio"]["input"]
    assert audio["transcription"]["model"] == "gpt-4o-mini-transcribe"
    assert audio["turn_detection"]["eagerness"] == "low"
    assert audio["noise_reduction"] == {"type": "near_field"}
    assert "semantic_vad" == audio["turn_detection"]["type"]
