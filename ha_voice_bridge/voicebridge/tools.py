"""Home Assistant tools exposed to the realtime voice models.

Read tools can see every entity returned by the Core REST API, including
entities hidden from Assist. Control goes through the code guardrails before
any HTTP call is made.
"""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

from voicebridge.config import Settings
from voicebridge.guardrails import evaluate_service_call
from voicebridge.ha_client import AREA_TEMPLATE, HAError, parse_area_rows

_OPENING_CLASSES = {"door", "window", "garage_door", "opening"}
_HAZARD_CLASSES = {"moisture", "smoke", "gas", "carbon_monoxide", "safety", "tamper", "problem"}

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "search_entities",
        "description": (
            "Search Home Assistant entities by name, domain, or area. "
            "Returns entities hidden from Assist as well as visible ones. "
            "Use this to find cameras, batteries, sensors, people, and alarm panels."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Match against entity id or friendly name."},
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
            "climate, media players, input booleans, and scripts. Alarm disarm, alarm trigger, "
            "bypass, code clear, lock unlock, and lock open are permanently blocked."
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


def search_states(
    states: list[dict],
    area_map: dict[str, str],
    *,
    query: str = "",
    domain: str = "",
    area: str = "",
    limit: int = 15,
) -> list[dict]:
    needle = (query or "").casefold().strip()
    domain_name = (domain or "").strip().lower()
    area_needle = (area or "").casefold().strip()
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        cap = 15
    cap = max(1, min(cap, 40))
    found: list[dict] = []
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
        if needle and needle not in entity_id.casefold() and needle not in friendly.casefold():
            continue
        found.append(compact_state(state, area_name or None))
        if len(found) >= cap:
            break
    return found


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


async def area_map_for(ha) -> dict[str, str]:
    cached = getattr(ha, "_voice_area_map", None)
    cached_at = float(getattr(ha, "_voice_area_at", 0.0))
    if isinstance(cached, dict) and (time.monotonic() - cached_at) < 60:
        return cached
    mapping: dict[str, str] = {}
    try:
        text = await ha.render_template(AREA_TEMPLATE)
        mapping = parse_area_rows(text)
    except Exception:
        mapping = {}
    try:
        ha._voice_area_map = mapping
        ha._voice_area_at = time.monotonic()
    except Exception:
        pass
    return mapping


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
            states = await ha.get_states()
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
            states = await ha.get_states()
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
