from __future__ import annotations

import asyncio
import time
from urllib.parse import parse_qs, quote

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient

from tests.conftest import sign_request
from voicebridge.config import Settings, load_settings
from voicebridge.main import create_app
from voicebridge.twilio_security import xml_escape


ALERT_HEADERS = {"X-Alert-Secret": "alert-secret"}
CALL_SID = "CAOUT123"


def _twilio_app(settings, sink):
    def handler(request: httpx.Request) -> httpx.Response:
        sink["requests"].append(request)
        if request.url.path.endswith("/Calls.json"):
            return httpx.Response(201, json={"sid": CALL_SID})
        return httpx.Response(200, json={"sid": CALL_SID, "status": "in-progress"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return create_app(settings, twilio_http=client)


async def _post_alert(app, payload, *, host="172.30.32.2"):
    transport = ASGITransport(app=app, client=(host, 12345))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/api/alert", json=payload, headers=ALERT_HEADERS)


def _form(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.content.decode())


def _twiml_updates(sink) -> list[str]:
    found = []
    for request in sink["requests"]:
        form = _form(request)
        if "Twiml" in form:
            found.append(form["Twiml"][0])
    return found


def _status_updates(sink) -> list[str]:
    found = []
    for request in sink["requests"]:
        form = _form(request)
        if form.get("Status") == ["completed"]:
            found.append(request.url.path)
    return found


async def _signed_post(app, settings, path: str, params: dict[str, str], *, signature: str | None = "auto"):
    url = f"https://voice.example.com{path}"
    headers = {}
    if signature == "auto":
        headers["X-Twilio-Signature"] = sign_request(settings.twilio_auth_token, url, params)
    elif signature:
        headers["X-Twilio-Signature"] = signature
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(path, data=params, headers=headers)


async def _place_alert(app, message="The kitchen sensor is wet.", title="Water leak"):
    created = await _post_alert(
        app,
        {"to": "+15551230000", "title": title, "message": message},
    )
    assert created.status_code == 200
    return created.json()["alert_id"]


def _amd_params(answered_by: str, call_sid: str = CALL_SID) -> dict[str, str]:
    return {
        "CallSid": call_sid,
        "AccountSid": "AC0123456789abcdef",
        "AnsweredBy": answered_by,
        "MachineDetectionDuration": "1200",
    }


@pytest.mark.asyncio
async def test_alert_sends_async_amd_params_when_enabled(settings):
    sink = {"requests": []}
    app = _twilio_app(settings, sink)
    alert_id = await _place_alert(app)
    form = _form(sink["requests"][0])
    assert form["MachineDetection"] == ["DetectMessageEnd"]
    assert form["AsyncAmd"] == ["true"]
    assert form["AsyncAmdStatusCallbackMethod"] == ["POST"]
    assert form["MachineDetectionTimeout"] == ["30"]
    callback = form["AsyncAmdStatusCallback"][0]
    assert callback == f"https://voice.example.com/twilio/amd?alert_id={quote(alert_id, safe='')}"


@pytest.mark.asyncio
async def test_alert_omits_amd_params_when_detection_disabled(settings):
    settings = settings.model_copy(update={"outbound_voicemail_detection": False})
    sink = {"requests": []}
    app = _twilio_app(settings, sink)
    await _place_alert(app)
    form = _form(sink["requests"][0])
    assert "MachineDetection" not in form
    assert "AsyncAmd" not in form
    assert "AsyncAmdStatusCallback" not in form
    assert "AsyncAmdStatusCallbackMethod" not in form
    assert "MachineDetectionTimeout" not in form


@pytest.mark.asyncio
async def test_amd_callback_rejects_invalid_signature(settings):
    sink = {"requests": []}
    app = _twilio_app(settings, sink)
    alert_id = await _place_alert(app)
    params = _amd_params("machine_end_beep")
    missing = await _signed_post(app, settings, f"/twilio/amd?alert_id={alert_id}", params, signature=None)
    assert missing.status_code == 403
    bad = await _signed_post(
        app,
        settings,
        f"/twilio/amd?alert_id={alert_id}",
        params,
        signature="not-a-signature",
    )
    assert bad.status_code == 403
    assert _twiml_updates(sink) == []
    assert _status_updates(sink) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("answered_by", ["human", "unknown"])
async def test_human_or_unknown_amd_leaves_live_call_untouched(settings, answered_by):
    sink = {"requests": []}
    app = _twilio_app(settings, sink)
    alert_id = await _place_alert(app)
    before = len(sink["requests"])
    response = await _signed_post(
        app,
        settings,
        f"/twilio/amd?alert_id={alert_id}",
        _amd_params(answered_by),
    )
    assert response.status_code == 200
    assert len(sink["requests"]) == before
    assert app.state.bridge.amd.phase(CALL_SID) == "human"


@pytest.mark.asyncio
@pytest.mark.parametrize("answered_by", ["machine_end_beep", "machine_end_silence", "machine_end_other"])
async def test_machine_end_leaves_one_escaped_voicemail(settings, answered_by):
    sink = {"requests": []}
    app = _twilio_app(settings, sink)
    message = 'Leak in <kitchen> & "pantry" > closet'
    alert_id = await _place_alert(app, message=message, title="Water leak")
    response = await _signed_post(
        app,
        settings,
        f"/twilio/amd?alert_id={alert_id}",
        _amd_params(answered_by),
    )
    assert response.status_code == 200
    updates = _twiml_updates(sink)
    assert len(updates) == 1
    spoken = f"Water leak. {message}"
    assert updates[0] == (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Say>{xml_escape(spoken)}</Say><Hangup/></Response>"
    )
    assert "<kitchen>" not in updates[0]
    assert "&amp;" in updates[0]
    duplicate = await _signed_post(
        app,
        settings,
        f"/twilio/amd?alert_id={alert_id}",
        _amd_params(answered_by),
    )
    assert duplicate.status_code == 200
    assert len(_twiml_updates(sink)) == 1


@pytest.mark.asyncio
async def test_machine_end_hangs_up_when_action_is_hangup(settings):
    settings = settings.model_copy(update={"outbound_voicemail_action": "hangup"})
    sink = {"requests": []}
    app = _twilio_app(settings, sink)
    alert_id = await _place_alert(app)
    response = await _signed_post(
        app,
        settings,
        f"/twilio/amd?alert_id={alert_id}",
        _amd_params("machine_end_beep"),
    )
    assert response.status_code == 200
    assert _twiml_updates(sink) == []
    assert _status_updates(sink)
    again = await _signed_post(
        app,
        settings,
        f"/twilio/amd?alert_id={alert_id}",
        _amd_params("machine_end_silence"),
    )
    assert again.status_code == 200
    assert len(_status_updates(sink)) == 1


@pytest.mark.asyncio
async def test_fax_hangs_up_cleanly(settings):
    sink = {"requests": []}
    app = _twilio_app(settings, sink)
    alert_id = await _place_alert(app)
    response = await _signed_post(
        app,
        settings,
        f"/twilio/amd?alert_id={alert_id}",
        _amd_params("fax"),
    )
    assert response.status_code == 200
    assert _twiml_updates(sink) == []
    assert _status_updates(sink)
    duplicate = await _signed_post(
        app,
        settings,
        f"/twilio/amd?alert_id={alert_id}",
        _amd_params("fax"),
    )
    assert duplicate.status_code == 200
    assert len(_status_updates(sink)) == 1


@pytest.mark.asyncio
async def test_voice_webhook_honors_synchronous_answered_by(settings):
    sink = {"requests": []}
    app = _twilio_app(settings, sink)
    alert_id = await _place_alert(app, message="The alarm is triggered.", title="Alarm")
    params = {
        "CallSid": CALL_SID,
        "From": "+15550001111",
        "To": "+15551230000",
        "Direction": "outbound-api",
        "AnsweredBy": "machine_end_beep",
    }
    response = await _signed_post(
        app,
        settings,
        f"/twilio/voice?alert_id={alert_id}",
        params,
    )
    assert response.status_code == 200
    assert "<Connect>" not in response.text
    assert "<Say>" in response.text
    assert "The alarm is triggered." in response.text
    assert "<Hangup/>" in response.text


@pytest.mark.asyncio
async def test_voice_webhook_human_answered_by_still_connects(settings):
    sink = {"requests": []}
    app = _twilio_app(settings, sink)
    alert_id = await _place_alert(app)
    params = {
        "CallSid": CALL_SID,
        "From": "+15550001111",
        "To": "+15551230000",
        "Direction": "outbound-api",
        "AnsweredBy": "human",
    }
    response = await _signed_post(
        app,
        settings,
        f"/twilio/voice?alert_id={alert_id}",
        params,
    )
    assert response.status_code == 200
    assert "<Connect>" in response.text


def test_machine_start_suppresses_live_session_and_stops_greeting_speech(settings):
    sink = {"requests": []}

    def handler(request: httpx.Request) -> httpx.Response:
        sink["requests"].append(request)
        return httpx.Response(200, json={"status": "in-progress"})

    app = create_app(settings, twilio_http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    captured = _install_idle_provider(app)
    alert = app.state.bridge.alerts.put(
        "+15551230000",
        "Water leak",
        "The kitchen sensor is wet.",
        {},
    )
    app.state.bridge.amd.remember_outbound(CALL_SID, alert.id)
    client = TestClient(app)
    params = {
        "CallSid": CALL_SID,
        "From": "+15550001111",
        "To": "+15551230000",
        "Direction": "outbound-api",
    }
    url = f"https://voice.example.com/twilio/voice?alert_id={alert.id}"
    signature = sign_request(settings.twilio_auth_token, url, params)
    voice = client.post(
        f"/twilio/voice?alert_id={alert.id}",
        data=params,
        headers={"X-Twilio-Signature": signature},
    )
    assert voice.status_code == 200
    token = _xml_parameter(voice.text, "token")

    with client.websocket_connect("/twilio/media") as socket:
        socket.send_json({"event": "connected"})
        socket.send_json(
            {
                "event": "start",
                "start": {
                    "callSid": CALL_SID,
                    "streamSid": "MZ123",
                    "customParameters": {"token": token, "alert_id": alert.id},
                },
            }
        )
        assert _wait(lambda: app.state.bridge.twilio_session(CALL_SID) is not None)
        amd_params = _amd_params("machine_start")
        amd_url = f"https://voice.example.com/twilio/amd?alert_id={alert.id}"
        amd_sig = sign_request(settings.twilio_auth_token, amd_url, amd_params)
        amd = client.post(
            f"/twilio/amd?alert_id={alert.id}",
            data=amd_params,
            headers={"X-Twilio-Signature": amd_sig},
        )
        assert amd.status_code == 200
        live = app.state.bridge.twilio_session(CALL_SID)
        assert live is not None
        assert live["runner"].suppressed is True
        assert live["runner"].muted is True
        assert captured["cancels"] >= 1
        end_params = _amd_params("machine_end_beep")
        end_sig = sign_request(settings.twilio_auth_token, amd_url, end_params)
        ended = client.post(
            f"/twilio/amd?alert_id={alert.id}",
            data=end_params,
            headers={"X-Twilio-Signature": end_sig},
        )
        assert ended.status_code == 200
        socket.send_json({"event": "stop"})

    updates = _twiml_updates(sink)
    assert updates
    assert "<Say>" in updates[-1]
    assert "The kitchen sensor is wet." in updates[-1]
    assert "<Hangup/>" in updates[-1]
    assert _wait(lambda: captured["closed"] >= 1)
    assert len(updates) == 1


def test_voicemail_options_default_and_load_from_options(tmp_path, monkeypatch):
    assert Settings().outbound_voicemail_detection is True
    assert Settings().outbound_voicemail_action == "leave_message"
    options = tmp_path / "options.json"
    options.write_text(
        '{"outbound_voicemail_detection": false, "outbound_voicemail_action": "hangup"}',
        encoding="utf-8",
    )
    monkeypatch.delenv("OUTBOUND_VOICEMAIL_DETECTION", raising=False)
    monkeypatch.delenv("OUTBOUND_VOICEMAIL_ACTION", raising=False)
    loaded = load_settings(str(options))
    assert loaded.outbound_voicemail_detection is False
    assert loaded.outbound_voicemail_action == "hangup"


class _IdleProvider:
    def __init__(self, captured):
        self.captured = captured

    async def start(self):
        self.captured["started"] += 1

    async def send_audio(self, payload):
        self.captured["audio"].append(payload)

    async def speak(self, text):
        self.captured["spoken"].append(text)

    async def greet(self):
        self.captured["greeted"] += 1

    async def announce_alert(self, text):
        self.captured["spoken"].append(text)

    async def cancel(self):
        self.captured["cancels"] += 1

    async def commit_tool_result(self, *_args):
        return None

    async def close(self):
        self.captured["closed"] += 1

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
        "cancels": 0,
        "closed": 0,
    }

    def factory(_settings, _surface, _instructions):
        captured["sessions"] += 1
        return _IdleProvider(captured)

    application.state.bridge.provider_factory = factory
    return captured


def _xml_parameter(xml: str, name: str) -> str:
    import re

    match = re.search(rf'<Parameter name="{re.escape(name)}" value="([^"]*)"', xml)
    assert match is not None, xml
    return match.group(1)


def _wait(predicate, timeout=2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())
