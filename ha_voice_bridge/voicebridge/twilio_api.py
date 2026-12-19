"""Twilio REST helpers for outbound alerts and cap hangups."""

from __future__ import annotations

import httpx


def _account_url(account_sid: str, call_sid: str | None = None) -> str:
    base = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Calls"
    if call_sid:
        return f"{base}/{call_sid}.json"
    return f"{base}.json"


async def place_outbound_call(
    settings,
    http: httpx.AsyncClient,
    *,
    to: str,
    voice_url: str,
    time_limit: int,
) -> dict:
    response = await http.post(
        _account_url(settings.twilio_account_sid),
        data={
            "To": to,
            "From": settings.twilio_from_number,
            "Url": voice_url,
            "Method": "POST",
            "TimeLimit": str(max(1, int(time_limit))),
        },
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
