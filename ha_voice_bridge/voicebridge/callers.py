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
_UNNAMED_GREETING = "Hey, what can I do for you?"
_AFTER_GREETING = (
    "After the initial pickup greeting, respond directly to each request with no "
    "repeated greeting, no name prefix, and no conversational filler."
)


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
    name = greeting_name(caller_name) if caller_name else None
    if name:
        return f"Hey {name}, what can I do for you?"
    return _UNNAMED_GREETING


def pickup_greeting_instruction(caller_name: str | None = None) -> str:
    """One-time connect greeting. This text is not part of the standing prompt."""
    line = inbound_greeting_example(caller_name)
    return (
        "The call just connected. Say this one brief pickup greeting out loud now, "
        f"then stop and wait: '{line}' "
        "No filler words, no extra chatter, and do not wait for them to speak first. "
        "Do not call tools."
    )


def session_caller_note(direction: str, caller_name: str | None = None) -> str:
    name = greeting_name(caller_name) if caller_name else None
    if direction == "inbound":
        if name:
            return (
                f"The caller is {name}. {_AFTER_GREETING} Never recite phone numbers."
            )
        return (
            "The caller is an allowlisted household phone. Never guess a name. "
            f"{_AFTER_GREETING} Never recite phone numbers."
        )
    if direction == "outbound":
        if name:
            return (
                f"You placed this call to {name} about an urgent alert. "
                "Speak the alert text out loud immediately, in one or two short sentences. "
                "Do not call tools before speaking the alert. Do not look anything up first. "
                "Do not open with a pickup greeting. Never recite phone numbers. "
                f"{_AFTER_GREETING}"
            )
        return (
            "You placed this call to an allowlisted household phone about an urgent alert. "
            "Speak the alert text out loud immediately, in one or two short sentences. "
            "Do not call tools before speaking the alert. Do not look anything up first. "
            "Do not open with a pickup greeting. Never recite phone numbers. "
            f"{_AFTER_GREETING}"
        )
    if name:
        return (
            f"The person is {name}, using the in-home voice panel. "
            f"{_AFTER_GREETING} Never recite phone numbers."
        )
    return (
        "The person is using the in-home voice panel. Never guess a name. "
        f"{_AFTER_GREETING}"
    )


def session_instructions(base_prompt: str, direction: str, caller_name: str | None = None) -> str:
    return f"{base_prompt.rstrip()}\n\n{session_caller_note(direction, caller_name)}"
