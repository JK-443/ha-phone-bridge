from __future__ import annotations

import json

import pytest

from voicebridge.config import Settings
from voicebridge.ha_client import HAError
from voicebridge.tools import compact_state, execute_tool, search_states, summarize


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

    async def get_states(self):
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

    async def render_template(self, template):
        assert "areas()" in template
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
