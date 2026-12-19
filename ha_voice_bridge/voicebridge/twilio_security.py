"""Twilio request authentication, caller allowlists, and stream tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass

# Twilio sends this E.164 value for a withheld caller id. It is a real-looking
# number (Lesotho numbering) so it must be rejected explicitly.
WITHHELD_NUMBERS = frozenset({"+266696687"})
WITHHELD_LABELS = frozenset(
    {
        "anonymous",
        "restricted",
        "withheld",
        "unknown",
        "unavailable",
        "private",
        "blocked",
        "null",
        "none",
        "secret",
    }
)
_E164 = re.compile(r"\+[1-9]\d{7,14}")


def compute_twilio_signature(auth_token: str, url: str, params: dict[str, str]) -> str:
    """Twilio's HMAC-SHA1 signature over the exact URL plus sorted POST fields."""
    material = url + "".join(f"{key}{params[key]}" for key in sorted(params))
    digest = hmac.new(auth_token.encode("utf-8"), material.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")


def validate_twilio_signature(
    auth_token: str,
    url: str,
    params: dict[str, str],
    signature: str | None,
) -> bool:
    if not auth_token or not signature or not url:
        return False
    expected = compute_twilio_signature(auth_token, url, params)
    return hmac.compare_digest(expected, signature.strip())


def normalize_e164(value: str | None) -> str | None:
    """Return canonical E.164, or None for missing, withheld, or malformed ids."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw or raw.lower() in WITHHELD_LABELS:
        return None
    compact = re.sub(r"[\s().\-]", "", raw)
    if not compact or compact.lower() in WITHHELD_LABELS:
        return None
    if compact in WITHHELD_NUMBERS:
        return None
    if not _E164.fullmatch(compact):
        return None
    return compact


def caller_allowed(number: str | None, allowlist: list | tuple) -> bool:
    from voicebridge.callers import allowlist_numbers, parse_caller_entry

    canonical = normalize_e164(number)
    if canonical is None:
        canonical, _name = parse_caller_entry(number)
    if canonical is None:
        return False
    return canonical in allowlist_numbers(allowlist)


def _sign_body(secret: str, body: str) -> str:
    return hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()


def issue_stream_token(
    secret: str,
    *,
    subject: str,
    direction: str,
    alert_id: str | None = None,
    ttl: int = 120,
    now: float | None = None,
) -> str:
    if not secret:
        raise ValueError("stream tokens require a Twilio auth token")
    payload = {
        "exp": int((time.time() if now is None else now) + ttl),
        "sub": subject,
        "dir": direction,
        "aid": alert_id or "",
        "n": secrets.token_hex(8),
    }
    body = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    return f"{body}.{_sign_body(secret, body)}"


def verify_stream_token(secret: str, token: str | None, *, now: float | None = None) -> dict | None:
    if not secret or not token or "." not in token:
        return None
    body, signature = token.rsplit(".", 1)
    expected = _sign_body(secret, body)
    if not hmac.compare_digest(expected, signature):
        return None
    padded = body + ("=" * (-len(body) % 4))
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    expiry = int(payload.get("exp") or 0)
    current = time.time() if now is None else now
    if expiry < current:
        return None
    return payload


class IssuedTokens:
    """Nonces this process actually minted. HMAC alone is not enough: a token
    captured from a finished call is revoked here."""

    def __init__(self):
        self._live: dict[str, float] = {}

    def remember(self, token: str, exp: float) -> None:
        self._purge()
        self._live[token] = exp

    def contains(self, token: str) -> bool:
        self._purge()
        return token in self._live

    def revoke(self, token: str) -> None:
        self._live.pop(token, None)

    def _purge(self) -> None:
        now = time.time()
        expired = [token for token, exp in self._live.items() if exp < now]
        for token in expired:
            self._live.pop(token, None)


def xml_escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def reject_twiml() -> str:
    return '<?xml version="1.0" encoding="UTF-8"?><Response><Reject reason="rejected"/></Response>'


def say_hangup_twiml(message: str) -> str:
    safe = xml_escape(message)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Say>{safe}</Say><Hangup/></Response>"
    )


def hangup_twiml() -> str:
    return '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'


def pause_twiml(seconds: int = 60) -> str:
    length = max(1, min(int(seconds), 120))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Response><Pause length="{length}"/></Response>'
    )


def connect_stream_twiml(ws_url: str, token: str, alert_id: str | None = None) -> str:
    params = f'<Parameter name="token" value="{xml_escape(token)}"/>'
    if alert_id:
        params += f'<Parameter name="alert_id" value="{xml_escape(alert_id)}"/>'
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response><Connect><Stream "
        f'url="{xml_escape(ws_url)}">{params}</Stream></Connect></Response>'
    )


def media_ws_url(public_base_url: str) -> str:
    """WebSocket URL for <Stream>, with no query string.

    Twilio strips query strings from the Stream URL and reports handshake
    error 31920 when the upgrade is rejected. The stream token is carried
    in <Parameter name="token"> and checked from the start event.
    """
    base = public_base_url.rstrip("/")
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://") :]
    else:
        ws_base = base
    return f"{ws_base}/twilio/media"


def signed_webhook_url(public_base_url: str, path: str, query: str) -> str:
    base = public_base_url.rstrip("/")
    if query:
        return f"{base}{path}?{query}"
    return f"{base}{path}"


@dataclass
class PendingAlert:
    id: str
    to: str
    title: str
    message: str
    context: dict
    created: float


class AlertStore:
    def __init__(self, ttl: float = 600):
        self.ttl = ttl
        self._items: dict[str, PendingAlert] = {}

    def put(self, to: str, title: str, message: str, context: dict | None) -> PendingAlert:
        self._purge()
        alert = PendingAlert(
            id=secrets.token_urlsafe(18),
            to=to,
            title=title.strip()[:200] or "Alert",
            message=message.strip()[:2000],
            context=context if isinstance(context, dict) else {},
            created=time.time(),
        )
        self._items[alert.id] = alert
        return alert

    def peek(self, alert_id: str | None) -> PendingAlert | None:
        self._purge()
        if not alert_id:
            return None
        return self._items.get(alert_id)

    def discard(self, alert_id: str | None) -> None:
        if alert_id:
            self._items.pop(alert_id, None)

    def _purge(self) -> None:
        cutoff = time.time() - self.ttl
        stale = [key for key, item in self._items.items() if item.created < cutoff]
        for key in stale:
            self._items.pop(key, None)


def alert_speech(alert: PendingAlert) -> str:
    context = json.dumps(alert.context, default=str, ensure_ascii=True)[:2000]
    return (
        "URGENT HOUSEHOLD ALERT. Speak this to the person who answered, immediately, "
        "in one or two short sentences. Then answer follow-up questions using the home tools. "
        f"Title: {alert.title}. Message: {alert.message}. Context: {context}."
    )


GOODBYE_TEXT = (
    "The configured call time limit has been reached. "
    "Say one short goodbye sentence now and do not ask a question."
)
