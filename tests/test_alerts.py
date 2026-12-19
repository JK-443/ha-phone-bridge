from __future__ import annotations

from urllib.parse import parse_qs

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from tests.conftest import sign_request
from voicebridge.main import create_app


def _twilio_app(settings, sink):
    def handler(request: httpx.Request) -> httpx.Response:
        sink["requests"].append(request)
        return httpx.Response(201, json={"sid": "CAOUT123"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return create_app(settings, twilio_http=client)


async def _post_alert(app, payload, *, host="172.30.32.2", headers=None):
    transport = ASGITransport(app=app, client=(host, 12345))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/api/alert", json=payload, headers=headers or {})


@pytest.mark.asyncio
async def test_alert_dials_only_allowlisted_internal_destinations(settings):
    sink = {"requests": []}
    app = _twilio_app(settings, sink)
    headers = {"X-Alert-Secret": "alert-secret"}
    ok = await _post_alert(
        app,
        {"to": "+1 (555) 123-0000", "title": "Water leak", "message": "The kitchen sensor is wet.", "context": {"sensor": "binary_sensor.kitchen_leak"}},
        headers=headers,
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["ok"] is True
    assert body["call_sid"] == "CAOUT123"
    assert "to" not in body or "+1555" not in str(body["to"])
    request = sink["requests"][0]
    form = parse_qs(request.content.decode())
    assert form["To"] == ["+15551230000"]
    assert form["From"] == ["+15550001111"]
    assert form["Url"][0].startswith("https://voice.example.com/twilio/voice?alert_id=")
    assert int(form["TimeLimit"][0]) <= 600
    assert request.headers["authorization"].startswith("Basic ")

    unknown = await _post_alert(
        app,
        {"to": "+15557654321", "message": "nope"},
        headers=headers,
    )
    assert unknown.status_code == 403
    assert len(sink["requests"]) == 1

    withheld = await _post_alert(app, {"to": "anonymous", "message": "nope"}, headers=headers)
    assert withheld.status_code == 403
    assert len(sink["requests"]) == 1


@pytest.mark.asyncio
async def test_alert_rejects_public_and_proxied_clients(settings):
    sink = {"requests": []}
    app = _twilio_app(settings, sink)
    headers = {"X-Alert-Secret": "alert-secret"}
    payload = {"to": "+15551230000", "message": "leak"}
    public = await _post_alert(app, payload, host="8.8.8.8", headers=headers)
    assert public.status_code == 403
    proxied = await _post_alert(
        app,
        payload,
        headers={**headers, "X-Forwarded-For": "203.0.113.8"},
    )
    assert proxied.status_code == 403
    missing_secret = await _post_alert(app, payload, headers={})
    assert missing_secret.status_code == 401
    wrong_secret = await _post_alert(app, payload, headers={"X-Alert-Secret": "nope"})
    assert wrong_secret.status_code == 401
    assert sink["requests"] == []


@pytest.mark.asyncio
async def test_alert_without_a_secret_still_requires_a_direct_internal_peer(settings):
    settings = settings.model_copy(update={"alert_shared_secret": ""})
    sink = {"requests": []}
    app = _twilio_app(settings, sink)
    payload = {"to": "+15551230000", "message": "leak"}
    internal = await _post_alert(app, payload)
    assert internal.status_code == 200
    external = await _post_alert(app, payload, host="8.8.8.8")
    assert external.status_code == 403
    assert len(sink["requests"]) == 1


@pytest.mark.asyncio
async def test_outbound_webhook_requires_a_matching_stored_alert(settings):
    sink = {"requests": []}
    app = _twilio_app(settings, sink)
    created = await _post_alert(
        app,
        {"to": "+15551230000", "title": "Alarm", "message": "The alarm is triggered."},
        headers={"X-Alert-Secret": "alert-secret"},
    )
    alert_id = created.json()["alert_id"]
    params = {
        "CallSid": "CAOUT123",
        "From": "+15550001111",
        "To": "+15551230000",
        "Direction": "outbound-api",
    }
    url = f"https://voice.example.com/twilio/voice?alert_id={alert_id}"
    signature = sign_request(settings.twilio_auth_token, url, params)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            f"/twilio/voice?alert_id={alert_id}",
            data=params,
            headers={"X-Twilio-Signature": signature},
        )
        assert response.status_code == 200
        assert "<Connect>" in response.text
        assert alert_id in response.text

        wrong_to = dict(params)
        wrong_to["To"] = "+15557654321"
        wrong_url = f"https://voice.example.com/twilio/voice?alert_id={alert_id}"
        wrong_sig = sign_request(settings.twilio_auth_token, wrong_url, wrong_to)
        rejected = await client.post(
            f"/twilio/voice?alert_id={alert_id}",
            data=wrong_to,
            headers={"X-Twilio-Signature": wrong_sig},
        )
        assert "<Reject" in rejected.text
        assert "<Connect>" not in rejected.text
