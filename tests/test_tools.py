from __future__ import annotations

import json

import pytest

from voicebridge.config import Settings
from voicebridge.ha_client import HAError
from voicebridge.tools import (
    SNAPSHOT_TTL_SECONDS,
    compact_state,
    execute_tool,
    format_controllable_context,
    instructions_with_entities,
    search_states,
    summarize,
)


class FakeHA:
    def __init__(self):
        self.service_calls = []
        self.states = [
            {
                "entity_id": "alarm_control_panel.home",
                "state": "armed_away",
                "attributes": {"friendly_name": "Alarmo"},
            },
            {
                "entity_id": "person.sam",
                "state": "home",
                "attributes": {"friendly_name": "Sam"},
            },
            {
                "entity_id": "binary_sensor.front_door",
                "state": "on",
                "attributes": {"friendly_name": "Front door", "device_class": "door"},
            },
            {
                "entity_id": "binary_sensor.kitchen_leak",
                "state": "on",
                "attributes": {"friendly_name": "Kitchen leak", "device_class": "moisture"},
            },
            {
                "entity_id": "sensor.camera_battery",
                "state": "18",
                "attributes": {"friendly_name": "Driveway camera battery", "unit_of_measurement": "%", "device_class": "battery"},
            },
            {
                "entity_id": "camera.front",
                "state": "idle",
                "attributes": {"friendly_name": "Front", "access_token": "secret-token", "entity_picture": "/api/camera"},
            },
        ]
        self.history = [
            {"state": "armed_home", "last_changed": "2026-12-18T01:00:00Z"},
            {"state": "armed_away", "last_changed": "2026-12-18T02:00:00Z"},
        ]
        self.template = "Kitchen||light.kitchen\nHall||binary_sensor.front_door"
        self.state_reads = 0
        self.template_reads = 0

    async def get_states(self, timeout=None):
        self.state_reads += 1
        return self.states

    async def get_state(self, entity_id):
        for state in self.states:
            if state["entity_id"] == entity_id:
                return state
        raise HAError(404, "missing")

    async def get_history(self, entity_id, hours):
        assert entity_id == "alarm_control_panel.home"
        assert hours == 6
        return self.history

    async def render_template(self, template, timeout=None):
        assert "areas()" in template
        self.template_reads += 1
        return self.template

    async def call_service(self, domain, service, data):
        self.service_calls.append((domain, service, data))
        return [{"entity_id": data.get("entity_id"), "state": "on", "attributes": {"friendly_name": "Kitchen"}}]


def _settings(**updates) -> Settings:
    values = dict(data_dir="/tmp", allowed_service_domains=["light", "switch", "scene", "climate", "media_player", "input_boolean", "script"])
    values.update(updates)
    return Settings(**values)


def test_compact_state_drops_camera_tokens():
    rendered = json.dumps(compact_state(FakeHA().states[-1]))
    assert "secret-token" not in rendered
    assert "access_token" not in rendered


@pytest.mark.asyncio
async def test_search_reads_entities_hidden_from_assist_and_filters():
    ha = FakeHA()
    result = await execute_tool(
        "search_entities",
        {"query": "battery", "domain": "sensor"},
        ha,
        _settings(),
    )
    assert result["ok"] is True
    assert result["entities"][0]["entity_id"] == "sensor.camera_battery"
    assert result["entities"][0]["state"] == "18"
    by_area = search_states(ha.states, {"binary_sensor.front_door": "Hall"}, area="hall")
    assert [item["entity_id"] for item in by_area] == ["binary_sensor.front_door"]


@pytest.mark.asyncio
async def test_summary_history_and_areas():
    ha = FakeHA()
    summary = await execute_tool("get_summary", {}, ha, _settings())
    assert summary["summary"]["alarms"][0]["state"] == "armed_away"
    assert summary["summary"]["presence"][0]["entity_id"] == "person.sam"
    assert summary["summary"]["openings"][0]["entity_id"] == "binary_sensor.front_door"
    assert summary["summary"]["hazards"][0]["entity_id"] == "binary_sensor.kitchen_leak"
    history = await execute_tool(
        "get_entity_history",
        {"entity_id": "alarm_control_panel.home", "hours": 6},
        ha,
        _settings(),
    )
    assert history["changes"][-1]["state"] == "armed_away"
    areas = await execute_tool("list_areas", {}, ha, _settings())
    assert areas["areas"] == ["Hall", "Kitchen"]
    direct = summarize(ha.states, {})
    assert direct["alarms"]


@pytest.mark.asyncio
async def test_call_service_blocks_before_any_home_assistant_request():
    ha = FakeHA()
    settings = _settings(
        extra_blocked_services=["cover.open_cover"],
        extra_blocked_entities=["cover.garage*"],
        allowed_service_domains=["light", "cover", "lock", "alarm_control_panel", "script"],
    )
    blocked_cases = [
        {"domain": "alarm_control_panel", "service": "alarm_disarm", "entity_id": "alarm_control_panel.home"},
        {"domain": "lock", "service": "unlock", "entity_id": "lock.front_door"},
        {"domain": "lock", "service": "open", "entity_id": "lock.front_door"},
        {"domain": "cover", "service": "open_cover", "entity_id": "cover.patio"},
        {"domain": "cover", "service": "close_cover", "entity_id": "cover.garage_door"},
        {"domain": "script", "service": "turn_on", "entity_id": "script.disarm_alarm"},
    ]
    for arguments in blocked_cases:
        result = await execute_tool("call_service", arguments, ha, settings)
        assert result["blocked"] is True, arguments
        assert "blocked for security" in result["message"].lower()
    assert ha.service_calls == []

    allowed = await execute_tool(
        "call_service",
        {"domain": "light", "service": "turn_on", "entity_id": "light.kitchen", "service_data": {"brightness": 40}},
        ha,
        settings,
    )
    assert allowed["ok"] is True
    assert ha.service_calls == [("light", "turn_on", {"brightness": 40, "entity_id": "light.kitchen"})]


def _living_room_states():
    states = [
        {
            "entity_id": "light.living_room_main_lights",
            "state": "on",
            "attributes": {"friendly_name": "Living Room Main Lights"},
        },
        {
            "entity_id": "light.living_room_accent",
            "state": "unavailable",
            "attributes": {"friendly_name": "Living Room Accent"},
        },
        {
            "entity_id": "switch.kitchen",
            "state": "off",
            "attributes": {"friendly_name": "Kitchen switch"},
        },
        {
            "entity_id": "light.main_lights",
            "state": "on",
            "attributes": {"friendly_name": "Main Lights"},
        },
    ]
    areas = {
        "light.living_room_main_lights": "Living Room",
        "light.living_room_accent": "Living Room",
        "light.main_lights": "Living Room",
        "switch.kitchen": "Kitchen",
    }
    return states, areas


def test_word_search_finds_living_room_main_lights():
    states, areas = _living_room_states()
    found = search_states(states, areas, query="living room light")
    ids = [item["entity_id"] for item in found]
    assert ids[0] == "light.living_room_main_lights"
    assert "light.living_room_accent" in ids
    assert ids.index("light.living_room_main_lights") < ids.index("light.living_room_accent")
    assert "switch.kitchen" not in ids
    assert found[0]["area"] == "Living Room"
    assert found[0]["friendly_name"] == "Living Room Main Lights"

    by_domain = search_states(states, areas, query="living room light", domain="light")
    assert by_domain[0]["entity_id"] == "light.living_room_main_lights"
    assert all(item["entity_id"].startswith("light.") for item in by_domain)

    punctuated = search_states(states, areas, query="Living-room lights!")
    assert punctuated[0]["entity_id"] == "light.living_room_main_lights"
    spoken = search_states(states, areas, query="turn off the living room lights")
    assert spoken[0]["entity_id"] == "light.living_room_main_lights"


def test_controllable_context_lists_lights_and_hides_blocked_entities():
    states = [
        {
            "entity_id": "light.living_room_main_lights",
            "state": "on",
            "attributes": {"friendly_name": "Living Room Main Lights"},
        },
        {"entity_id": "switch.porch", "state": "off", "attributes": {"friendly_name": "Porch"}},
        {"entity_id": "lock.front_door", "state": "locked", "attributes": {"friendly_name": "Front Door"}},
        {
            "entity_id": "alarm_control_panel.home",
            "state": "armed_away",
            "attributes": {"friendly_name": "Alarm"},
        },
        {"entity_id": "script.disarm_alarm", "state": "off", "attributes": {"friendly_name": "Disarm Alarm"}},
        {"entity_id": "script.good_night", "state": "off", "attributes": {"friendly_name": "Good Night"}},
        {"entity_id": "cover.garage_door", "state": "closed", "attributes": {"friendly_name": "Garage"}},
        {"entity_id": "sensor.temp", "state": "21", "attributes": {"friendly_name": "Temperature"}},
    ]
    areas = {"light.living_room_main_lights": "Living Room", "lock.front_door": "Hall"}
    settings = _settings(
        allowed_service_domains=["light", "switch", "script", "lock", "alarm_control_panel", "cover"],
        extra_blocked_entities=["cover.garage*"],
    )
    text = format_controllable_context(states, areas, settings)
    assert "Living Room: light.living_room_main_lights (Living Room Main Lights) [on]" in text
    assert "script.good_night (Good Night) [off]" in text
    assert "switch.porch" in text
    assert "lock.front_door" not in text
    assert "alarm_control_panel" not in text
    assert "disarm" not in text.casefold()
    assert "garage" not in text.casefold()
    assert "sensor.temp" not in text
    assert "call_service" in text


@pytest.mark.asyncio
async def test_entity_snapshot_is_cached_and_injected_into_instructions():
    ha = FakeHA()
    ha.states.append(
        {
            "entity_id": "light.living_room_main_lights",
            "state": "on",
            "attributes": {"friendly_name": "Living Room Main Lights"},
        }
    )
    ha.template += "\nLiving Room||light.living_room_main_lights"
    settings = _settings()
    text = await instructions_with_entities("BASE", ha, settings)
    assert text.startswith("BASE\n")
    assert "light.living_room_main_lights" in text
    assert "Living Room Main Lights" in text
    assert ha.state_reads == 1
    assert ha.template_reads == 1
    again = await instructions_with_entities("BASE", ha, settings)
    assert "light.living_room_main_lights" in again
    assert ha.state_reads == 1
    assert ha.template_reads == 1

    await execute_tool("search_entities", {"query": "living room light"}, ha, settings)
    assert ha.state_reads == 1
    found = await execute_tool("search_entities", {"query": "living room light", "domain": "light"}, ha, settings)
    assert found["entities"][0]["entity_id"] == "light.living_room_main_lights"
    assert ha.state_reads == 1

    await execute_tool(
        "call_service",
        {"domain": "light", "service": "turn_off", "entity_id": "light.living_room_main_lights"},
        ha,
        settings,
    )
    await execute_tool("search_entities", {"query": "living room light"}, ha, settings)
    assert ha.state_reads == 2

    ha._voice_states_at -= SNAPSHOT_TTL_SECONDS + 1
    ha._voice_area_at -= SNAPSHOT_TTL_SECONDS + 1
    await execute_tool("list_areas", {}, ha, settings)
    assert ha.template_reads == 2

    class EmptyToken:
        token = ""

        async def get_states(self, timeout=None):
            raise AssertionError("should not fetch without a token")

        async def render_template(self, template, timeout=None):
            raise AssertionError("should not fetch without a token")

    assert await instructions_with_entities("BASE", EmptyToken(), settings) == "BASE"

    class Broken:
        async def get_states(self, timeout=None):
            raise RuntimeError("down")

        async def render_template(self, template, timeout=None):
            raise RuntimeError("down")

    assert await instructions_with_entities("BASE", Broken(), settings) == "BASE"
