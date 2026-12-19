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


def _outback_and_light_states():
    states = [
        {
            "entity_id": "input_select.outback_engine_status",
            "state": "Running",
            "attributes": {
                "friendly_name": "Outback Engine Status",
                "options": ["Off", "Running", "Warming Up"],
            },
        },
        {
            "entity_id": "sensor.outback_status",
            "state": "Warming Up",
            "attributes": {"friendly_name": "Outback Status"},
        },
        {
            "entity_id": "binary_sensor.outback_ignition",
            "state": "off",
            "attributes": {"friendly_name": "Outback Ignition"},
        },
        {
            "entity_id": "sensor.outback_running_cost_total",
            "state": "12.4",
            "attributes": {"friendly_name": "Outback Running Cost Total"},
        },
        {
            "entity_id": "select.outback_climate_preset",
            "state": "Auto",
            "attributes": {
                "friendly_name": "Outback Climate Preset",
                "options": ["Auto", "Full Cool", "Full Heat", "Warm Up", "Cool Down"],
            },
        },
        {
            "entity_id": "light.kitchen_main_lights_2",
            "state": "on",
            "attributes": {"friendly_name": "Kitchen Main Lights"},
        },
        {
            "entity_id": "light.backyard_status_led",
            "state": "on",
            "attributes": {"friendly_name": "Backyard Status LED"},
        },
        {
            "entity_id": "light.basement_game_area_sechub_status_led",
            "state": "on",
            "attributes": {"friendly_name": "Basement Game Area Sechub Status LED"},
        },
        {
            "entity_id": "light.living_room_combined",
            "state": "on",
            "attributes": {"friendly_name": "Living Room Combined"},
        },
        {
            "entity_id": "light.living_room_main_lights",
            "state": "off",
            "attributes": {"friendly_name": "Living Room Main Lights"},
        },
    ]
    for index in range(20):
        states.append(
            {
                "entity_id": f"automation.outback_helper_{index:02d}",
                "state": "on",
                "attributes": {"friendly_name": f"Outback Helper {index:02d}"},
            }
        )
        states.append(
            {
                "entity_id": f"light.aaa_room_{index:02d}",
                "state": "off",
                "attributes": {"friendly_name": f"AAA Room {index:02d}"},
            }
        )
    areas = {
        "light.kitchen_main_lights_2": "Kitchen",
        "light.living_room_combined": "Living Room",
        "light.living_room_main_lights": "Living Room",
    }
    return states, areas


def test_outback_running_partial_search_ranks_running_state():
    states, areas = _outback_and_light_states()
    found = search_states(states, areas, query="outback running")
    ids = [item["entity_id"] for item in found]
    assert "input_select.outback_engine_status" in ids
    assert "sensor.outback_running_cost_total" in ids
    assert ids.index("input_select.outback_engine_status") < ids.index("automation.outback_helper_00")
    assert found[0]["entity_id"] in {
        "input_select.outback_engine_status",
        "sensor.outback_running_cost_total",
    }
    engine = next(item for item in found if item["entity_id"] == "input_select.outback_engine_status")
    assert engine["options"] == ["Off", "Running", "Warming Up"]
    preset = search_states(states, areas, query="outback climate preset")
    assert preset[0]["entity_id"] == "select.outback_climate_preset"
    assert "Warm Up" in preset[0]["options"]
    outback_only = search_states(states, areas, query="outback")
    assert outback_only[0]["entity_id"].startswith(("input_select.", "sensor.", "select.", "binary_sensor."))
    assert not outback_only[0]["entity_id"].startswith("automation.")


def test_lights_on_search_ranks_active_real_lights_and_filters_state():
    states, areas = _outback_and_light_states()
    ranked = search_states(states, areas, query="lights on", domain="light")
    ids = [item["entity_id"] for item in ranked]
    assert "light.kitchen_main_lights_2" in ids
    assert "light.backyard_status_led" not in ids
    assert "light.basement_game_area_sechub_status_led" not in ids
    assert "light.living_room_combined" not in ids
    filtered = search_states(states, areas, query="lights", domain="light", state="on")
    filtered_ids = [item["entity_id"] for item in filtered]
    assert filtered_ids == ["light.kitchen_main_lights_2"]
    explicit_led = search_states(states, areas, query="status led", domain="light")
    assert any(item["entity_id"] == "light.backyard_status_led" for item in explicit_led)


def test_summary_includes_real_lights_on_and_skips_status_leds():
    states, areas = _outback_and_light_states()
    summary = summarize(states, areas)
    ids = [item["entity_id"] for item in summary["lights_on"]]
    assert "light.kitchen_main_lights_2" in ids
    assert "light.backyard_status_led" not in ids
    assert "light.living_room_combined" not in ids


def test_startup_context_lists_room_devices_before_unassigned_helpers():
    states = [
        {
            "entity_id": "light.kitchen_main_lights_2",
            "state": "on",
            "attributes": {"friendly_name": "Kitchen Main Lights"},
        },
        {
            "entity_id": "light.backyard_status_led",
            "state": "on",
            "attributes": {"friendly_name": "Backyard Status LED"},
        },
        {
            "entity_id": "select.outback_climate_preset",
            "state": "Auto",
            "attributes": {"friendly_name": "Outback Climate Preset", "options": ["Auto", "Warm Up"]},
        },
    ]
    for index in range(90):
        states.append(
            {
                "entity_id": f"input_boolean.helper_{index:02d}",
                "state": "off",
                "attributes": {"friendly_name": f"Helper {index:02d}"},
            }
        )
        states.append(
            {
                "entity_id": f"script.helper_{index:02d}",
                "state": "off",
                "attributes": {"friendly_name": f"Script Helper {index:02d}"},
            }
        )
    areas = {"light.kitchen_main_lights_2": "Kitchen"}
    text = format_controllable_context(states, areas, _settings())
    assert "Kitchen: light.kitchen_main_lights_2 (Kitchen Main Lights) [on]" in text
    assert "backyard_status_led" not in text
    kitchen_at = text.index("Kitchen:")
    unassigned_at = text.index("Unassigned:")
    assert kitchen_at < unassigned_at
    assert "select.outback_climate_preset" in text


@pytest.mark.asyncio
async def test_select_options_and_safe_select_control():
    ha = FakeHA()
    ha.states.append(
        {
            "entity_id": "select.outback_climate_preset",
            "state": "Auto",
            "attributes": {
                "friendly_name": "Outback Climate Preset",
                "options": ["Auto", "Full Cool", "Full Heat", "Warm Up", "Cool Down"],
            },
        }
    )
    settings = _settings()
    found = await execute_tool("search_entities", {"query": "outback climate preset"}, ha, settings)
    assert found["entities"][0]["options"][0] == "Auto"
    state = await execute_tool(
        "get_entity_state",
        {"entity_id": "select.outback_climate_preset"},
        ha,
        settings,
    )
    assert "Warm Up" in state["entity"]["options"]
    allowed = await execute_tool(
        "call_service",
        {
            "domain": "select",
            "service": "select_option",
            "entity_id": "select.outback_climate_preset",
            "service_data": {"option": "Full Heat"},
        },
        ha,
        settings,
    )
    assert allowed["ok"] is True
    assert ha.service_calls[-1][0] == "select"
    blocked = await execute_tool(
        "call_service",
        {
            "domain": "select",
            "service": "select_option",
            "entity_id": "select.alarm_mode",
            "service_data": {"option": "Disarmed"},
        },
        ha,
        settings,
    )
    assert blocked["blocked"] is True
    lock = await execute_tool(
        "call_service",
        {"domain": "lock", "service": "unlock", "entity_id": "lock.front_door"},
        ha,
        settings,
    )
    assert lock["blocked"] is True


@pytest.mark.asyncio
async def test_script_schema_discovery_and_parameterized_call():
    ha = FakeHA()
    ha.states.append(
        {
            "entity_id": "script.announce_to_person",
            "state": "off",
            "attributes": {"friendly_name": "Announce to Person"},
        }
    )

    async def get_services(timeout=None):
        return [
            {
                "domain": "script",
                "services": {
                    "announce_to_person": {
                        "name": "Announce to Person",
                        "description": "Speak a message in the person's current room if they are home.",
                        "fields": {
                            "message": {
                                "description": "What to say",
                                "required": True,
                                "example": "Dinner is ready",
                                "selector": {"text": {}},
                            },
                            "person": {"description": "Person entity", "selector": {"entity": {}}},
                            "room": {"description": "Optional room override", "selector": {"text": {}}},
                        },
                    },
                    "turn_on": {"name": "Turn on", "fields": {}},
                },
            }
        ]

    ha.get_services = get_services
    settings = _settings()
    schema = await execute_tool(
        "get_service_schema",
        {"domain": "script", "service": "announce_to_person"},
        ha,
        settings,
    )
    assert schema["ok"] is True
    assert schema["services"][0]["service"] == "announce_to_person"
    field_names = [field["name"] for field in schema["services"][0]["fields"]]
    assert field_names == ["message", "person", "room"]
    searched = await execute_tool("search_entities", {"query": "announce person", "domain": "script"}, ha, settings)
    assert searched["entities"][0]["fields"][0]["name"] == "message"
    called = await execute_tool(
        "call_service",
        {
            "domain": "script",
            "service": "announce_to_person",
            "service_data": {"message": "Dinner is ready", "person": "person.sam"},
        },
        ha,
        settings,
    )
    assert called["ok"] is True
    assert ha.service_calls[-1] == (
        "script",
        "announce_to_person",
        {"message": "Dinner is ready", "person": "person.sam"},
    )
    blocked = await execute_tool(
        "call_service",
        {
            "domain": "script",
            "service": "announce_to_person",
            "service_data": {"message": "Unlock", "target": "lock.front_door"},
        },
        ha,
        settings,
    )
    assert blocked["blocked"] is True
    assert ha.service_calls[-1][1] == "announce_to_person"


def test_action_search_ranks_script_ahead_of_read_only_button():
    states = [
        {
            "entity_id": "button.outback_start",
            "state": "2026-12-01T08:00:00+00:00",
            "attributes": {"friendly_name": "Outback Start"},
        },
        {
            "entity_id": "script.start_outback",
            "state": "off",
            "attributes": {"friendly_name": "Start Outback"},
        },
        {
            "entity_id": "sensor.outback_status",
            "state": "Off",
            "attributes": {"friendly_name": "Outback Status"},
        },
    ]
    found = search_states(states, {}, query="start outback")
    ids = [item["entity_id"] for item in found]
    assert "script.start_outback" in ids
    assert "button.outback_start" in ids
    assert ids.index("script.start_outback") < ids.index("button.outback_start")
    script = next(item for item in found if item["entity_id"] == "script.start_outback")
    button = next(item for item in found if item["entity_id"] == "button.outback_start")
    assert script["controllable"] is True
    assert "read_only" not in script
    assert button["controllable"] is False
    assert button["read_only"] is True


def test_room_query_matches_area_sensor():
    states = [
        {
            "entity_id": "sensor.alex_iphone_area",
            "state": "Living Room",
            "attributes": {"friendly_name": "Alex iPhone Area"},
        },
        {
            "entity_id": "input_text.alex_room_smoothed",
            "state": "Living Room",
            "attributes": {"friendly_name": "Alex Room Smoothed"},
        },
        {
            "entity_id": "sensor.alex_battery",
            "state": "80",
            "attributes": {"friendly_name": "Alex Battery"},
        },
    ]
    found = search_states(states, {}, query="alex room")
    ids = [item["entity_id"] for item in found]
    assert "sensor.alex_iphone_area" in ids
    assert "input_text.alex_room_smoothed" in ids
    area_only = search_states(states, {}, query="alex area")
    area_ids = [item["entity_id"] for item in area_only]
    assert "sensor.alex_iphone_area" in area_ids
    assert "input_text.alex_room_smoothed" in area_ids
