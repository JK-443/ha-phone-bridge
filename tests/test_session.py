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
        self.greeted = 0
        self.greet_name = None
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

    async def greet(self, caller_name=None):
        self.greeted += 1
        self.greet_name = caller_name

    async def announce_alert(self, text):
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
    assert provider.greeted == 0
    assert provider.spoken == []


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
    await _finish_tools(runner)
    assert provider.results == [("call_1", "get_entity_state", {"ok": True, "entity_id": "sensor.camera_battery"})]


@pytest.mark.asyncio
async def test_twilio_sink_sends_clear_on_barge_in():
    socket = FakeWebSocket()
    sink = TwilioMediaSink(socket, "MZ1", "CA1", hangup=_noop)
    await sink.audio(b"\xff\x00")
    await sink.barge_in()
    await sink.audio(b"\x00\xff")
    assert socket.sent[0]["event"] == "media"
    assert socket.sent[1] == {"event": "clear", "streamSid": "MZ1"}
    assert len(socket.sent) == 2
    await sink.resume_audio()
    await sink.audio(b"\x01\x02")
    assert socket.sent[2]["event"] == "media"
    assert socket.sent[2]["streamSid"] == "MZ1"


async def _noop(_call_sid):
    return None


async def _finish_tools(runner):
    if runner._tool_tasks:
        await asyncio.gather(*list(runner._tool_tasks))


@pytest.mark.asyncio
async def test_barge_in_drops_audio_until_the_reply_finishes():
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
    await runner.handle_event(ProviderEvent(kind="audio", audio=b"\x01\x02"))
    runner.response_active = True
    await runner.handle_event(ProviderEvent(kind="speech_started"))
    await runner.handle_event(ProviderEvent(kind="audio", audio=b"\x03\x04"))
    assert sink.audio_out == [b"\x01\x02"]
    assert sink.clears == 1
    assert provider.cancels == 1
    await runner.handle_event(ProviderEvent(kind="response_done"))
    await runner.handle_event(ProviderEvent(kind="audio", audio=b"\x05\x06"))
    assert sink.audio_out == [b"\x01\x02", b"\x05\x06"]


@pytest.mark.asyncio
async def test_idle_speech_clears_twilio_without_blocking_the_next_reply():
    provider = FakeProvider()
    socket = FakeWebSocket()
    sink = TwilioMediaSink(socket, "MZ9", "CA9", hangup=_noop)
    runner = SessionRunner(
        provider=provider,
        codec=SurfaceCodec("openai", "twilio"),
        sink=sink,
        tools=None,
        budget_seconds=30,
        goodbye_grace=0,
    )
    await runner.handle_event(ProviderEvent(kind="speech_started"))
    assert socket.sent == [{"event": "clear", "streamSid": "MZ9"}]
    assert provider.cancels == 0
    await runner.handle_event(ProviderEvent(kind="audio", audio=b"\x11\x22"))
    assert [item["event"] for item in socket.sent] == ["clear", "media"]


@pytest.mark.asyncio
async def test_twilio_clear_is_immediate_and_holds_the_interrupted_reply():
    provider = FakeProvider()
    socket = FakeWebSocket()
    sink = TwilioMediaSink(socket, "MZ1", "CA1", hangup=_noop)
    runner = SessionRunner(
        provider=provider,
        codec=SurfaceCodec("openai", "twilio"),
        sink=sink,
        tools=None,
        budget_seconds=30,
        goodbye_grace=0,
    )
    runner.response_active = True
    await runner.handle_event(ProviderEvent(kind="audio", audio=b"\xff\x00"))
    await runner.handle_event(ProviderEvent(kind="speech_started"))
    await runner.handle_event(ProviderEvent(kind="audio", audio=b"\x00\xff"))
    assert [item["event"] for item in socket.sent] == ["media", "clear"]
    assert socket.sent[1] == {"event": "clear", "streamSid": "MZ1"}
    assert provider.cancels == 1
    await runner.handle_event(ProviderEvent(kind="response_done"))
    await runner.handle_event(ProviderEvent(kind="audio", audio=b"\x01\x02"))
    assert [item["event"] for item in socket.sent] == ["media", "clear", "media"]


@pytest.mark.asyncio
async def test_barge_in_during_a_tool_call_still_clears_playback():
    provider = FakeProvider()
    sink = FakeSink()
    started = asyncio.Event()
    release = asyncio.Event()

    async def tools(_name, _arguments):
        started.set()
        await release.wait()
        return {"ok": True, "count": 0}

    runner = SessionRunner(
        provider=provider,
        codec=SurfaceCodec("openai", "twilio"),
        sink=sink,
        tools=tools,
        budget_seconds=30,
        goodbye_grace=0,
    )
    runner.response_active = True
    await runner.handle_event(
        ProviderEvent(kind="tool_call", tool_call=ToolCall("call_2", "search_entities", {"query": "light"}))
    )
    await asyncio.wait_for(started.wait(), 1)
    await runner.handle_event(ProviderEvent(kind="speech_started"))
    assert sink.clears == 1
    assert provider.cancels == 1
    release.set()
    await _finish_tools(runner)


@pytest.mark.asyncio
async def test_transcript_and_tool_logging_is_opt_in(caplog):
    import logging

    provider = FakeProvider()
    sink = FakeSink()

    async def tools(_name, _arguments):
        return {"ok": True, "count": 1}

    quiet = SessionRunner(
        provider=provider,
        codec=SurfaceCodec("openai", "browser"),
        sink=sink,
        tools=tools,
        budget_seconds=30,
        goodbye_grace=0,
        detail_logging=False,
    )
    secret_args = {
        "entity_id": "light.kitchen",
        "service_data": {"brightness": 40, "code": "4321"},
        "api_key": "sk-live-secret-value",
        "token": "super-secret-token",
    }
    with caplog.at_level(logging.INFO, logger="voicebridge.session"):
        await quiet.handle_event(
            ProviderEvent(kind="transcript", role="user", text="turn off the living room light", final=True)
        )
        await quiet.handle_event(
            ProviderEvent(kind="transcript", role="assistant", text="partial", final=False)
        )
        await quiet.handle_event(
            ProviderEvent(kind="tool_call", tool_call=ToolCall("call_3", "call_service", secret_args))
        )
        await _finish_tools(quiet)
    assert "turn off the living room light" not in caplog.text
    assert "sk-live-secret-value" not in caplog.text
    assert "4321" not in caplog.text
    assert "super-secret-token" not in caplog.text

    caplog.clear()
    logged = SessionRunner(
        provider=FakeProvider(),
        codec=SurfaceCodec("openai", "browser"),
        sink=FakeSink(),
        tools=tools,
        budget_seconds=30,
        goodbye_grace=0,
        detail_logging=True,
    )
    with caplog.at_level(logging.INFO, logger="voicebridge.session"):
        await logged.handle_event(
            ProviderEvent(kind="transcript", role="user", text="turn off the living room light", final=True)
        )
        await logged.handle_event(
            ProviderEvent(
                kind="transcript",
                role="assistant",
                text="the key is sk-live-secret-value",
                final=True,
            )
        )
        await logged.handle_event(
            ProviderEvent(kind="transcript", role="assistant", text="still talking", final=False)
        )
        await logged.handle_event(
            ProviderEvent(kind="tool_call", tool_call=ToolCall("call_4", "call_service", secret_args))
        )
        await _finish_tools(logged)
    assert "transcript role=user text=turn off the living room light" in caplog.text
    assert "sk-live-secret-value" not in caplog.text
    assert "sk-[redacted]" in caplog.text
    assert "4321" not in caplog.text
    assert "super-secret-token" not in caplog.text
    assert "still talking" not in caplog.text
    assert "light.kitchen" in caplog.text
    assert "tool name=call_service" in caplog.text
    assert "outcome=ok=true count=1" in caplog.text
    assert '"brightness":40' in caplog.text


@pytest.mark.asyncio
async def test_inbound_session_greets_immediately_on_start():
    provider = FakeProvider()
    sink = FakeSink()
    async def sleeper(_seconds):
        runner.request_stop("completed")

    runner = SessionRunner(
        provider=provider,
        codec=SurfaceCodec("openai", "twilio"),
        sink=sink,
        tools=None,
        budget_seconds=30,
        greet_on_start=True,
        caller_name="Alex",
        sleeper=sleeper,
        goodbye_grace=0,
    )

    async def inbound():
        await runner._stop.wait()
        if False:
            yield b""

    await runner.run(inbound())
    assert provider.greeted == 1
    assert provider.greet_name == "Alex"
    assert provider.spoken == []


@pytest.mark.asyncio
async def test_outbound_alert_session_speaks_alert_instead_of_inbound_greeting():
    provider = FakeProvider()
    sink = FakeSink()
    async def sleeper(_seconds):
        runner.request_stop("completed")

    runner = SessionRunner(
        provider=provider,
        codec=SurfaceCodec("openai", "twilio"),
        sink=sink,
        tools=None,
        budget_seconds=30,
        alert_text="URGENT HOUSEHOLD ALERT. The kitchen sensor is wet.",
        greet_on_start=True,
        sleeper=sleeper,
        goodbye_grace=0,
    )

    async def inbound():
        await runner._stop.wait()
        if False:
            yield b""

    await runner.run(inbound())
    assert provider.greeted == 0
    assert provider.spoken == ["URGENT HOUSEHOLD ALERT. The kitchen sensor is wet."]


@pytest.mark.asyncio
async def test_outbound_alert_survives_early_hello_and_logs_lifecycle(caplog):
    import logging

    provider = FakeProvider()
    sink = FakeSink()
    alert = "URGENT HOUSEHOLD ALERT. The kitchen sensor is wet."

    async def sleeper(_seconds):
        await asyncio.sleep(0.4)
        runner.request_stop("completed")

    runner = SessionRunner(
        provider=provider,
        codec=SurfaceCodec("openai", "twilio"),
        sink=sink,
        tools=None,
        budget_seconds=30,
        alert_text=alert,
        greet_on_start=True,
        sleeper=sleeper,
        goodbye_grace=0,
        alert_audio_timeout=30,
    )

    async def inbound():
        yield b"\xff" * 160
        await runner._stop.wait()

    async def drive():
        await asyncio.sleep(0.02)
        await provider._events.put(ProviderEvent(kind="speech_started"))
        await provider._events.put(
            ProviderEvent(
                kind="tool_call",
                tool_call=ToolCall("call_alert", "get_entity_state", {"entity_id": "sensor.kitchen"}),
            )
        )
        await asyncio.sleep(0.02)
        await provider._events.put(ProviderEvent(kind="response_started"))
        await provider._events.put(ProviderEvent(kind="audio", audio=b"\x01\x02"))
        await provider._events.put(ProviderEvent(kind="response_done"))

    with caplog.at_level(logging.INFO, logger="voicebridge.session"):
        driver = asyncio.create_task(drive())
        await runner.run(inbound())
        await driver

    assert provider.greeted == 0
    assert provider.spoken == [alert]
    assert provider.cancels == 0
    assert sink.audio_out == [b"\x01\x02"]
    assert provider.audio == []
    assert provider.results
    assert provider.results[0][0] == "call_alert"
    assert provider.results[0][2]["ok"] is False
    assert "call lifecycle outbound alert injected" in caplog.text
    assert "call lifecycle first tts audio sent" in caplog.text
    assert "call lifecycle response done" in caplog.text
    assert "call lifecycle barge-in ignored until alert spoken" in caplog.text
    assert "call lifecycle ignored tool call until alert spoken" in caplog.text
    assert alert not in caplog.text
    assert "kitchen sensor is wet" not in caplog.text
    assert "+1555" not in caplog.text
    assert "sk-" not in caplog.text


@pytest.mark.asyncio
async def test_barge_in_works_after_outbound_alert_audio_finishes():
    provider = FakeProvider()
    sink = FakeSink()
    runner = SessionRunner(
        provider=provider,
        codec=SurfaceCodec("openai", "twilio"),
        sink=sink,
        tools=None,
        budget_seconds=30,
        alert_text="URGENT HOUSEHOLD ALERT. The kitchen sensor is wet.",
        goodbye_grace=0,
    )
    await runner.handle_event(ProviderEvent(kind="audio", audio=b"\x01\x02"))
    await runner.handle_event(ProviderEvent(kind="response_done"))
    runner.response_active = True
    await runner.handle_event(ProviderEvent(kind="speech_started"))
    assert sink.clears == 1
    assert provider.cancels == 1
