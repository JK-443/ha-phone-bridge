from __future__ import annotations

import json

import httpx
import pytest

from voicebridge.config import DEFAULT_SYSTEM_PROMPT, Settings, load_settings, resolve_ha_api
from voicebridge.ha_client import HAClient, parse_area_rows


def _client(handler) -> HAClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return HAClient("http://supervisor/core/api", "supervisor-token", client=http)


@pytest.mark.asyncio
async def test_client_uses_the_supervisor_api_and_bearer_token():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers["authorization"]
        if request.url.path.endswith("/states/light.kitchen"):
            return httpx.Response(200, json={"entity_id": "light.kitchen", "state": "on", "attributes": {}})
        if request.url.path.endswith("/states"):
            return httpx.Response(200, json=[{"entity_id": "light.kitchen", "state": "on"}])
        if "/history/period/" in request.url.path:
            assert request.url.params["filter_entity_id"] == "sensor.temp"
            return httpx.Response(200, json=[[{"state": "20", "last_changed": "2026-12-18T00:00:00Z"}]])
        if request.url.path.endswith("/template"):
            body = json.loads(request.content)
            assert "areas()" in body["template"]
            return httpx.Response(200, json="Kitchen||light.kitchen")
        if request.url.path.endswith("/services/light/turn_on"):
            assert json.loads(request.content)["entity_id"] == "light.kitchen"
            return httpx.Response(200, json=[{"entity_id": "light.kitchen", "state": "on"}])
        if request.url.path.endswith("/services"):
            return httpx.Response(
                200,
                json=[
                    {
                        "domain": "script",
                        "services": {
                            "announce_to_person": {
                                "name": "Announce to person",
                                "description": "Speak a message in the person's current room.",
                                "fields": {"message": {"required": True, "selector": {"text": {}}}},
                            }
                        },
                    }
                ],
            )
        return httpx.Response(404)

    client = _client(handler)
    states = await client.get_states()
    assert states[0]["entity_id"] == "light.kitchen"
    assert seen["auth"] == "Bearer supervisor-token"
    assert seen["path"] == "/core/api/states"
    state = await client.get_state("light.kitchen")
    assert state["state"] == "on"
    history = await client.get_history("sensor.temp", 2)
    assert history[0]["state"] == "20"
    template = await client.render_template("{{ areas() }}")
    assert "light.kitchen" in template
    changed = await client.call_service("light", "turn_on", {"entity_id": "light.kitchen"})
    assert changed[0]["state"] == "on"
    services = await client.get_services()
    assert services[0]["domain"] == "script"
    assert "announce_to_person" in services[0]["services"]


def test_parse_area_rows():
    mapping = parse_area_rows("Kitchen||light.kitchen\nHall||binary_sensor.hall_door\nnoise")
    assert mapping == {"light.kitchen": "Kitchen", "binary_sensor.hall_door": "Hall"}


def test_custom_instructions_are_appended_after_the_builtin_prompt():
    assert Settings().resolved_prompt() == DEFAULT_SYSTEM_PROMPT
    text = Settings(system_prompt="Prefer short answers.").resolved_prompt()
    assert text.startswith(DEFAULT_SYSTEM_PROMPT.rstrip())
    assert text.endswith("Prefer short answers.")
    assert "blocked for security" in text
    assert 'state="on"' in DEFAULT_SYSTEM_PROMPT
    assert "select.select_option" in DEFAULT_SYSTEM_PROMPT
    assert "get_service_schema" in DEFAULT_SYSTEM_PROMPT


def test_supervisor_token_wins_and_dev_url_is_the_fallback(monkeypatch):
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    monkeypatch.delenv("HA_URL", raising=False)
    monkeypatch.delenv("HA_TOKEN", raising=False)
    monkeypatch.setenv("HA_URL", "http://ha.local:8123")
    monkeypatch.setenv("HA_TOKEN", "dev-token")
    assert resolve_ha_api(Settings()) == ("http://ha.local:8123/api", "dev-token")
    monkeypatch.setenv("SUPERVISOR_TOKEN", "sup-token")
    assert resolve_ha_api(Settings(ha_url="http://ha.local:8123", ha_token="dev-token")) == (
        "http://supervisor/core/api",
        "sup-token",
    )


def test_options_file_and_env_override(tmp_path, monkeypatch):
    options = tmp_path / "options.json"
    options.write_text(
        json.dumps({"provider": "gemini", "gemini_model": "gemini-live-1", "allowed_callers": ["+15551230000"]}),
        encoding="utf-8",
    )
    monkeypatch.delenv("PROVIDER", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")
    loaded = load_settings(str(options))
    assert loaded.provider == "gemini"
    assert loaded.gemini_model == "gemini-live-1"
    assert loaded.allowed_callers == ["+15551230000"]
    assert loaded.openai_api_key == "sk-from-env"
    monkeypatch.setenv("PROVIDER", "openai")
    assert load_settings(str(options)).provider == "openai"


def test_log_transcripts_defaults_off_and_loads_from_options(tmp_path, monkeypatch):
    assert Settings().log_transcripts is False
    options = tmp_path / "options.json"
    options.write_text(
        json.dumps({"log_transcripts": True, "openai_vad_eagerness": "low", "openai_noise_reduction": "off"}),
        encoding="utf-8",
    )
    monkeypatch.delenv("LOG_TRANSCRIPTS", raising=False)
    monkeypatch.delenv("OPENAI_VAD_EAGERNESS", raising=False)
    loaded = load_settings(str(options))
    assert loaded.log_transcripts is True
    assert loaded.openai_vad_eagerness == "low"
    assert loaded.openai_noise_reduction == "off"
    assert loaded.resolved_transcription_model() == "gpt-4o-mini-transcribe"
