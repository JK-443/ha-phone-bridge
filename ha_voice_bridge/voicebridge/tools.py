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
from voicebridge.guardrails import evaluate_service_call, hidden_from_voice_listing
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
_CONTEXT_HEADER = (
    "Controllable entities loaded for this call, grouped by area. "
    "When the caller names one, call call_service immediately with its domain, service, and entity_id. "
    "Do not call search_entities first for a device listed here. "
    "Lights and switches use turn_on or turn_off. States can be a few seconds old."
)

_OPENING_CLASSES = {"door", "window", "garage_door", "opening"}
_HAZARD_CLASSES = {"moisture", "smoke", "gas", "carbon_monoxide", "safety", "tamper", "problem"}

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "search_entities",
        "description": (
            "Search Home Assistant entities by words in the entity id, friendly name, or area. "
            "Plurals and punctuation are ignored, so 'living room light' can match "
            "light.living_room_main_lights. Returns entities hidden from Assist as well as visible ones. "
            "Use this for cameras, batteries, sensors, people, and alarm panels, or when the device "
            "is not in the preloaded controllable list."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Words to match across entity id, friendly name, and area.",
                },
                "domain": {"type": "string", "description": "Optional domain such as sensor, binary_sensor, person, alarm_control_panel."},
                "area": {"type": "string", "description": "Optional area name, matched as a substring."},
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
            "and active hazard sensors such as leak, smoke, and gas."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "call_service",
        "description": (
            "Run a safe Home Assistant service. Allowed domains are lights, switches, scenes, "
            "climate, media players, input booleans, and scripts. Use an entity id from the "
            "preloaded controllable list when the request names one of those devices. "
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
    item = {
        "entity_id": state.get("entity_id"),
        "state": state.get("state"),
        "friendly_name": attributes.get("friendly_name"),
        "device_class": attributes.get("device_class"),
        "unit": attributes.get("unit_of_measurement"),
    }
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


def _query_tokens(query: str) -> list[str]:
    return [token for token in _tokenize(query) if token not in _STOPWORDS]


def search_states(
    states: list[dict],
    area_map: dict[str, str],
    *,
    query: str = "",
    domain: str = "",
    area: str = "",
    limit: int = 15,
) -> list[dict]:
    """Match query words across entity id, friendly name, and area.

    Word order does not matter. Underscores and punctuation split tokens, and
    a trailing plural s matches the singular form, so "living room light"
    matches light.living_room_main_lights in the Living Room area. Unavailable
    entities stay in the results but never rank above an on/off match.
    """
    query_tokens = _query_tokens(query)
    domain_name = (domain or "").strip().lower()
    area_needle = (area or "").casefold().strip()
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        cap = 15
    cap = max(1, min(cap, 40))
    ranked: list[tuple] = []
    for state in states:
        if not isinstance(state, dict):
            continue
        entity_id = str(state.get("entity_id") or "")
        if not entity_id:
            continue
        if domain_name and not entity_id.startswith(f"{domain_name}."):
            continue
        area_name = area_map.get(entity_id, "")
        if area_needle and area_needle not in area_name.casefold():
            continue
        attributes = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
        friendly = str(attributes.get("friendly_name") or "")
        id_stems = _stem_set(_tokenize(entity_id.replace(".", " ")))
        name_stems = _stem_set(_tokenize(friendly))
        area_stems = _stem_set(_tokenize(area_name))
        score = 0
        matched = True
        for token in query_tokens:
            in_name = _covers(token, name_stems)
            in_id = _covers(token, id_stems)
            in_area = _covers(token, area_stems)
            if not (in_name or in_id or in_area):
                matched = False
                break
            if in_name:
                score += 6
            if in_id:
                score += 5
            if in_area:
                score += 3
        if query_tokens and not matched:
            continue
        if not query_tokens:
            score = 1
        value = str(state.get("state") or "").casefold()
        unavailable = value in _UNAVAILABLE_STATES
        if not unavailable and value in {"on", "off"}:
            score += 4
        ranked.append((1 if unavailable else 0, -score, entity_id, compact_state(state, area_name or None)))
    ranked.sort()
    return [item[-1] for item in ranked[:cap]]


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
    rows: list[tuple[bool, str, str, str, str]] = []
    for state in states:
        if not isinstance(state, dict):
            continue
        entity_id = str(state.get("entity_id") or "")
        if "." not in entity_id:
            continue
        domain = entity_id.split(".", 1)[0].casefold()
        if domain not in allowed or hidden_from_voice_listing(entity_id, blocked):
            continue
        attributes = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
        friendly = _clip(str(attributes.get("friendly_name") or ""), 60)
        value = _clip(str(state.get("state") or ""), 24)
        area_name = area_map.get(entity_id) or ""
        unavailable = value.casefold() in _UNAVAILABLE_STATES
        rows.append((unavailable, area_name, entity_id, friendly, value))
    if not rows:
        return ""
    rows.sort(key=lambda row: (row[0], row[1].casefold(), row[2]))
    selected = rows[:_MAX_LISTED_ENTITIES]
    grouped: dict[str, list[str]] = {}
    order: list[str] = []
    for _unavailable, area_name, entity_id, friendly, value in sorted(
        selected, key=lambda row: (row[1].casefold(), row[2])
    ):
        label = f"{entity_id} ({friendly})" if friendly else entity_id
        if value:
            label = f"{label} [{value}]"
        bucket = area_name or "Unassigned"
        if bucket not in grouped:
            order.append(bucket)
            grouped[bucket] = []
        grouped[bucket].append(label)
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
    return {
        "alarms": alarms[:25],
        "presence": presence[:25],
        "openings": openings[:25],
        "hazards": hazards[:25],
    }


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
                limit=args.get("limit") or 15,
            )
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
