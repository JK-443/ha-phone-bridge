from __future__ import annotations

import base64
import time

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient

from tests.conftest import sign_request
from voicebridge.main import safe_base
from voicebridge.twilio_security import (
    caller_allowed,
    compute_twilio_signature,
    issue_stream_token,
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
        assert "wss://voice.example.com/twilio/media?token=" in ok.text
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


def test_media_socket_rejects_unauthenticated_tokens(application):
    started = []

    def factory(*_args, **_kwargs):
        started.append(True)
        raise AssertionError("provider should not start")

    application.state.bridge.provider_factory = factory
    client = TestClient(application)
    for path in ("/twilio/media", "/twilio/media?token=bogus"):
        with pytest.raises(Exception):
            with client.websocket_connect(path) as socket:
                socket.receive_text()
    forged = issue_stream_token(
        application.state.bridge.settings.twilio_auth_token,
        subject="+15551230000",
        direction="inbound",
    )
    with pytest.raises(Exception):
        with client.websocket_connect(f"/twilio/media?token={forged}") as socket:
            socket.receive_text()
    assert started == []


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


def test_safe_ingress_base():
    class Request:
        def __init__(self, header):
            self.headers = {"x-ingress-path": header} if header is not None else {}

    assert safe_base(Request("/api/hassio_ingress/token")) == "/api/hassio_ingress/token/"
    assert safe_base(Request("/")) == "/"
    assert safe_base(Request("https://evil.example/")) == "/"
    assert safe_base(Request("/ok/../etc")) == "/"
    assert safe_base(Request(None)) == "/"
