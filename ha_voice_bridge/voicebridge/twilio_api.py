"""Twilio REST helpers for outbound alerts and cap hangups."""

from __future__ import annotations

from urllib.parse import quote

import httpx

# DetectMessageEnd waits for the greeting to finish. 30s is Twilio's default
# and is long enough for typical voicemail greetings without hanging forever.
AMD_MACHINE_DETECTION_TIMEOUT = 30


def _account_url(account_sid: str, call_sid: str | None = None) -> str:
    base = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Calls"
    if call_sid:
        return f"{base}/{call_sid}.json"
    return f"{base}.json"


def amd_status_callback_url(public_base_url: str, alert_id: str) -> str:
    base = public_base_url.rstrip("/")
    return f"{base}/twilio/amd?alert_id={quote(alert_id, safe='')}"


async def place_outbound_call(
    settings,
    http: httpx.AsyncClient,
    *,
    to: str,
    voice_url: str,
    time_limit: int,
    alert_id: str | None = None,
) -> dict:
    data = {
        "To": to,
        "From": settings.twilio_from_number,
        "Url": voice_url,
        "Method": "POST",
        "TimeLimit": str(max(1, int(time_limit))),
    }
    if getattr(settings, "outbound_voicemail_detection", False) and alert_id:
        data.update(
            {
                "MachineDetection": "DetectMessageEnd",
                "AsyncAmd": "true",
                "AsyncAmdStatusCallback": amd_status_callback_url(
                    settings.public_base_url, alert_id
                ),
                "AsyncAmdStatusCallbackMethod": "POST",
                "MachineDetectionTimeout": str(AMD_MACHINE_DETECTION_TIMEOUT),
            }
        )
    response = await http.post(
        _account_url(settings.twilio_account_sid),
        data=data,
        auth=(settings.twilio_account_sid, settings.twilio_auth_token),
    )
    if response.status_code >= 300:
        raise RuntimeError(f"twilio status {response.status_code}")
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("twilio payload")
    return payload


async def complete_call(settings, http: httpx.AsyncClient, call_sid: str) -> None:
    if not call_sid or not settings.twilio_account_sid or not settings.twilio_auth_token:
        return
    response = await http.post(
        _account_url(settings.twilio_account_sid, call_sid),
        data={"Status": "completed"},
        auth=(settings.twilio_account_sid, settings.twilio_auth_token),
    )
    if response.status_code >= 300:
        raise RuntimeError(f"twilio status {response.status_code}")


async def update_call_twiml(settings, http: httpx.AsyncClient, call_sid: str, twiml: str) -> None:
    if not call_sid or not twiml or not settings.twilio_account_sid or not settings.twilio_auth_token:
        return
    response = await http.post(
        _account_url(settings.twilio_account_sid, call_sid),
        data={"Twiml": twiml},
        auth=(settings.twilio_account_sid, settings.twilio_auth_token),
    )
    if response.status_code >= 300:
        raise RuntimeError(f"twilio status {response.status_code}")
