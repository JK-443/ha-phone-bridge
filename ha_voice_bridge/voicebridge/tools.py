"""Home Assistant tools exposed to the realtime voice models.

Read tools can see every entity returned by the Core REST API, including
entities hidden from Assist. Control goes through the code guardrails before
any HTTP call is made.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

logger = logging.getLogger(__name__)

from voicebridge.config import Settings
from voicebridge.guardrails import (
    DEFAULT_ALLOWED_DOMAINS,
    evaluate_service_call,
    hidden_from_voice_listing,
)
from voicebridge.ha_client import AREA_TEMPLATE, HAError, parse_area_rows

# Short enough that a call reuses one Home Assistant read, and a later
# search still notices a light that changed during the conversation.
SNAPSHOT_TTL_SECONDS = 12.0
PRELOAD_TIMEOUT_SECONDS = 3.0
_MAX_LISTED_ENTITIES = 80
_MAX_CONTEXT_CHARS = 4500
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "can",
        "could",
        "for",
        "from",
        "in",
        "is",
        "it",
        "just",
        "me",
        "my",
        "of",
        "off",
        "on",
        "please",
        "set",
        "that",
        "the",
        "this",
        "to",
        "turn",
        "with",
        "would",
        "you",
    }
)
_UNAVAILABLE_STATES = frozenset({"unavailable", "unknown"})
_INACTIVE_STATES = frozenset({"off", "closed", "idle", "standby", "paused", "not_home"})
_DEVICE_DOMAINS = frozenset({"light", "switch", "climate", "media_player", "select", "fan", "cover"})
_HELPER_DOMAINS = frozenset({"input_boolean", "input_select", "script", "scene"})
_SELECT_DOMAINS = frozenset({"select", "input_select"})
_LED_QUERY_TOKENS = frozenset({"led", "leds", "indicator", "indicators", "status", "ring", "esp32"})
_ROOM_AREA_TOKENS = frozenset({"room", "rooms", "area", "areas"})
_ACTION_QUERY_TOKENS = frozenset(
    {
        "activate",
        "begin",
        "close",
        "launch",
        "open",
        "press",
        "run",
        "start",
        "stop",
        "toggle",
        "trigger",
        "turn",
    }
)
_STATUS_LED_ID = re.compile(
    r"(status[_-]?led|esp32[_-]?led|led[_-]?ring|voice[_-]?led|indicator[_-]?led|"
    r"[_-]led[_-]status|status[_-]?indicator|sechub[_-]?status)",
    re.IGNORECASE,
)
_STATUS_LED_NAME = re.compile(
    r"\b(status led|indicator led|esp32 led|led ring|voice led|status indicator|status light)\b",
    re.IGNORECASE,
)
_CONTEXT_HEADER = (
    "Controllable entities loaded for this call, grouped by area. "
    "When the caller names one, call call_service immediately with its domain, service, and entity_id. "
    "Do not call search_entities first for a device listed here. "
    "Lights and switches use turn_on or turn_off. Select entities use select_option after checking options. "
    "States can be a few seconds old."
)

_OPENING_CLASSES = {"door", "window", "garage_door", "opening"}
_HAZARD_CLASSES = {"moisture", "smoke", "gas", "carbon_monoxide", "safety", "tamper", "problem"}

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "search_entities",
        "description": (
            "Search Home Assistant entities by words in the entity id, friendly name, area, or current state. "
            "Plurals and punctuation are ignored, so 'living room light' can match "
            "light.living_room_main_lights. Multi-word queries rank entities that match more of the words first, "
            "and still return partial matches. Active states rank ahead of off or unavailable. "
            "The words room and area are synonyms, so a person's room can match a *_area sensor. "
            "When the query is an action such as start or run, controllable entities such as script.* "
            "rank ahead of read-only entities such as button.*. Each result includes controllable, "
            "and read-only entities are marked read_only so a matching callable script can be used instead. "
            "Pass state='on' to list active lights or devices. Status and indicator LEDs are omitted from light listings. "
            "Select and input_select results include options. Returns entities hidden from Assist as well as visible ones. "
            "Use this for cameras, batteries, sensors, people, and alarm panels, or when the device "
            "is not in the preloaded controllable list."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Words to match across entity id, friendly name, area, and state.",
                },
                "domain": {"type": "string", "description": "Optional domain such as sensor, binary_sensor, person, alarm_control_panel, light, select."},
                "area": {"type": "string", "description": "Optional area name, matched as a substring."},
                "state": {"type": "string", "description": "Optional state filter, for example on, off, or Running."},
                "limit": {"type": "integer", "description": "Maximum results, 1 to 40."},
            },
        },
    },
    {
        "name": "get_entity_state",
        "description": "Read the current state of one entity id, including entities hidden from Assist.",
        "parameters": {
            "type": "object",
            "properties": {
                "entity_id": {"type": "string", "description": "Full entity id, for example binary_sensor.kitchen_leak."},
            },
            "required": ["entity_id"],
        },
    },
    {
        "name": "get_entity_history",
        "description": "Recent state changes for one entity from Home Assistant history.",
        "parameters": {
            "type": "object",
            "properties": {
                "entity_id": {"type": "string"},
                "hours": {"type": "integer", "description": "Lookback window from 1 to 168 hours. Default 12."},
            },
            "required": ["entity_id"],
        },
    },
    {
        "name": "list_areas",
        "description": "List Home Assistant area names.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "get_summary",
        "description": (
            "Household snapshot: alarm panel state, who is home, open doors and windows, "
            "active hazard sensors such as leak, smoke, and gas, and real lights that are currently on. "
            "Status and indicator LEDs are omitted."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "get_service_schema",
        "description": (
            "Read Home Assistant service descriptions and field schemas, especially for scripts. "
            "Use this before calling a parameterized script so the required fields such as message, "
            "person, or room are known. Pass domain script to list scripts, or a service name to inspect one."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "domain": {"type": "string", "description": "Service domain. Defaults to script."},
                "service": {"type": "string", "description": "Optional service or script object id."},
                "query": {"type": "string", "description": "Optional words to filter service names and descriptions."},
            },
        },
    },
    {
        "name": "call_service",
        "description": (
            "Run a safe Home Assistant service. Allowed domains are lights, switches, scenes, "
            "climate, media players, input booleans, selects, and scripts. Use an entity id from the "
            "preloaded controllable list when the request names one of those devices. "
            "For a select, pass option in service_data. For a parameterized script, call the script "
            "service with its fields in service_data, or script.turn_on with variables. "
            "Alarm disarm, alarm trigger, bypass, code clear, lock unlock, and lock open "
            "are permanently blocked."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "domain": {"type": "string"},
                "service": {"type": "string"},
                "entity_id": {"type": "string"},
                "service_data": {"type": "object"},
            },
            "required": ["domain", "service"],
        },
    },
]


def openai_tool(spec: dict) -> dict:
    return {
        "type": "function",
        "name": spec["name"],
        "description": spec["description"],
        "parameters": spec["parameters"],
    }


def gemini_tool(spec: dict) -> dict:
    return {
        "name": spec["name"],
        "description": spec["description"],
        "parameters": spec["parameters"],
    }


def compact_state(state: dict, area: str | None = None) -> dict:
    """A small state view. Tokens, pictures, and coordinates are omitted."""
    attributes = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
    entity_id = str(state.get("entity_id") or "")
    item = {
        "entity_id": state.get("entity_id"),
        "state": state.get("state"),
        "friendly_name": attributes.get("friendly_name"),
        "device_class": attributes.get("device_class"),
        "unit": attributes.get("unit_of_measurement"),
    }
    domain = entity_id.split(".", 1)[0].casefold() if "." in entity_id else ""
    if domain in _SELECT_DOMAINS:
        options = attributes.get("options")
        if isinstance(options, list):
            item["options"] = [str(option) for option in options[:40]]
    if area:
        item["area"] = area
    if state.get("last_changed"):
        item["last_changed"] = state.get("last_changed")
    return item


def _tokenize(text: str) -> list[str]:
    return [token for token in _TOKEN_RE.findall(str(text or "").casefold()) if len(token) > 1]


def _stem(token: str) -> str:
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _stem_set(tokens: list[str]) -> set[str]:
    stems = set(tokens)
    stems.update(_stem(token) for token in tokens)
    return stems


def _covers(token: str, stems: set[str]) -> bool:
    return token in stems or _stem(token) in stems


def _token_variants(token: str) -> set[str]:
    folded = str(token or "").casefold()
    variants = {folded, _stem(folded)}
    if folded in _ROOM_AREA_TOKENS or _stem(folded) in {"room", "area"}:
        variants.update(_ROOM_AREA_TOKENS)
        variants.update({"room", "area"})
    return variants


def _covers_query_token(token: str, stems: set[str]) -> bool:
    return any(_covers(variant, stems) for variant in _token_variants(token))


def _query_wants_action(query: str) -> bool:
    return bool(set(_tokenize(query)) & _ACTION_QUERY_TOKENS)


def _allowed_domain_set(allowed_domains: list[str] | tuple[str, ...] | None) -> set[str]:
    source = allowed_domains if allowed_domains is not None else DEFAULT_ALLOWED_DOMAINS
    return {str(item).strip().casefold() for item in source if str(item).strip()}


def entity_is_controllable(entity_id: str, allowed_domains: list[str] | tuple[str, ...] | None = None) -> bool:
    domain = entity_id.split(".", 1)[0].casefold() if "." in entity_id else ""
    return bool(domain) and domain in _allowed_domain_set(allowed_domains)


def _query_tokens(query: str) -> list[str]:
    return [token for token in _tokenize(query) if token not in _STOPWORDS]


def _object_id(entity_id: str) -> str:
    return entity_id.split(".", 1)[-1] if "." in entity_id else entity_id


def is_status_or_indicator_light(state: dict) -> bool:
    entity_id = str(state.get("entity_id") or "")
    if not entity_id.startswith("light."):
        return False
    if _STATUS_LED_ID.search(entity_id):
        return True
    attributes = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
    friendly = str(attributes.get("friendly_name") or "")
    return bool(_STATUS_LED_NAME.search(friendly) or _STATUS_LED_ID.search(friendly.replace(" ", "_")))


def _is_combined_light_id(entity_id: str) -> bool:
    object_id = _object_id(entity_id).casefold()
    return object_id.endswith("_combined") or "_combined_" in object_id


def combined_light_ids_to_hide(states: list[dict], area_map: dict[str, str] | None = None) -> set[str]:
    """Hide combined light groups when constituent lights are also present."""
    areas = area_map or {}
    lights = [
        state
        for state in states
        if isinstance(state, dict) and str(state.get("entity_id") or "").startswith("light.")
    ]
    real = [
        state
        for state in lights
        if not is_status_or_indicator_light(state) and not _is_combined_light_id(str(state.get("entity_id") or ""))
    ]
    hidden: set[str] = set()
    for state in lights:
        entity_id = str(state.get("entity_id") or "")
        if not _is_combined_light_id(entity_id):
            continue
        object_id = _object_id(entity_id).casefold()
        prefix = object_id.replace("_combined", "").strip("_")
        area_name = areas.get(entity_id, "")
        for other in real:
            other_id = str(other.get("entity_id") or "")
            other_object = _object_id(other_id).casefold()
            if prefix and (other_object.startswith(prefix) or prefix.startswith(other_object)):
                hidden.add(entity_id)
                break
            if area_name and areas.get(other_id) == area_name:
                hidden.add(entity_id)
                break
    return hidden


def _query_wants_leds(query: str) -> bool:
    tokens = set(_tokenize(query))
    return bool(tokens & _LED_QUERY_TOKENS)


def _query_wants_automations(query: str, domain: str) -> bool:
    if (domain or "").strip().casefold() == "automation":
        return True
    return "automation" in _tokenize(query) or "automations" in _tokenize(query)


def _activity_rank(value: str) -> int:
    folded = str(value or "").casefold()
    if folded in _UNAVAILABLE_STATES:
        return 2
    if folded in _INACTIVE_STATES:
        return 1
    return 0


def _state_matches(value: str, wanted: str) -> bool:
    if not wanted:
        return True
    return str(value or "").casefold() == wanted.casefold()


def _looks_like_light_listing(query: str, domain: str) -> bool:
    if (domain or "").strip().casefold() == "light":
        return True
    tokens = set(_tokenize(query))
    return bool(tokens & {"light", "lights", "lamp", "lamps"})


def search_states(
    states: list[dict],
    area_map: dict[str, str],
    *,
    query: str = "",
    domain: str = "",
    area: str = "",
    state: str = "",
    limit: int | None = None,
    allowed_domains: list[str] | tuple[str, ...] | None = None,
) -> list[dict]:
    """Match query words across entity id, friendly name, area, and current state.

    Word order does not matter. Underscores and punctuation split tokens, and
    a trailing plural s matches the singular form, so "living room light"
    matches light.living_room_main_lights in the Living Room area. Multi-word
    queries keep partial matches and rank fuller coverage first. Active states
    rank ahead of off or unavailable. Automations rank lower unless requested.
    """
    query_tokens = _query_tokens(query)
    domain_name = (domain or "").strip().lower()
    area_needle = (area or "").casefold().strip()
    state_filter = (state or "").strip()
    if not state_filter:
        spoken = set(_tokenize(query))
        if "on" in spoken and "off" not in spoken and _looks_like_light_listing(query, domain_name):
            state_filter = "on"
    wants_leds = _query_wants_leds(query)
    wants_automations = _query_wants_automations(query, domain_name)
    action_query = _query_wants_action(query)
    allowed = _allowed_domain_set(allowed_domains)
    hide_combined = combined_light_ids_to_hide(states, area_map)
    light_listing = _looks_like_light_listing(query, domain_name) or bool(state_filter)
    default_cap = 40 if state_filter else 15
    if limit is None or limit == "":
        cap = default_cap
    else:
        try:
            cap = int(limit)
        except (TypeError, ValueError):
            cap = default_cap
    cap = max(1, min(cap, 40))
    ranked: list[tuple] = []
    for item in states:
        if not isinstance(item, dict):
            continue
        entity_id = str(item.get("entity_id") or "")
        if not entity_id:
            continue
        entity_domain = entity_id.split(".", 1)[0].casefold() if "." in entity_id else ""
        if domain_name and not entity_id.startswith(f"{domain_name}."):
            continue
        area_name = area_map.get(entity_id, "")
        if area_needle and area_needle not in area_name.casefold():
            continue
        value = str(item.get("state") or "")
        if not _state_matches(value, state_filter):
            continue
        if entity_id in hide_combined and entity_id.casefold() not in (query or "").casefold():
            continue
        if (
            light_listing
            and not wants_leds
            and is_status_or_indicator_light(item)
            and entity_id.casefold() not in (query or "").casefold()
        ):
            continue
        attributes = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
        friendly = str(attributes.get("friendly_name") or "")
        id_stems = _stem_set(_tokenize(entity_id.replace(".", " ")))
        name_stems = _stem_set(_tokenize(friendly))
        area_stems = _stem_set(_tokenize(area_name))
        state_stems = _stem_set(_tokenize(value))
        score = 0
        matched_tokens = 0
        for token in query_tokens:
            in_name = _covers_query_token(token, name_stems)
            in_id = _covers_query_token(token, id_stems)
            in_area = _covers_query_token(token, area_stems)
            in_state = _covers_query_token(token, state_stems)
            if not (in_name or in_id or in_area or in_state):
                continue
            matched_tokens += 1
            if in_name:
                score += 6
            if in_id:
                score += 5
            if in_area:
                score += 3
            if in_state:
                score += 4
        if query_tokens and matched_tokens == 0:
            continue
        coverage = (matched_tokens / len(query_tokens)) if query_tokens else 1.0
        if not query_tokens:
            score = 1
        unavailable = value.casefold() in _UNAVAILABLE_STATES
        automation_penalty = 1 if entity_domain == "automation" and not wants_automations else 0
        controllable = entity_domain in allowed
        action_penalty = 0 if (not action_query or controllable) else 1
        compact = compact_state(item, area_name or None)
        compact["controllable"] = controllable
        if not controllable:
            compact["read_only"] = True
        ranked.append(
            (
                1 if unavailable else 0,
                0 if coverage >= 0.999 else 1,
                action_penalty,
                -coverage,
                -score,
                automation_penalty,
                _activity_rank(value),
                entity_id,
                compact,
            )
        )
    ranked.sort()
    return [row[-1] for row in ranked[:cap]]


def _clip(text: str, limit: int) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def format_controllable_context(states: list[dict], area_map: dict[str, str], settings: Settings) -> str:
    """Compact entity list for the realtime instructions.

    Only domains the caller is allowed to control are listed. Alarm panels,
    locks, and other permanently blocked entities are left out.
    """
    allowed = {str(item).strip().casefold() for item in settings.allowed_service_domains if str(item).strip()}
    blocked = list(settings.extra_blocked_entities)
    hide_combined = combined_light_ids_to_hide(states, area_map)
    rows: list[tuple] = []
    for state in states:
        if not isinstance(state, dict):
            continue
        entity_id = str(state.get("entity_id") or "")
        if "." not in entity_id:
            continue
        domain = entity_id.split(".", 1)[0].casefold()
        if domain not in allowed or hidden_from_voice_listing(entity_id, blocked):
            continue
        if entity_id in hide_combined or is_status_or_indicator_light(state):
            continue
        attributes = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
        friendly = _clip(str(attributes.get("friendly_name") or ""), 60)
        value = _clip(str(state.get("state") or ""), 24)
        area_name = area_map.get(entity_id) or ""
        unavailable = value.casefold() in _UNAVAILABLE_STATES
        assigned = 0 if area_name else 1
        if domain in _DEVICE_DOMAINS:
            kind = 0
        elif domain in _HELPER_DOMAINS:
            kind = 2
        else:
            kind = 1
        rows.append((unavailable, assigned, kind, area_name, entity_id, friendly, value))
    if not rows:
        return ""
    rows.sort(key=lambda row: (row[0], row[1], row[2], row[3].casefold(), row[4]))
    selected = rows[:_MAX_LISTED_ENTITIES]
    grouped: dict[str, list[str]] = {}
    for _unavailable, _assigned, _kind, area_name, entity_id, friendly, value in selected:
        label = f"{entity_id} ({friendly})" if friendly else entity_id
        if value:
            label = f"{label} [{value}]"
        bucket = area_name or "Unassigned"
        grouped.setdefault(bucket, []).append(label)
    named = sorted((name for name in grouped if name != "Unassigned"), key=str.casefold)
    order = named + (["Unassigned"] if "Unassigned" in grouped else [])
    lines = [_CONTEXT_HEADER]
    used = len(_CONTEXT_HEADER)
    shown = 0
    for area_name in order:
        line = f"{area_name}: " + "; ".join(grouped[area_name])
        if shown and used + len(line) + 1 > _MAX_CONTEXT_CHARS:
            break
        lines.append(line)
        used += len(line) + 1
        shown += len(grouped[area_name])
    omitted = len(rows) - shown
    if omitted > 0:
        lines.append(
            f"{omitted} more controllable entities are not listed. Use search_entities for those."
        )
    return "\n".join(lines)


def summarize(states: list[dict], area_map: dict[str, str]) -> dict:
    alarms: list[dict] = []
    presence: list[dict] = []
    openings: list[dict] = []
    hazards: list[dict] = []
    lights_on: list[dict] = []
    hide_combined = combined_light_ids_to_hide(states, area_map)
    for state in states:
        if not isinstance(state, dict):
            continue
        entity_id = str(state.get("entity_id") or "")
        if "." not in entity_id:
            continue
        domain, _object_id = entity_id.split(".", 1)
        value = state.get("state")
        attributes = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
        device_class = str(attributes.get("device_class") or "")
        area_name = area_map.get(entity_id) or None
        item = compact_state(state, area_name)
        if domain == "alarm_control_panel":
            alarms.append(item)
        elif domain in {"person", "device_tracker"}:
            presence.append(item)
        elif domain == "binary_sensor" and device_class in _OPENING_CLASSES and value == "on":
            openings.append(item)
        elif domain == "cover" and value in {"open", "opening"}:
            openings.append(item)
        elif domain == "binary_sensor" and device_class in _HAZARD_CLASSES and value == "on":
            hazards.append(item)
        elif (
            domain == "light"
            and value == "on"
            and entity_id not in hide_combined
            and not is_status_or_indicator_light(state)
        ):
            lights_on.append(item)
    lights_on.sort(key=lambda item: str(item.get("entity_id") or ""))
    return {
        "alarms": alarms[:25],
        "presence": presence[:25],
        "openings": openings[:25],
        "hazards": hazards[:25],
        "lights_on": lights_on[:40],
    }


def _compact_field(name: str, spec: dict) -> dict:
    item: dict[str, Any] = {"name": name}
    description = spec.get("description")
    if description:
        item["description"] = _clip(str(description), 160)
    if spec.get("required") is True:
        item["required"] = True
    example = spec.get("example")
    if example is not None and not isinstance(example, (dict, list)):
        item["example"] = example
    selector = spec.get("selector")
    if isinstance(selector, dict) and selector:
        item["selector"] = next(iter(selector))
    return item


def compact_service_schema(domain: str, service: str, spec: dict | None) -> dict:
    payload = spec if isinstance(spec, dict) else {}
    fields_in = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
    fields = [_compact_field(str(name), field if isinstance(field, dict) else {}) for name, field in list(fields_in.items())[:20]]
    item = {
        "domain": domain,
        "service": service,
        "name": payload.get("name") or service,
        "description": _clip(str(payload.get("description") or ""), 200),
        "fields": fields,
    }
    target = payload.get("target")
    if isinstance(target, dict) and target:
        item["target"] = True
    return item


def service_schemas(
    services: list[dict],
    *,
    domain: str = "script",
    service: str = "",
    query: str = "",
    limit: int = 40,
) -> list[dict]:
    domain_name = (domain or "script").strip().lower() or "script"
    service_name = (service or "").strip().lower()
    if "." in service_name:
        left, right = service_name.split(".", 1)
        if left == domain_name:
            service_name = right
    query_tokens = _query_tokens(query)
    found: list[dict] = []
    for block in services:
        if not isinstance(block, dict):
            continue
        if str(block.get("domain") or "").strip().lower() != domain_name:
            continue
        entries = block.get("services") if isinstance(block.get("services"), dict) else {}
        for name, spec in entries.items():
            service_id = str(name or "").strip()
            if not service_id:
                continue
            if service_name and service_id.casefold() != service_name:
                continue
            compact = compact_service_schema(domain_name, service_id, spec if isinstance(spec, dict) else {})
            haystack = " ".join(
                [
                    service_id,
                    str(compact.get("name") or ""),
                    str(compact.get("description") or ""),
                    " ".join(str(field.get("name") or "") for field in compact.get("fields") or []),
                ]
            )
            stems = _stem_set(_tokenize(haystack.replace(".", " ").replace("_", " ")))
            if query_tokens and not any(_covers(token, stems) for token in query_tokens):
                continue
            found.append(compact)
    found.sort(key=lambda item: (0 if item.get("fields") else 1, str(item.get("service") or "")))
    return found[: max(1, min(int(limit or 40), 40))]


def _history_item(entry: dict) -> dict:
    return {
        "state": entry.get("state"),
        "last_changed": entry.get("last_changed") or entry.get("last_updated"),
    }


async def cached_states(ha, *, timeout: float | None = None) -> list[dict]:
    """Full state list, reused for a few seconds inside one call."""
    cached = getattr(ha, "_voice_states", None)
    cached_at = float(getattr(ha, "_voice_states_at", 0.0))
    if isinstance(cached, list) and (time.monotonic() - cached_at) < SNAPSHOT_TTL_SECONDS:
        return cached
    if timeout is None:
        states = await ha.get_states()
    else:
        states = await ha.get_states(timeout=timeout)
    if not isinstance(states, list):
        raise HAError(502, "unexpected states payload")
    try:
        ha._voice_states = states
        ha._voice_states_at = time.monotonic()
    except Exception:
        pass
    return states


def invalidate_state_cache(ha) -> None:
    try:
        ha._voice_states_at = 0.0
    except Exception:
        pass


async def area_map_for(ha, *, timeout: float | None = None) -> dict[str, str]:
    cached = getattr(ha, "_voice_area_map", None)
    cached_at = float(getattr(ha, "_voice_area_at", 0.0))
    if isinstance(cached, dict) and (time.monotonic() - cached_at) < SNAPSHOT_TTL_SECONDS:
        return cached
    mapping: dict[str, str] = {}
    try:
        if timeout is None:
            text = await ha.render_template(AREA_TEMPLATE)
        else:
            text = await ha.render_template(AREA_TEMPLATE, timeout=timeout)
        mapping = parse_area_rows(text)
    except Exception:
        mapping = {}
    try:
        ha._voice_area_map = mapping
        ha._voice_area_at = time.monotonic()
    except Exception:
        pass
    return mapping


async def cached_services(ha, *, timeout: float | None = None) -> list[dict]:
    cached = getattr(ha, "_voice_services", None)
    cached_at = float(getattr(ha, "_voice_services_at", 0.0))
    if isinstance(cached, list) and (time.monotonic() - cached_at) < SNAPSHOT_TTL_SECONDS:
        return cached
    getter = getattr(ha, "get_services", None)
    if getter is None:
        return []
    if timeout is None:
        services = await getter()
    else:
        services = await getter(timeout=timeout)
    if not isinstance(services, list):
        raise HAError(502, "unexpected services payload")
    try:
        ha._voice_services = services
        ha._voice_services_at = time.monotonic()
    except Exception:
        pass
    return services


def _attach_script_fields(entities: list[dict], services: list[dict]) -> list[dict]:
    schemas = {
        item["service"]: item
        for item in service_schemas(services, domain="script", limit=40)
        if item.get("fields")
    }
    enriched = []
    for entity in entities:
        item = dict(entity)
        entity_id = str(item.get("entity_id") or "")
        if entity_id.startswith("script."):
            schema = schemas.get(entity_id.split(".", 1)[-1])
            if schema:
                item["description"] = schema.get("description") or item.get("description")
                item["fields"] = schema.get("fields")
        enriched.append(item)
    return enriched


def _ha_can_read(ha) -> bool:
    token = getattr(ha, "token", None)
    if token is None:
        return True
    return bool(str(token).strip())


async def build_controllable_context(ha, settings: Settings) -> str:
    states, areas = await asyncio.gather(
        cached_states(ha, timeout=PRELOAD_TIMEOUT_SECONDS),
        area_map_for(ha, timeout=PRELOAD_TIMEOUT_SECONDS),
    )
    return format_controllable_context(states, areas, settings)


async def instructions_with_entities(base: str, ha, settings: Settings) -> str:
    """Append the controllable-entity summary, or return the base prompt if HA is unreachable."""
    if not _ha_can_read(ha):
        return base
    try:
        extra = await asyncio.wait_for(
            build_controllable_context(ha, settings),
            PRELOAD_TIMEOUT_SECONDS + 1,
        )
    except Exception as exc:
        logger.warning("controllable entity preload failed: %s", type(exc).__name__)
        extra = ""
    extra = (extra or "").strip()
    if not extra:
        return base
    return f"{base.rstrip()}\n\n{extra}"


def _clamp_hours(value) -> int:
    try:
        hours = int(value)
    except (TypeError, ValueError):
        hours = 12
    return max(1, min(hours, 168))


async def execute_tool(name: str, arguments: dict | None, ha, settings: Settings) -> dict:
    args = arguments if isinstance(arguments, dict) else {}
    try:
        if name == "search_entities":
            states = await cached_states(ha)
            areas = await area_map_for(ha)
            entities = search_states(
                states,
                areas,
                query=str(args.get("query") or ""),
                domain=str(args.get("domain") or ""),
                area=str(args.get("area") or ""),
                state=str(args.get("state") or ""),
                limit=args.get("limit"),
                allowed_domains=list(settings.allowed_service_domains),
            )
            if any(str(item.get("entity_id") or "").startswith("script.") for item in entities):
                try:
                    services = await cached_services(ha)
                    entities = _attach_script_fields(entities, services)
                except Exception:
                    pass
            return {"ok": True, "count": len(entities), "entities": entities}
        if name == "get_entity_state":
            entity_id = str(args.get("entity_id") or "").strip()
            if not entity_id:
                return {"ok": False, "error": "entity_id is required"}
            state = await ha.get_state(entity_id)
            areas = await area_map_for(ha)
            return {"ok": True, "entity": compact_state(state, areas.get(entity_id))}
        if name == "get_entity_history":
            entity_id = str(args.get("entity_id") or "").strip()
            if not entity_id:
                return {"ok": False, "error": "entity_id is required"}
            hours = _clamp_hours(args.get("hours"))
            history = await ha.get_history(entity_id, hours)
            items = [_history_item(entry) for entry in history[-50:]]
            return {"ok": True, "entity_id": entity_id, "hours": hours, "changes": items}
        if name == "list_areas":
            areas = await area_map_for(ha)
            names = sorted({value for value in areas.values() if value})
            return {"ok": True, "areas": names}
        if name == "get_summary":
            states = await cached_states(ha)
            areas = await area_map_for(ha)
            return {"ok": True, "summary": summarize(states, areas)}
        if name == "get_service_schema":
            services = await cached_services(ha)
            schemas = service_schemas(
                services,
                domain=str(args.get("domain") or "script"),
                service=str(args.get("service") or ""),
                query=str(args.get("query") or ""),
            )
            return {"ok": True, "count": len(schemas), "services": schemas}
        if name == "call_service":
            service_data = args.get("service_data") if isinstance(args.get("service_data"), dict) else {}
            decision = evaluate_service_call(
                domain=str(args.get("domain") or ""),
                service=str(args.get("service") or ""),
                entity_id=args.get("entity_id"),
                service_data=service_data,
                allowed_domains=list(settings.allowed_service_domains),
                extra_blocked_services=list(settings.extra_blocked_services),
                extra_blocked_entities=list(settings.extra_blocked_entities),
            )
            if not decision.allowed:
                if decision.code == "security_blocked":
                    logger.warning("blocked service call %s entities=%s", decision.action, list(decision.entity_ids))
                return decision.as_tool_result()
            domain, service = decision.action.split(".", 1)
            payload = dict(service_data)
            if decision.entity_ids:
                payload["entity_id"] = (
                    decision.entity_ids[0] if len(decision.entity_ids) == 1 else list(decision.entity_ids)
                )
            changed = await ha.call_service(domain, service, payload)
            invalidate_state_cache(ha)
            return {
                "ok": True,
                "action": decision.action,
                "changed": [compact_state(item) for item in changed[:20]],
            }
    except HAError as exc:
        return {"ok": False, "error": exc.message, "status": exc.status}
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
    return {"ok": False, "error": f"unknown tool {name}"}
