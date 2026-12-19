from __future__ import annotations

import asyncio
import base64
import re
import time

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.conftest import sign_request
from voicebridge.main import safe_base
from voicebridge.twilio_security import (
    caller_allowed,
    compute_twilio_signature,
    issue_stream_token,
    media_ws_url,
    normalize_e164,
    validate_twilio_signature,
    verify_stream_token,
)


TWILIO_DOC_URL = "https://mycompany.com/myapp.php?foo=1&bar=2"
TWILIO_DOC_PARAMS = {
    "CallSid": "CA1234567890ABCDE",
    "Caller": "+14158675309",
    "Digits": "1234",
    "From": "+14158675309",
    "To": "+18005551212",
}
# Published Twilio validation example for auth token "12345".
TWILIO_DOC_SIGNATURE = "RSOYDt4T1cUTdK1PDd93/VVr8B8="


def test_signature_matches_twilio_documentation_vector():
    signature = compute_twilio_signature("12345", TWILIO_DOC_URL, TWILIO_DOC_PARAMS)
    assert signature == TWILIO_DOC_SIGNATURE
    assert validate_twilio_signature("12345", TWILIO_DOC_URL, TWILIO_DOC_PARAMS, signature)
    assert not validate_twilio_signature("12345", TWILIO_DOC_URL, TWILIO_DOC_PARAMS, signature + "x")
    assert not validate_twilio_signature("", TWILIO_DOC_URL, TWILIO_DOC_PARAMS, signature)
    assert not validate_twilio_signature("12345", TWILIO_DOC_URL, TWILIO_DOC_PARAMS, None)


def test_signature_sorts_parameters():
    forward = {"B": "2", "A": "1"}
    backward = {"A": "1", "B": "2"}
    assert compute_twilio_signature("token", "https://voice.example.com/twilio/voice", forward) == (
        compute_twilio_signature("token", "https://voice.example.com/twilio/voice", backward)
    )


@pytest.mark.parametrize(
    "value",
    ["", None, "anonymous", "Anonymous", "restricted", "withheld", "unknown", "unavailable", "private", "+266696687"],
)
def test_withheld_or_missing_callers_are_not_allowlisted(value):
    assert normalize_e164(value) is None
    assert caller_allowed(value, ["+15551230000"]) is False


def test_allowlist_normalizes_formatting_and_rejects_unknown_numbers():
    assert caller_allowed("+1 (555) 123-0000", ["+15551230000"]) is True
    assert caller_allowed("+15557654321", ["+15551230000"]) is False
    assert caller_allowed("+15551230000", []) is False


def test_stream_token_expiry_and_tamper():
    now = 1_700_000_000
    token = issue_stream_token("secret", subject="+15551230000", direction="inbound", now=now, ttl=30)
    assert verify_stream_token("secret", token, now=now + 10)["sub"] == "+15551230000"
    assert verify_stream_token("secret", token, now=now + 31) is None
    assert verify_stream_token("other", token, now=now + 10) is None
    body, signature = token.rsplit(".", 1)
    assert verify_stream_token("secret", body + "." + ("0" * len(signature)), now=now + 10) is None


@pytest.mark.asyncio
async def test_inbound_webhook_rejects_bad_signatures_and_unknown_callers(application, settings):
    allowed = {
        "CallSid": "CA123",
        "From": "+15551230000",
        "To": "+15550001111",
        "Direction": "inbound",
    }
    url = "https://voice.example.com/twilio/voice"
    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        missing = await client.post("/twilio/voice", data=allowed)
        assert missing.status_code == 403
        assert "Connect" not in missing.text

        bad = await client.post(
            "/twilio/voice",
            data=allowed,
            headers={"X-Twilio-Signature": "not-a-signature"},
        )
        assert bad.status_code == 403

        good_sig = sign_request(settings.twilio_auth_token, url, allowed)
        ok = await client.post(
            "/twilio/voice",
            data=allowed,
            headers={"X-Twilio-Signature": good_sig},
        )
        assert ok.status_code == 200
        assert "<Connect>" in ok.text
        assert "<Stream" in ok.text
        assert 'url="wss://voice.example.com/twilio/media"' in ok.text
        assert "?token=" not in ok.text
        assert '<Parameter name="token" value="' in ok.text
        assert "rate" not in ok.text

        for caller in ("", "anonymous", "withheld", "+266696687", "+15557654321"):
            params = dict(allowed)
            if caller == "":
                params.pop("From")
            else:
                params["From"] = caller
            signed = sign_request(settings.twilio_auth_token, url, params)
            rejected = await client.post(
                "/twilio/voice",
                data=params,
                headers={"X-Twilio-Signature": signed},
            )
            assert rejected.status_code == 200, caller
            assert "<Reject" in rejected.text
            assert "<Connect>" not in rejected.text
            assert "wss://" not in rejected.text


def test_media_ws_url_has_no_query_string():
    assert media_ws_url("https://voice.example.com") == "wss://voice.example.com/twilio/media"
    assert media_ws_url("https://voice.example.com/") == "wss://voice.example.com/twilio/media"
    assert media_ws_url("http://127.0.0.1:8099") == "ws://127.0.0.1:8099/twilio/media"


def test_media_socket_rejects_unauthenticated_tokens(application):
    captured = _install_idle_provider(application)
    client = TestClient(application)
    missing = {
        "event": "start",
        "start": {"callSid": "CA123", "streamSid": "MZ123", "customParameters": {}},
    }
    # Handshake must succeed. Closing before accept is HTTP 403 (Twilio 31920).
    assert _socket_close_code(client, "/twilio/media", [{"event": "connected"}, missing]) == 1008
    assert _socket_close_code(client, "/twilio/media?token=bogus", []) == 1008
    forged = issue_stream_token(
        application.state.bridge.settings.twilio_auth_token,
        subject="+15551230000",
        direction="inbound",
    )
    assert _socket_close_code(client, f"/twilio/media?token={forged}", []) == 1008
    assert captured["sessions"] == 0


def test_media_socket_closes_when_start_never_arrives(application, monkeypatch):
    monkeypatch.setattr("voicebridge.main.TWILIO_MEDIA_START_TIMEOUT", 0.25)
    captured = _install_idle_provider(application)
    client = TestClient(application)
    started = time.monotonic()
    code = _socket_close_code(client, "/twilio/media", [])
    elapsed = time.monotonic() - started
    assert code == 1008
    assert elapsed < 2
    assert captured["sessions"] == 0


def test_issued_media_token_can_open_a_stream_without_a_real_provider(application):
    captured = {}

    class IdleProvider:
        def __init__(self):
            self.audio = []

        async def start(self):
            return None

        async def send_audio(self, payload):
            self.audio.append(payload)

        async def speak(self, _text):
            return None

        async def greet(self, caller_name=None):
            return None

        async def cancel(self):
            return None

        async def commit_tool_result(self, *_args):
            return None

        async def close(self):
            return None

        async def events(self):
            import asyncio

            await asyncio.Event().wait()
            yield None

    def factory(_settings, surface, _instructions):
        provider = IdleProvider()
        captured["provider"] = provider
        captured["surface"] = surface
        return provider

    application.state.bridge.provider_factory = factory

    def _complete(_request):
        return httpx.Response(200, json={"status": "completed"})

    application.state.bridge.http = httpx.AsyncClient(transport=httpx.MockTransport(_complete))
    token = issue_stream_token(
        application.state.bridge.settings.twilio_auth_token,
        subject="+15551230000",
        direction="inbound",
        now=time.time(),
    )
    claims = verify_stream_token(application.state.bridge.settings.twilio_auth_token, token)
    application.state.bridge.tokens.remember(token, float(claims["exp"]))
    client = TestClient(application)
    with client.websocket_connect(f"/twilio/media?token={token}") as socket:
        socket.send_json({"event": "connected"})
        socket.send_json(
            {
                "event": "start",
                "start": {
                    "callSid": "CA123",
                    "streamSid": "MZ123",
                    "customParameters": {"token": token},
                },
            }
        )
        socket.send_json({"event": "media", "media": {"payload": base64.b64encode(b"\xff" * 160).decode()}})
        socket.send_json({"event": "stop"})
        with pytest.raises(Exception):
            while True:
                socket.receive_text()
    assert captured["surface"] == "twilio"
    assert captured["provider"].audio


def test_query_token_still_opens_and_must_match_the_start_parameter(application):
    captured = _install_idle_provider(application)
    client = TestClient(application)
    token = _remember_token(application, direction="inbound")
    other = _remember_token(application, direction="inbound")

    mismatch = _socket_close_code(
        client,
        f"/twilio/media?token={token}",
        [_connected(), _start("CA-mismatch", custom={"token": other})],
    )
    assert mismatch == 1008
    assert captured["sessions"] == 0
    assert application.state.bridge.tokens.contains(token)
    assert application.state.bridge.tokens.contains(other)

    solo = _remember_token(application, direction="inbound")
    code = _socket_close_code(
        client,
        f"/twilio/media?token={solo}",
        [_connected(), _start("CA-query", custom={}), _mulaw_frame(), {"event": "stop"}],
    )
    assert code == 1000
    assert captured["sessions"] == 1
    assert captured["audio"]

    saved = _remember_token(application, direction="inbound")
    rejected = _socket_close_code(
        client,
        "/twilio/media?token=bogus",
        [_connected(), _start("CA-bad-query", custom={"token": saved})],
    )
    assert rejected == 1008
    assert captured["sessions"] == 1
    assert application.state.bridge.tokens.contains(saved)


def test_inbound_stream_uses_start_parameter_and_rejects_replay(application, settings):
    captured = _install_idle_provider(application)
    client = TestClient(application)
    params = {
        "CallSid": "CAIN123",
        "From": "+15551230000",
        "To": "+15550001111",
        "Direction": "inbound",
    }
    signature = sign_request(settings.twilio_auth_token, "https://voice.example.com/twilio/voice", params)
    response = client.post(
        "/twilio/voice",
        data=params,
        headers={"X-Twilio-Signature": signature},
    )
    assert response.status_code == 200
    assert 'url="wss://voice.example.com/twilio/media"' in response.text
    assert "?token=" not in response.text
    token = _xml_parameter(response.text, "token")
    assert '<Parameter name="alert_id"' not in response.text

    code = _socket_close_code(
        client,
        "/twilio/media",
        [_connected(), _start("CAIN123", custom={"token": token}), _mulaw_frame(), {"event": "stop"}],
    )
    assert code == 1000
    assert captured["sessions"] == 1
    assert captured["surface"] == "twilio"
    assert "The caller is an allowlisted household phone." in captured["instructions"]
    assert "Always greet them by name" not in captured["instructions"]
    assert "no repeated greeting" in captured["instructions"]
    assert "+15551230000" not in captured["instructions"]
    assert captured["greeted"] == 1
    assert captured["spoken"] == []
    assert captured["audio"]
    assert _settled(lambda: application.state.bridge.tokens.contains(token) is False)

    replay = _socket_close_code(
        client,
        "/twilio/media",
        [_connected(), _start("CAIN123", custom={"token": token})],
    )
    assert replay == 1008
    assert captured["sessions"] == 1


def test_outbound_alert_stream_uses_start_parameter(application, settings):
    captured = _install_idle_provider(application)
    client = TestClient(application)
    alert = application.state.bridge.alerts.put(
        "+15551230000",
        "Water leak",
        "The kitchen sensor is wet.",
        {"sensor": "binary_sensor.kitchen_leak"},
    )
    alert_id = alert.id
    params = {
        "CallSid": "CAOUT123",
        "From": "+15550001111",
        "To": "+15551230000",
        "Direction": "outbound-api",
    }
    url = f"https://voice.example.com/twilio/voice?alert_id={alert_id}"
    signature = sign_request(settings.twilio_auth_token, url, params)
    response = client.post(
        f"/twilio/voice?alert_id={alert_id}",
        data=params,
        headers={"X-Twilio-Signature": signature},
    )
    assert response.status_code == 200
    assert "?token=" not in response.text
    token = _xml_parameter(response.text, "token")
    assert _xml_parameter(response.text, "alert_id") == alert_id

    code = _socket_close_code(
        client,
        "/twilio/media",
        [
            _connected(),
            _start("CAOUT123", custom={"token": token, "alert_id": alert_id}),
            _mulaw_frame(),
            {"event": "stop"},
        ],
    )
    assert code == 1000
    assert captured["sessions"] == 1
    assert "urgent alert" in captured["instructions"]
    assert "Always greet them" not in captured["instructions"]
    assert "Speak the alert text out loud immediately" in captured["instructions"]
    assert captured["greeted"] == 0
    assert captured["spoken"]
    assert "The kitchen sensor is wet." in captured["spoken"][0]
    assert _settled(lambda: application.state.bridge.alerts.peek(alert_id) is None)
    assert _settled(lambda: application.state.bridge.tokens.contains(token) is False)


def test_outbound_stream_rejects_alert_mismatch(application):
    captured = _install_idle_provider(application)
    client = TestClient(application)
    alert = application.state.bridge.alerts.put("+15551230000", "Alarm", "The alarm is triggered.", {})
    wrong_subject = _remember_token(
        application,
        direction="outbound",
        subject="+15557654321",
        alert_id=alert.id,
    )
    code = _socket_close_code(
        client,
        "/twilio/media",
        [_connected(), _start("CAOUT9", custom={"token": wrong_subject})],
    )
    assert code == 1008
    missing = _remember_token(application, direction="outbound", alert_id="missing-alert")
    code = _socket_close_code(
        client,
        "/twilio/media",
        [_connected(), _start("CAOUT8", custom={"token": missing})],
    )
    assert code == 1008
    assert captured["sessions"] == 0
    assert application.state.bridge.alerts.peek(alert.id) is not None


@pytest.mark.parametrize("kind", ["missing", "invalid", "expired", "forged"])
def test_start_parameter_token_is_rejected(application, kind):
    captured = _install_idle_provider(application)
    client = TestClient(application)
    if kind == "missing":
        custom = {}
    elif kind == "invalid":
        custom = {"token": "not-a-token"}
    elif kind == "expired":
        past = time.time() - 100
        token = issue_stream_token(
            application.state.bridge.settings.twilio_auth_token,
            subject="+15551230000",
            direction="inbound",
            now=past,
            ttl=30,
        )
        application.state.bridge.tokens.remember(token, time.time() + 60)
        custom = {"token": token}
    else:
        custom = {
            "token": issue_stream_token(
                application.state.bridge.settings.twilio_auth_token,
                subject="+15551230000",
                direction="inbound",
            )
        }
    code = _socket_close_code(client, "/twilio/media", [_connected(), _start("CA123", custom=custom)])
    assert code == 1008
    assert captured["sessions"] == 0


def test_start_parameter_stream_still_enforces_the_daily_budget(application):
    captured = _install_idle_provider(application)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"status": "completed"})

    application.state.bridge.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    application.state.bridge.ledger.commit(None, 30 * 60, None)
    token = _remember_token(application, direction="inbound")
    client = TestClient(application)
    code = _socket_close_code(
        client,
        "/twilio/media",
        [_connected(), _start("CA-capped", custom={"token": token})],
    )
    assert code == 1008
    assert captured["sessions"] == 0
    assert calls
    assert b"completed" in calls[0].content


def test_safe_ingress_base():
    class Request:
        def __init__(self, header):
            self.headers = {"x-ingress-path": header} if header is not None else {}

    assert safe_base(Request("/api/hassio_ingress/token")) == "/api/hassio_ingress/token/"
    assert safe_base(Request("/")) == "/"
    assert safe_base(Request("https://evil.example/")) == "/"
    assert safe_base(Request("/ok/../etc")) == "/"
    assert safe_base(Request(None)) == "/"


class _IdleProvider:
    def __init__(self, captured):
        self.captured = captured
        self.audio = []

    async def start(self):
        self.captured["started"] += 1

    async def send_audio(self, payload):
        self.audio.append(payload)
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


def _remember_token(application, *, direction, subject="+15551230000", alert_id=None, now=None, ttl=120):
    secret = application.state.bridge.settings.twilio_auth_token
    token = issue_stream_token(
        secret,
        subject=subject,
        direction=direction,
        alert_id=alert_id,
        now=now,
        ttl=ttl,
    )
    claims = verify_stream_token(secret, token, now=now if now is not None else time.time())
    assert claims is not None
    application.state.bridge.tokens.remember(token, float(claims["exp"]))
    return token


def _connected():
    return {"event": "connected"}


def _start(call_sid, *, custom, stream_sid="MZ123"):
    return {
        "event": "start",
        "start": {
            "callSid": call_sid,
            "streamSid": stream_sid,
            "customParameters": custom,
        },
    }


def _mulaw_frame():
    return {"event": "media", "media": {"payload": base64.b64encode(b"\xff" * 160).decode()}}


def _xml_parameter(xml: str, name: str) -> str:
    match = re.search(rf'<Parameter name="{re.escape(name)}" value="([^"]*)"', xml)
    assert match is not None, xml
    return match.group(1)


def _socket_close_code(client: TestClient, path: str, messages: list) -> int:
    with client.websocket_connect(path) as socket:
        try:
            for message in messages:
                socket.send_json(message)
            while True:
                socket.receive_text()
        except WebSocketDisconnect as exc:
            return exc.code
    raise AssertionError("media socket stayed open")


def _settled(predicate, timeout=2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())
