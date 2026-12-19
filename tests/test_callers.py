from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from starlette.testclient import TestClient

from tests.conftest import sign_request
from voicebridge.callers import (
    caller_name_index,
    greeting_name,
    name_from_ha_headers,
    parse_caller_entry,
    pickup_greeting_instruction,
    resolve_phone_caller_name,
    session_instructions,
)
from voicebridge.config import DEFAULT_SYSTEM_PROMPT
from voicebridge.config import Settings, load_settings
from voicebridge.main import create_app
from voicebridge.twilio_security import caller_allowed, issue_stream_token, verify_stream_token


def test_parse_caller_name_formats_and_normalize_numbers():
    assert parse_caller_entry("Alex: +15550001111") == ("+15550001111", "Alex")
    assert parse_caller_entry("+15550001111=Alex") == ("+15550001111", "Alex")
    assert parse_caller_entry("Alex <+1 (555) 000-1111>") == ("+15550001111", "Alex")
    assert parse_caller_entry("Alex Rivera: +1 555 000 1111") == ("+15550001111", "Alex")
    assert parse_caller_entry({"name": "Sam", "number": "+1-555-000-2222"}) == ("+15550002222", "Sam")
    assert parse_caller_entry("+15550001111") == ("+15550001111", None)
    assert parse_caller_entry("anonymous") == (None, None)
    assert greeting_name("Alex Rivera") == "Alex"
    assert greeting_name("+15550001111") is None


def test_allowed_callers_plain_numbers_stay_the_security_allowlist():
    allowed = ["+15551230000"]
    assert caller_allowed("+1 (555) 123-0000", allowed) is True
    assert caller_allowed("+15550001111", allowed) is False
    named = ["Alex: +15551230000"]
    assert caller_allowed("+15551230000", named) is True
    assert caller_allowed("+15550001111", named) is False


def test_caller_names_do_not_grant_inbound_access(settings):
    settings = settings.model_copy(
        update={
            "allowed_callers": ["+15551230000"],
            "caller_names": ["Alex: +15550001111"],
        }
    )
    assert caller_allowed("+15550001111", settings.allowed_callers) is False
    assert resolve_phone_caller_name("+15550001111", settings) == "Alex"
    assert resolve_phone_caller_name("+15551230000", settings) is None


def test_caller_name_index_prefers_caller_names_and_reads_allowed_callers():
    settings = Settings(
        allowed_callers=["Sam: +15551230000", "+15550002222"],
        caller_names=["Alex: +1 (555) 123-0000", {"name": "Riley", "number": "+15550002222"}],
    )
    index = caller_name_index(settings)
    assert index["+15551230000"] == "Alex"
    assert index["+15550002222"] == "Riley"
    assert resolve_phone_caller_name("+15551230000", settings) == "Alex"


def test_session_instructions_include_name_without_phone_numbers():
    named = session_instructions("Be brief.", "inbound", "Alex")
    assert "The caller is Alex." in named
    assert "Always greet them by name" not in named
    assert "greet them by that name" not in named
    assert "Hey Alex, what can I do for you?" not in named
    assert "no repeated greeting, no name prefix, and no conversational filler" in named
    assert "+1555" not in named
    unnamed = session_instructions("Be brief.", "inbound", None)
    assert "Never guess a name" in unnamed
    assert "Hey, what can I do for you?" not in unnamed
    outbound = session_instructions("Be brief.", "outbound", "Alex")
    assert "You placed this call to Alex" in outbound
    assert "Do not open with" in outbound
    assert "Do not call tools before speaking the alert" in outbound
    assert "Always greet them by name right away" not in outbound
    browser = session_instructions("Be brief.", "browser", "Alex")
    assert "The person is Alex" in browser
    assert "Always greet them by name" not in browser
    assert "Hey Alex, what can I do for you?" not in browser
    assert "no repeated greeting" in browser


def test_pickup_greeting_is_only_in_the_connect_trigger():
    named = pickup_greeting_instruction("Alex")
    assert "Hey Alex, what can I do for you?" in named
    assert "No filler words" in named
    unnamed = pickup_greeting_instruction(None)
    assert "Hey, what can I do for you?" in unnamed
    assert "Always greet them by name" not in DEFAULT_SYSTEM_PROMPT
    assert "greet them by that name" not in DEFAULT_SYSTEM_PROMPT
    assert "no repeated greeting, no name prefix, and no conversational filler" in DEFAULT_SYSTEM_PROMPT
    assert "speak the alert text out loud immediately" in DEFAULT_SYSTEM_PROMPT.lower()


def test_ha_headers_prefer_display_name_then_username():
    assert name_from_ha_headers({"x-remote-user-display-name": "Alex Rivera"}) == "Alex"
    assert name_from_ha_headers({"X-Remote-User-Name": "sam"}) == "sam"
    assert (
        name_from_ha_headers(
            {
                "x-remote-user-display-name": "Alex Rivera",
                "x-remote-user-name": "sam",
            }
        )
        == "Alex"
    )
    assert name_from_ha_headers({}) is None


def test_options_file_loads_caller_names(tmp_path, monkeypatch):
    options = tmp_path / "options.json"
    options.write_text(
        json.dumps(
            {
                "allowed_callers": ["+15551230000"],
                "caller_names": ["Alex: +15551230000", {"name": "Sam", "number": "+15550002222"}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("CALLER_NAMES", raising=False)
    loaded = load_settings(str(options))
    assert loaded.allowed_callers == ["+15551230000"]
    assert loaded.caller_names[0] == "Alex: +15551230000"
    assert resolve_phone_caller_name("+15551230000", loaded) == "Alex"
    assert resolve_phone_caller_name("+15550002222", loaded) == "Sam"


def test_named_inbound_call_greets_by_name(settings):
    settings = settings.model_copy(update={"caller_names": ["Alex: +1 (555) 123-0000"]})
    app = create_app(settings)
    captured = _install_idle_provider(app)
    client = TestClient(app)
    params = {
        "CallSid": "CANAME1",
        "From": "+15551230000",
        "To": "+15550001111",
        "Direction": "inbound",
    }
    signature = sign_request(settings.twilio_auth_token, "https://voice.example.com/twilio/voice", params)
    response = client.post("/twilio/voice", data=params, headers={"X-Twilio-Signature": signature})
    token = _xml_parameter(response.text, "token")
    code = _run_stream(client, token, "CANAME1")
    assert code == 1000
    assert captured["sessions"] == 1
    assert "The caller is Alex." in captured["instructions"]
    assert "Always greet them by name" not in captured["instructions"]
    assert "Hey Alex, what can I do for you?" not in captured["instructions"]
    assert "no repeated greeting" in captured["instructions"]
    assert "+15551230000" not in captured["instructions"]
    assert "+15550001111" not in captured["instructions"]
    assert captured["greeted"] == 1
    assert captured["greet_name"] == "Alex"
    assert captured["spoken"] == []


def test_unnamed_inbound_call_greets_without_a_guessed_name(application):
    captured = _install_idle_provider(application)
    client = TestClient(application)
    token = _remember_token(application, direction="inbound")
    code = _run_stream(client, token, "CAUNNAMED")
    assert code == 1000
    assert "Never guess a name" in captured["instructions"]
    assert "Hey, what can I do for you?" not in captured["instructions"]
    assert "The caller is Alex" not in captured["instructions"]
    assert captured["greeted"] == 1
    assert captured["spoken"] == []


def test_named_outbound_alert_knows_recipient_and_skips_inbound_greeting(settings):
    settings = settings.model_copy(update={"caller_names": ["Alex: +15551230000"]})
    app = create_app(settings)
    captured = _install_idle_provider(app)
    client = TestClient(app)
    alert = app.state.bridge.alerts.put(
        "+15551230000",
        "Water leak",
        "The kitchen sensor is wet.",
        {},
    )
    params = {
        "CallSid": "CAOUTNAME",
        "From": "+15550001111",
        "To": "+15551230000",
        "Direction": "outbound-api",
    }
    url = f"https://voice.example.com/twilio/voice?alert_id={alert.id}"
    signature = sign_request(settings.twilio_auth_token, url, params)
    response = client.post(
        f"/twilio/voice?alert_id={alert.id}",
        data=params,
        headers={"X-Twilio-Signature": signature},
    )
    token = _xml_parameter(response.text, "token")
    code = _socket_close_code(
        client,
        "/twilio/media",
        [
            {"event": "connected"},
            {
                "event": "start",
                "start": {
                    "callSid": "CAOUTNAME",
                    "streamSid": "MZ123",
                    "customParameters": {"token": token, "alert_id": alert.id},
                },
            },
            {"event": "stop"},
        ],
    )
    assert code == 1000
    assert "You placed this call to Alex" in captured["instructions"]
    assert "+15551230000" not in captured["instructions"]
    assert captured["greeted"] == 0
    assert captured["spoken"]
    assert "The kitchen sensor is wet." in captured["spoken"][0]


def test_browser_session_greets_the_signed_in_home_assistant_user(application):
    captured = _install_idle_provider(application)
    client = TestClient(application)
    with client.websocket_connect(
        "/voice/stream",
        headers={
            "X-Remote-User-Display-Name": "Alex Rivera",
            "X-Remote-User-Name": "alex.login",
        },
    ) as socket:
        ready = socket.receive_json()
        assert ready["type"] == "ready"
        socket.send_json({"type": "stop"})
        _drain(socket)
    assert captured["sessions"] == 1
    assert captured["surface"] == "browser"
    assert "The person is Alex" in captured["instructions"]
    assert "Always greet them by name" not in captured["instructions"]
    assert "Hey Alex, what can I do for you?" not in captured["instructions"]
    assert "alex.login" not in captured["instructions"]
    assert captured["greeted"] == 1
    assert captured["greet_name"] == "Alex"
    assert captured["spoken"] == []


def test_browser_session_without_ha_headers_does_not_guess_a_name(application):
    captured = _install_idle_provider(application)
    client = TestClient(application)
    with client.websocket_connect("/voice/stream") as socket:
        ready = socket.receive_json()
        assert ready["type"] == "ready"
        socket.send_json({"type": "stop"})
        _drain(socket)
    assert captured["sessions"] == 1
    assert "Never guess a name" in captured["instructions"]
    assert "no repeated greeting" in captured["instructions"]
    assert captured["greeted"] == 1


class _IdleProvider:
    def __init__(self, captured):
        self.captured = captured

    async def start(self):
        self.captured["started"] += 1

    async def send_audio(self, payload):
        self.captured["audio"].append(payload)

    async def speak(self, text):
        self.captured["spoken"].append(text)

    async def greet(self, caller_name=None):
        self.captured["greeted"] += 1
        self.captured["greet_name"] = caller_name

    async def announce_alert(self, text):
        self.captured["spoken"].append(text)

    async def cancel(self):
        return None

    async def commit_tool_result(self, *_args):
        return None

    async def close(self):
        return None

    async def events(self):
        await asyncio.Event().wait()
        yield None


def _install_idle_provider(application):
    captured = {
        "sessions": 0,
        "started": 0,
        "audio": [],
        "spoken": [],
        "greeted": 0,
        "greet_name": None,
        "surface": None,
        "instructions": "",
    }

    def factory(_settings, surface, instructions):
        captured["sessions"] += 1
        captured["surface"] = surface
        captured["instructions"] = instructions
        return _IdleProvider(captured)

    application.state.bridge.provider_factory = factory

    def _complete(_request):
        return httpx.Response(200, json={"status": "completed"})

    application.state.bridge.http = httpx.AsyncClient(transport=httpx.MockTransport(_complete))
    return captured


def _remember_token(application, *, direction, subject="+15551230000"):
    secret = application.state.bridge.settings.twilio_auth_token
    token = issue_stream_token(secret, subject=subject, direction=direction, now=time.time())
    claims = verify_stream_token(secret, token)
    application.state.bridge.tokens.remember(token, float(claims["exp"]))
    return token


def _run_stream(client, token, call_sid):
    return _socket_close_code(
        client,
        "/twilio/media",
        [
            {"event": "connected"},
            {
                "event": "start",
                "start": {
                    "callSid": call_sid,
                    "streamSid": "MZ123",
                    "customParameters": {"token": token},
                },
            },
            {"event": "stop"},
        ],
    )


def _xml_parameter(xml: str, name: str) -> str:
    import re

    match = re.search(rf'<Parameter name="{re.escape(name)}" value="([^"]*)"', xml)
    assert match is not None, xml
    return match.group(1)


def _socket_close_code(client: TestClient, path: str, messages: list) -> int:
    from starlette.websockets import WebSocketDisconnect

    with client.websocket_connect(path) as socket:
        try:
            for message in messages:
                socket.send_json(message)
            while True:
                socket.receive_text()
        except WebSocketDisconnect as exc:
            return exc.code
    raise AssertionError("media socket stayed open")


def _drain(socket) -> None:
    from starlette.websockets import WebSocketDisconnect

    try:
        while True:
            message = socket.receive()
            if message.get("type") == "websocket.close":
                return
    except WebSocketDisconnect:
        return
    except Exception:
        return
