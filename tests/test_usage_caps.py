from __future__ import annotations

from datetime import datetime, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from voicebridge.main import create_app
from voicebridge.usage import UsageLedger, day_key


class Clock:
    def __init__(self, moment: datetime):
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment


def _ledger(tmp_path, clock=None, daily=1800, per_call=600):
    return UsageLedger(
        tmp_path / "usage.json",
        per_call_seconds=per_call,
        daily_seconds=daily,
        timezone_name="UTC",
        now=clock,
        audit_path=tmp_path / "audit.jsonl",
    )


def test_three_calls_consume_a_thirty_minute_day(tmp_path):
    ledger = _ledger(tmp_path)
    first = ledger.reserve_call()
    second = ledger.reserve_call()
    third = ledger.reserve_call()
    fourth = ledger.reserve_call()
    assert first is not None and first.seconds == 600
    assert second is not None and second.seconds == 600
    assert third is not None and third.seconds == 600
    assert fourth is None


def test_commit_releases_unused_reservation(tmp_path):
    ledger = _ledger(tmp_path)
    reservation = ledger.reserve_call()
    assert ledger.snapshot()["reserved_seconds"] == 600
    ledger.commit(reservation, 60, None)
    assert ledger.snapshot()["reserved_seconds"] == 0
    assert ledger.snapshot()["used_seconds"] == 60
    again = ledger.reserve_call()
    assert again is not None and again.seconds == 600


def test_remaining_daily_budget_shrinks_the_next_call(tmp_path):
    ledger = _ledger(tmp_path)
    ledger.commit(None, 25 * 60, None)
    reservation = ledger.reserve_call()
    assert reservation is not None
    assert reservation.seconds == 5 * 60


def test_day_rollover_resets_usage(tmp_path):
    clock = Clock(datetime(2026, 12, 18, 22, tzinfo=timezone.utc))
    ledger = _ledger(tmp_path, clock)
    ledger.commit(None, 1000, None)
    assert ledger.snapshot()["used_seconds"] == 1000
    clock.moment = datetime(2026, 12, 19, 0, 5, tzinfo=timezone.utc)
    assert ledger.remaining_seconds() == 1800
    assert ledger.snapshot()["used_seconds"] == 0
    assert day_key("UTC", clock.moment) == "2026-12-19"


def test_usage_persists_across_ledgers(tmp_path):
    from voicebridge.usage import CallRecord

    ledger = _ledger(tmp_path)
    ledger.commit(
        None,
        90,
        CallRecord("inbound", "+15551230000", "2026-12-18T00:00:00+00:00", 90, "completed", "openai"),
    )
    reloaded = _ledger(tmp_path)
    snapshot = reloaded.snapshot()
    assert snapshot["used_seconds"] == 90
    assert snapshot["last_call"]["peer"] == "+***0000"
    assert snapshot["last_call"]["direction"] == "inbound"
    audit = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert "+15551230000" in audit


def test_zero_per_call_budget_cannot_reserve(tmp_path):
    ledger = _ledger(tmp_path, per_call=0)
    assert ledger.reserve_call() is None


@pytest.mark.asyncio
async def test_inbound_call_is_refused_when_the_daily_cap_is_spent(settings):
    app = create_app(settings)
    app.state.bridge.ledger.commit(None, 30 * 60, None)
    params = {
        "CallSid": "CA123",
        "From": "+15551230000",
        "To": "+15550001111",
        "Direction": "inbound",
    }
    url = "https://voice.example.com/twilio/voice"
    from tests.conftest import sign_request

    signature = sign_request(settings.twilio_auth_token, url, params)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/twilio/voice",
            data=params,
            headers={"X-Twilio-Signature": signature},
        )
    assert response.status_code == 200
    assert "<Connect>" not in response.text
    assert "<Say>" in response.text
    assert "daily time limit" in response.text
