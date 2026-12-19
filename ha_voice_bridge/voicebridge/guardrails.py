"""Code-enforced Home Assistant service guardrails.

Permanent blocks live in this module as constants. Add-on options can add
blocked services and entity patterns. They cannot remove alarm disarm/bypass/
trigger/code-clear or lock unlock/open.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass

SECURITY_MESSAGE = (
    "Blocked for security. This action is permanently refused by the voice bridge "
    "and cannot be performed by voice. Tell the caller it is blocked for security."
)

DEFAULT_ALLOWED_DOMAINS: tuple[str, ...] = (
    "light",
    "switch",
    "scene",
    "climate",
    "media_player",
    "input_boolean",
    "script",
)

_ALARM_DOMAINS = frozenset({"alarm_control_panel", "alarmo"})
_LOCK_OPEN_SERVICES = frozenset({"unlock", "open"})
_ALARM_EXACT = frozenset({"alarm_disarm", "disarm", "alarm_trigger", "trigger"})

# Service names that disarm, bypass, or clear codes are refused for every domain,
# including scripts whose service name is the script object id.
_UNIVERSAL_DANGEROUS = re.compile(
    r"disarm|bypass|code[_\-]?clear|clear[_\-]?code|remove[_\-]?code|delete[_\-]?code|reset[_\-]?code",
    re.IGNORECASE,
)
_CODE_CLEAR = re.compile(
    r"(code.*clear|clear.*code|remove.*code|delete.*code|reset.*code)",
    re.IGNORECASE,
)
# script.turn_on on script.disarm_alarm / script.unlock_door still names the
# dangerous action in the entity id. Token boundaries avoid "unlocked" sensors.
_ENTITY_BYPASS = re.compile(
    r"(^|[_\-])(disarm|bypass|unlock|alarm_trigger|clear_code|code_clear)([_\-]|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    code: str
    action: str
    message: str
    entity_ids: tuple[str, ...] = ()

    def as_tool_result(self) -> dict:
        if self.allowed:
            return {"ok": True, "code": "ok", "action": self.action, "entity_id": list(self.entity_ids)}
        return {
            "ok": False,
            "blocked": self.code == "security_blocked",
            "code": self.code,
            "action": self.action,
            "entity_id": list(self.entity_ids),
            "message": self.message,
        }


def normalize_action(domain: str | None, service: str | None) -> tuple[str, str]:
    domain_s = (domain or "").strip().lower()
    service_s = (service or "").strip().lower()
    if "." in domain_s and not service_s:
        domain_s, service_s = domain_s.split(".", 1)
    elif "." in service_s and not domain_s:
        domain_s, service_s = service_s.split(".", 1)
    elif "." in service_s:
        left, right = service_s.split(".", 1)
        if left == domain_s:
            service_s = right
    return domain_s, service_s


def collect_entity_ids(entity_id, service_data: dict | None) -> list[str]:
    found: list[str] = []

    def add(value) -> None:
        if value is None:
            return
        if isinstance(value, str):
            text = value.strip()
            if text:
                found.append(text)
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                add(item)

    add(entity_id)
    data = service_data if isinstance(service_data, dict) else {}
    add(data.get("entity_id"))
    target = data.get("target")
    if isinstance(target, dict):
        add(target.get("entity_id"))

    seen: set[str] = set()
    unique: list[str] = []
    for item in found:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def _matches_any(value: str, patterns: list[str]) -> str | None:
    folded = value.casefold()
    for pattern in patterns:
        raw = (pattern or "").strip()
        if not raw:
            continue
        if fnmatch.fnmatch(folded, raw.casefold()):
            return raw
    return None


def _alarm_service_blocked(service: str) -> bool:
    if service in _ALARM_EXACT:
        return True
    if "disarm" in service or "bypass" in service:
        return True
    if _CODE_CLEAR.search(service):
        return True
    return False


def _entity_bypass(entity_id: str) -> bool:
    object_id = entity_id.split(".", 1)[-1]
    return _ENTITY_BYPASS.search(object_id) is not None


def hidden_from_voice_listing(entity_id: str, extra_blocked_entities: list[str] | None = None) -> bool:
    """Entities the prompt must not advertise as controllable.

    Alarm panels and locks are omitted even when their domain is allowlisted,
    because disarm, trigger, unlock, and open stay permanently blocked.
    Entity ids that name those actions, and extra blocked patterns, are omitted too.
    """
    text = (entity_id or "").strip()
    if not text or "." not in text:
        return True
    domain = text.split(".", 1)[0].casefold()
    if domain in _ALARM_DOMAINS or domain == "lock":
        return True
    if _entity_bypass(text):
        return True
    if _matches_any(text, list(extra_blocked_entities or [])):
        return True
    return False


def permanent_security_reason(domain: str, service: str, entity_ids: list[str]) -> str | None:
    """Reason string when a call hits a block that options cannot disable."""
    full = f"{domain}.{service}"
    if domain == "lock" and service in _LOCK_OPEN_SERVICES:
        return f"{full} is permanently blocked"
    if domain in _ALARM_DOMAINS and _alarm_service_blocked(service):
        return f"{full} is permanently blocked"
    if _UNIVERSAL_DANGEROUS.search(service):
        return f"{full} is permanently blocked"
    for entity_id in entity_ids:
        if _entity_bypass(entity_id):
            return f"entity {entity_id} is permanently blocked"
    return None


def evaluate_service_call(
    *,
    domain: str | None,
    service: str | None,
    entity_id=None,
    service_data: dict | None = None,
    allowed_domains: list[str] | None = None,
    extra_blocked_services: list[str] | None = None,
    extra_blocked_entities: list[str] | None = None,
) -> GuardDecision:
    """Decide whether a service call may be forwarded to Home Assistant.

    Permanent alarm and lock blocks are applied before the configurable
    patterns and before the safe-domain allowlist. There is no argument that
    turns those permanent blocks off.
    """
    domain_s, service_s = normalize_action(domain, service)
    entities = collect_entity_ids(entity_id, service_data)
    action = f"{domain_s}.{service_s}" if domain_s or service_s else ""
    if not domain_s or not service_s:
        return GuardDecision(
            allowed=False,
            code="invalid_action",
            action=action,
            message="A domain and a service are required.",
            entity_ids=tuple(entities),
        )

    reason = permanent_security_reason(domain_s, service_s, entities)
    if reason:
        return GuardDecision(
            allowed=False,
            code="security_blocked",
            action=action,
            message=f"{SECURITY_MESSAGE} ({reason}.)",
            entity_ids=tuple(entities),
        )

    blocked_service = _matches_any(action, list(extra_blocked_services or []))
    if blocked_service:
        return GuardDecision(
            allowed=False,
            code="security_blocked",
            action=action,
            message=(
                f"{SECURITY_MESSAGE} (matches blocked service pattern {blocked_service!r}.)"
            ),
            entity_ids=tuple(entities),
        )

    for entity in entities:
        blocked_entity = _matches_any(entity, list(extra_blocked_entities or []))
        if blocked_entity:
            return GuardDecision(
                allowed=False,
                code="security_blocked",
                action=action,
                message=(
                    f"{SECURITY_MESSAGE} (entity {entity} matches blocked pattern {blocked_entity!r}.)"
                ),
                entity_ids=tuple(entities),
            )

    allow = {item.strip().lower() for item in (allowed_domains or []) if item and str(item).strip()}
    if domain_s not in allow:
        return GuardDecision(
            allowed=False,
            code="domain_not_allowed",
            action=action,
            message=(
                f"The domain '{domain_s}' is not in the safe control allowlist. "
                "Refused without calling Home Assistant."
            ),
            entity_ids=tuple(entities),
        )

    return GuardDecision(
        allowed=True,
        code="ok",
        action=action,
        message="allowed",
        entity_ids=tuple(entities),
    )
