"""Add-on options and local-development settings.

Secrets are read from `/data/options.json` or environment variables. Nothing
in this module embeds household names, phone numbers, or API keys.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from voicebridge.guardrails import DEFAULT_ALLOWED_DOMAINS, LEGACY_DEFAULT_ALLOWED_DOMAINS

DEFAULT_SYSTEM_PROMPT = """You are the household voice assistant for this Home Assistant installation.
Speak briefly and plainly, as on a phone call. Use the tools to answer questions about the home and to carry out safe requests.
You can read any entity the tools return, including entities hidden from Assist.
When the session instructions list a controllable entity that matches the request, call call_service once with that entity id. Do not search first.
To check which lights or devices are active, call search_entities with state="on". Status and indicator LEDs are omitted from those listings.
For a select entity, read its options from search_entities or get_entity_state, then call select.select_option. If the caller starts a vehicle or device without naming a preset, leave the current preset unchanged.
Before calling a parameterized script, use get_service_schema to read its fields, then pass those fields in call_service. For a request such as announcing to a person, look up where they are with the tools, then call the matching script.
You cannot disarm or bypass the alarm, clear alarm codes, trigger the alarm, unlock or open locks, or perform any action a tool refuses.
If a tool result has blocked set to true, tell the caller the action is blocked for security. Do not suggest a workaround.
When an urgent alert is injected into the conversation, speak the alert text out loud immediately. Do not call tools or look anything up before speaking the alert. Then answer follow-up questions.
Never guess a name. After the initial pickup greeting, respond directly to each request with no repeated greeting, no name prefix, and no conversational filler.
Do not say an action succeeded unless a tool result says it succeeded.
Do not recite API keys, tokens, phone numbers, or alarm codes.
"""

_BOOL_KEYS = {"log_calls", "log_transcripts", "outbound_voicemail_detection"}
_INT_KEYS = {"max_call_minutes", "daily_max_minutes", "port"}
_LIST_KEYS = {
    "allowed_callers",
    "caller_names",
    "alert_allowlist",
    "extra_blocked_services",
    "extra_blocked_entities",
    "allowed_service_domains",
}
_CALLER_NAME_KEYS = {"caller_names"}
_ENV_KEYS = {
    "PROVIDER": "provider",
    "OPENAI_API_KEY": "openai_api_key",
    "OPENAI_MODEL": "openai_model",
    "OPENAI_VOICE": "openai_voice",
    "OPENAI_TRANSCRIPTION_MODEL": "openai_transcription_model",
    "OPENAI_VAD_EAGERNESS": "openai_vad_eagerness",
    "OPENAI_NOISE_REDUCTION": "openai_noise_reduction",
    "OPENAI_BASE_URL": "openai_base_url",
    "GEMINI_API_KEY": "gemini_api_key",
    "GEMINI_MODEL": "gemini_model",
    "GEMINI_VOICE": "gemini_voice",
    "GEMINI_WS_URL": "gemini_ws_url",
    "PUBLIC_BASE_URL": "public_base_url",
    "TWILIO_ACCOUNT_SID": "twilio_account_sid",
    "TWILIO_AUTH_TOKEN": "twilio_auth_token",
    "TWILIO_FROM_NUMBER": "twilio_from_number",
    "ALLOWED_CALLERS": "allowed_callers",
    "CALLER_NAMES": "caller_names",
    "MAX_CALL_MINUTES": "max_call_minutes",
    "DAILY_MAX_MINUTES": "daily_max_minutes",
    "USAGE_TIMEZONE": "usage_timezone",
    "ALERT_SHARED_SECRET": "alert_shared_secret",
    "ALERT_ALLOWLIST": "alert_allowlist",
    "OUTBOUND_VOICEMAIL_DETECTION": "outbound_voicemail_detection",
    "OUTBOUND_VOICEMAIL_ACTION": "outbound_voicemail_action",
    "EXTRA_BLOCKED_SERVICES": "extra_blocked_services",
    "EXTRA_BLOCKED_ENTITIES": "extra_blocked_entities",
    "ALLOWED_SERVICE_DOMAINS": "allowed_service_domains",
    "SYSTEM_PROMPT": "system_prompt",
    "LOG_CALLS": "log_calls",
    "LOG_TRANSCRIPTS": "log_transcripts",
    "WEB_SHARED_SECRET": "web_shared_secret",
    "LOG_LEVEL": "log_level",
    "HA_URL": "ha_url",
    "HA_TOKEN": "ha_token",
    "DATA_DIR": "data_dir",
    "HOST": "host",
    "PORT": "port",
}


class Settings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    provider: str = "openai"
    openai_api_key: str = Field(default="", repr=False)
    openai_model: str = "gpt-realtime-2.1-mini"
    openai_voice: str = "marin"
    openai_transcription_model: str = ""
    openai_vad_eagerness: str = "auto"
    openai_noise_reduction: str = "near_field"
    openai_base_url: str = "wss://api.openai.com/v1/realtime"
    gemini_api_key: str = Field(default="", repr=False)
    gemini_model: str = "gemini-live-1"
    gemini_voice: str = "Puck"
    gemini_ws_url: str = (
        "wss://generativelanguage.googleapis.com/ws/"
        "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
    )
    public_base_url: str = ""
    twilio_account_sid: str = ""
    twilio_auth_token: str = Field(default="", repr=False)
    twilio_from_number: str = ""
    allowed_callers: list[str] = Field(default_factory=list)
    caller_names: list = Field(default_factory=list)
    max_call_minutes: int = 10
    daily_max_minutes: int = 30
    usage_timezone: str = "UTC"
    alert_shared_secret: str = Field(default="", repr=False)
    alert_allowlist: list[str] = Field(default_factory=list)
    outbound_voicemail_detection: bool = True
    outbound_voicemail_action: str = "leave_message"
    extra_blocked_services: list[str] = Field(default_factory=list)
    extra_blocked_entities: list[str] = Field(default_factory=list)
    allowed_service_domains: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_DOMAINS))
    system_prompt: str = ""
    log_calls: bool = True
    log_transcripts: bool = False
    web_shared_secret: str = Field(default="", repr=False)
    log_level: str = "info"
    ha_url: str = ""
    ha_token: str = Field(default="", repr=False)
    data_dir: str = ""
    host: str = "0.0.0.0"
    port: int = 8099

    @field_validator("allowed_service_domains")
    @classmethod
    def _domains(cls, value: list[str]) -> list[str]:
        items = [str(item).strip() for item in value if str(item).strip()]
        folded = {item.casefold() for item in items}
        if folded == {item.casefold() for item in LEGACY_DEFAULT_ALLOWED_DOMAINS}:
            items.append("select")
        return items

    @field_validator("provider")
    @classmethod
    def _provider(cls, value: str) -> str:
        name = (value or "openai").strip().lower()
        if name not in {"openai", "gemini"}:
            raise ValueError("provider must be openai or gemini")
        return name

    @field_validator("max_call_minutes", "daily_max_minutes", "port")
    @classmethod
    def _positive(cls, value: int) -> int:
        return max(1, int(value))

    @field_validator("outbound_voicemail_action")
    @classmethod
    def _voicemail_action(cls, value: str) -> str:
        name = (value or "leave_message").strip().lower()
        if name not in {"leave_message", "hangup"}:
            return "leave_message"
        return name

    @field_validator("log_level")
    @classmethod
    def _level(cls, value: str) -> str:
        name = (value or "info").strip().lower()
        if name not in {"debug", "info", "warning", "error"}:
            return "info"
        return name

    @field_validator("openai_vad_eagerness")
    @classmethod
    def _eagerness(cls, value: str) -> str:
        name = (value or "auto").strip().lower()
        if name not in {"auto", "low", "medium", "high"}:
            return "auto"
        return name

    @field_validator("openai_noise_reduction")
    @classmethod
    def _noise(cls, value: str) -> str:
        name = (value or "near_field").strip().lower()
        if name not in {"near_field", "far_field", "off"}:
            return "near_field"
        return name

    def resolved_prompt(self) -> str:
        extra = (self.system_prompt or "").strip()
        if not extra:
            return DEFAULT_SYSTEM_PROMPT
        return f"{DEFAULT_SYSTEM_PROMPT.rstrip()}\n\n{extra}"

    def resolved_transcription_model(self) -> str:
        """Caller-side transcription model.

        An empty model skips transcription. When call transcripts are logged and
        the field is empty, use a small model so the caller's words are logged too.
        """
        chosen = (self.openai_transcription_model or "").strip()
        if chosen:
            return chosen
        if self.log_transcripts:
            return "gpt-4o-mini-transcribe"
        return ""

    def active_model(self) -> str:
        if self.provider == "gemini":
            return self.gemini_model
        return self.openai_model

    def provider_config_error(self) -> str | None:
        if self.provider == "openai" and not self.openai_api_key.strip():
            return "OpenAI API key is not configured"
        if self.provider == "gemini" and not self.gemini_api_key.strip():
            return "Gemini API key is not configured"
        return None

    def resolved_data_dir(self) -> Path:
        if self.data_dir:
            return Path(self.data_dir)
        data = Path("/data")
        if data.is_dir() and os.access(data, os.W_OK):
            return data
        return Path.cwd() / ".voicebridge-data"


def _coerce(key: str, value):
    if value is None:
        return None
    if key in _BOOL_KEYS:
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}
    if key in _INT_KEYS:
        return int(value)
    if key in _CALLER_NAME_KEYS:
        if isinstance(value, list):
            return list(value)
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
    if key in _LIST_KEYS:
        if isinstance(value, list):
            return [str(item) for item in value]
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
    return value


def load_settings(options_path: str | None = None) -> Settings:
    path = options_path or os.environ.get("OPTIONS_PATH", "/data/options.json")
    raw: dict = {}
    file_path = Path(path)
    if file_path.is_file():
        loaded = json.loads(file_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw = loaded
    merged: dict = {}
    for key, value in raw.items():
        coerced = _coerce(key, value)
        if coerced is not None:
            merged[key] = coerced
    for env_name, key in _ENV_KEYS.items():
        if env_name not in os.environ:
            continue
        text = os.environ[env_name]
        if text == "":
            continue
        merged[key] = _coerce(key, text)
    return Settings.model_validate(merged)


def resolve_ha_api(settings: Settings) -> tuple[str, str]:
    """Prefer the HAOS supervisor proxy, then HA_URL + HA_TOKEN for local dev."""
    supervisor = os.environ.get("SUPERVISOR_TOKEN", "").strip()
    if supervisor:
        return "http://supervisor/core/api", supervisor
    url = (settings.ha_url or os.environ.get("HA_URL", "")).strip().rstrip("/")
    token = (settings.ha_token or os.environ.get("HA_TOKEN", "")).strip()
    if url and token:
        if not url.endswith("/api"):
            url = f"{url}/api"
        return url, token
    return "http://supervisor/core/api", ""
