from __future__ import annotations

import asyncio

import numpy as np
import pytest

from voicebridge.audio import SurfaceCodec, pcm16_bytes_to_mulaw
from voicebridge.providers.base import ProviderEvent, ToolCall
from voicebridge.session import SessionRunner
from voicebridge.sinks import TwilioMediaSink


class FakeProvider:
    def __init__(self):
        self.audio = []
        self.results = []
        self.spoken = []
        self.cancels = 0
        self.closed = False
        self._events = asyncio.Queue()

    async def start(self):
        return None

    async def send_audio(self, payload):
        self.audio.append(payload)

    async def commit_tool_result(self, call_id, name, result):
        self.results.append((call_id, name, result))

    async def speak(self, text):
        self.spoken.append(text)

    async def cancel(self):
        self.cancels += 1

    async def close(self):
        self.closed = True
        await self._events.put(None)

    async def events(self):
        while True:
            event = await self._events.get()
            if event is None:
                return
            yield event


class FakeSink:
    def __init__(self):
        self.audio_out = []
        self.clears = 0
        self.transcripts = []
        self.ended_reasons = []
        self.started_meta = []
        self.messages = []
        self.hangups = 0

    async def started(self, meta):
        self.started_meta.append(meta)

    async def audio(self, payload):
        self.audio_out.append(payload)

    async def barge_in(self):
        self.clears += 1

    async def transcript(self, role, text, final):
        self.transcripts.append((role, text, final))

    async def status_message(self, message):
        self.messages.append(message)

    async def ended(self, reason):
        self.ended_reasons.append(reason)

    async def hangup(self):
        self.hangups += 1


class FakeWebSocket:
    def __init__(self):
        self.sent = []

    async def send_json(self, payload):
        self.sent.append(payload)

    async def close(self):
        self.sent.append({"closed": True})


@pytest.mark.asyncio
async def test_duration_cap_ends_the_session():
    provider = FakeProvider()
    sink = FakeSink()
    delays = []

    async def sleeper(seconds):
        delays.append(seconds)

    runner = SessionRunner(
        provider=provider,
        codec=SurfaceCodec("openai", "twilio"),
        sink=sink,
        tools=None,
        budget_seconds=12,
        sleeper=sleeper,
        goodbye_grace=0,
    )

    async def inbound():
        await runner._stop.wait()
        if False:
            yield b""

    await runner.run(inbound())
    assert delays == [12]
    assert runner.stop_reason == "duration_cap"
    assert sink.ended_reasons == ["duration_cap"]
    assert provider.closed is True


@pytest.mark.asyncio
async def test_barge_in_cancels_openai_and_clears_twilio():
    provider = FakeProvider()
    sink = FakeSink()
    runner = SessionRunner(
        provider=provider,
        codec=SurfaceCodec("openai", "twilio"),
        sink=sink,
        tools=None,
        budget_seconds=30,
        goodbye_grace=0,
    )
    runner.response_active = True
    await runner.handle_event(ProviderEvent(kind="speech_started"))
    assert sink.clears == 1
    assert provider.cancels == 1
    await runner.handle_event(ProviderEvent(kind="speech_started"))
    assert sink.clears == 2
    assert provider.cancels == 1


@pytest.mark.asyncio
async def test_gemini_telephony_audio_is_transcoded_both_ways():
    provider = FakeProvider()
    sink = FakeSink()
    codec = SurfaceCodec("gemini", "twilio")
    runner = SessionRunner(
        provider=provider,
        codec=codec,
        sink=sink,
        tools=None,
        budget_seconds=30,
        goodbye_grace=0,
    )
    tone = np.rint(np.sin(2 * np.pi * 300 * np.arange(160) / 8000) * 4000).astype(np.int16)
    mulaw = pcm16_bytes_to_mulaw(tone.tobytes())
    await runner._pump_in(_once(mulaw))
    assert provider.audio
    assert provider.audio[0] != mulaw
    assert len(provider.audio[0]) > len(mulaw)

    outbound = np.rint(np.sin(2 * np.pi * 300 * np.arange(480) / 24000) * 4000).astype(np.int16).tobytes()
    await runner.handle_event(ProviderEvent(kind="audio", audio=outbound))
    assert sink.audio_out
    assert sink.audio_out[0] != outbound
    assert len(sink.audio_out[0]) < len(outbound)


async def _once(chunk: bytes):
    yield chunk


@pytest.mark.asyncio
async def test_tool_call_is_executed_and_returned():
    provider = FakeProvider()
    sink = FakeSink()

    async def tools(name, arguments):
        assert name == "get_entity_state"
        return {"ok": True, "entity_id": arguments["entity_id"]}

    runner = SessionRunner(
        provider=provider,
        codec=SurfaceCodec("openai", "browser"),
        sink=sink,
        tools=tools,
        budget_seconds=30,
        goodbye_grace=0,
    )
    await runner.handle_event(
        ProviderEvent(
            kind="tool_call",
            tool_call=ToolCall("call_1", "get_entity_state", {"entity_id": "sensor.camera_battery"}),
        )
    )
    assert provider.results == [("call_1", "get_entity_state", {"ok": True, "entity_id": "sensor.camera_battery"})]


@pytest.mark.asyncio
async def test_twilio_sink_sends_clear_on_barge_in():
    socket = FakeWebSocket()
    sink = TwilioMediaSink(socket, "MZ1", "CA1", hangup=_noop)
    await sink.barge_in()
    await sink.audio(b"\xff\x00")
    assert socket.sent[0] == {"event": "clear", "streamSid": "MZ1"}
    assert socket.sent[1]["event"] == "media"
    assert socket.sent[1]["streamSid"] == "MZ1"


async def _noop(_call_sid):
    return None
