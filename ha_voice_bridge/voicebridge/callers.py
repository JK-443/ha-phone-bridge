"""Caller-name lookup and greeting instructions.

Phone numbers stay in add-on options. Session instructions receive only a
sanitized first name, never a number.
"""

from __future__ import annotations

import re
from typing import Any

from voicebridge.twilio_security import normalize_e164

_ANGLE = re.compile(r"^(?P<name>.+?)\s*<(?P<number>[^>]+)>\s*$")
_COLON = re.compile(r"^(?P<name>[^:]+):\s*(?P<number>.+)$")
_EQUALS = re.compile(r"^(?P<number>.+?)\s*=\s*(?P<name>.+)$")
_NAME_CHARS = re.compile(r"[^\w\s'\-]", re.UNICODE)
_UNNAMED_GREETING = "Hi, what can I help you with?"


def greeting_name(value: str | None) -> str | None:
    """Return a short first name safe to put in session instructions."""
    if value is None:
        return None
    raw = " ".join(str(value).split())
    if not raw:
        return None
    if "@" in raw:
        raw = raw.split("@", 1)[0]
    cleaned = _NAME_CHARS.sub("", raw).strip(" -'")
    cleaned = " ".join(cleaned.split())
    if not cleaned or any(character.isdigit() for character in cleaned):
        return None
    first = cleaned.split()[0][:40].strip(" -'")
    return first or None


def parse_caller_entry(value: Any) -> tuple[str | None, str | None]:
    """Return ``(e164, greeting_name)`` from a mapping, named string, or number."""
    if value is None:
        return None, None
    if isinstance(value, dict):
        number = normalize_e164(
            value.get("number") or value.get("phone") or value.get("to") or value.get("caller")
        )
        name = greeting_name(value.get("name") or value.get("label") or value.get("caller_name"))
        return number, name
    raw = str(value).strip()
    if not raw:
        return None, None
    match = _ANGLE.fullmatch(raw)
    if match:
        return normalize_e164(match.group("number")), greeting_name(match.group("name"))
    match = _COLON.fullmatch(raw)
    if match:
        number = normalize_e164(match.group("number"))
        if number:
            return number, greeting_name(match.group("name"))
    match = _EQUALS.fullmatch(raw)
    if match:
        number = normalize_e164(match.group("number"))
        if number:
            return number, greeting_name(match.group("name"))
    return normalize_e164(raw), None


def allowlist_numbers(entries: list | tuple | None) -> set[str]:
    numbers: set[str] = set()
    for item in entries or []:
        number, _name = parse_caller_entry(item)
        if number:
            numbers.add(number)
    return numbers


def caller_name_index(settings) -> dict[str, str]:
    """Map E.164 numbers to greeting names.

    ``allowed_callers`` remains the inbound security allowlist. Names on that
    list are accepted for convenience. ``caller_names`` only labels numbers; it
    does not grant access. Later ``caller_names`` entries override earlier ones.
    """
    mapping: dict[str, str] = {}
    for item in list(getattr(settings, "allowed_callers", None) or []):
        number, name = parse_caller_entry(item)
        if number and name:
            mapping[number] = name
    for item in list(getattr(settings, "caller_names", None) or []):
        number, name = parse_caller_entry(item)
        if number and name:
            mapping[number] = name
    return mapping


def resolve_phone_caller_name(number: str | None, settings) -> str | None:
    canonical = normalize_e164(number)
    if canonical is None:
        number_from_entry, name_from_entry = parse_caller_entry(number)
        canonical = number_from_entry
        if canonical is None:
            return name_from_entry
    return caller_name_index(settings).get(canonical)


def name_from_ha_headers(headers) -> str | None:
    """Resolve the signed-in Home Assistant user from ingress headers."""
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if getter is None:
        return None
    display = getter("x-remote-user-display-name") or getter("X-Remote-User-Display-Name")
    username = getter("x-remote-user-name") or getter("X-Remote-User-Name")
    return greeting_name(display) or greeting_name(username)


def inbound_greeting_example(caller_name: str | None) -> str:
    if caller_name:
        return f"Hi {caller_name}, what can I help you with?"
    return _UNNAMED_GREETING


def session_caller_note(direction: str, caller_name: str | None = None) -> str:
    name = greeting_name(caller_name) if caller_name else None
    if direction == "inbound":
        if name:
            return (
                f"The caller is {name}. Always greet them by name right away when the call connects, "
                f"for example: '{inbound_greeting_example(name)}' Never recite phone numbers."
            )
        return (
            "The caller is an allowlisted household phone. Greet them warmly without guessing a name, "
            f"for example: '{_UNNAMED_GREETING}' Never recite phone numbers."
        )
    if direction == "outbound":
        if name:
            return (
                f"You placed this call to {name} about an urgent alert. Address them by name naturally. "
                "Speak the alert immediately. Do not open with a 'what can I help you with?' greeting. "
                "Never recite phone numbers."
            )
        return (
            "You placed this call to an allowlisted household phone about an urgent alert. "
            "Speak the alert immediately. Do not open with a 'what can I help you with?' greeting. "
            "Never recite phone numbers."
        )
    if name:
        return (
            f"The person is {name}, using the in-home voice panel. Always greet them by name right away "
            f"when the session starts, for example: '{inbound_greeting_example(name)}' Never recite phone numbers."
        )
    return (
        "The person is using the in-home voice panel. Greet them warmly without guessing a name, "
        f"for example: '{_UNNAMED_GREETING}'"
    )


def session_instructions(base_prompt: str, direction: str, caller_name: str | None = None) -> str:
    return f"{base_prompt.rstrip()}\n\n{session_caller_note(direction, caller_name)}"
