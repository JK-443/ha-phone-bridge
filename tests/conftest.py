from __future__ import annotations

import base64
import hashlib
import hmac

import pytest

from voicebridge.config import Settings
from voicebridge.main import create_app


def sign_request(token: str, url: str, params: dict[str, str]) -> str:
    """Independent copy of Twilio's documented HMAC-SHA1 signing rule."""
    material = url + "".join(f"{key}{params[key]}" for key in sorted(params))
    digest = hmac.new(token.encode("utf-8"), material.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        provider="openai",
        openai_api_key="sk-test",
        openai_model="gpt-realtime-2.1-mini",
        gemini_api_key="gem-test",
        gemini_model="gemini-live-1",
        public_base_url="https://voice.example.com",
        twilio_account_sid="AC0123456789abcdef",
        twilio_auth_token="test-auth-token",
        twilio_from_number="+15550001111",
        allowed_callers=["+15551230000"],
        alert_shared_secret="alert-secret",
        alert_allowlist=["+15551230000"],
        max_call_minutes=10,
        daily_max_minutes=30,
        data_dir=str(tmp_path),
        log_calls=True,
        extra_blocked_services=["cover.open_cover"],
        extra_blocked_entities=["cover.garage*"],
    )


@pytest.fixture
def application(settings):
    return create_app(settings)
