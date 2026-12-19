from __future__ import annotations

import inspect

import pytest

from voicebridge.guardrails import SECURITY_MESSAGE, evaluate_service_call


def _decision(**kwargs):
    defaults = {
        "allowed_domains": [
            "light",
            "switch",
            "scene",
            "climate",
            "media_player",
            "input_boolean",
            "select",
            "script",
        ],
        "extra_blocked_services": [],
        "extra_blocked_entities": [],
    }
    defaults.update(kwargs)
    return evaluate_service_call(**defaults)


def test_signature_has_no_permanent_override():
    names = set(inspect.signature(evaluate_service_call).parameters)
    assert "allow_alarm_disarm" not in names
    assert "override" not in names
    assert "disable_security" not in names


@pytest.mark.parametrize(
    ("domain", "service"),
    [
        ("alarm_control_panel", "alarm_disarm"),
        ("alarm_control_panel", "alarm_trigger"),
        ("alarm_control_panel", "alarm_arm_custom_bypass"),
        ("alarm_control_panel", "alarm_clear_code"),
        ("alarmo", "disarm"),
        ("Alarm_Control_Panel", "ALARM_DISARM"),
        ("script", "disarm_alarm"),
    ],
)
def test_alarm_actions_are_permanently_blocked(domain, service):
    decision = _decision(
        domain=domain,
        service=service,
        entity_id="alarm_control_panel.home",
        allowed_domains=["alarm_control_panel", "alarmo", "script", "light"],
        extra_blocked_services=["light.turn_on"],
    )
    assert decision.allowed is False
    assert decision.code == "security_blocked"
    payload = decision.as_tool_result()
    assert payload["blocked"] is True
    assert "blocked for security" in payload["message"].lower()
    assert SECURITY_MESSAGE.split(".")[0] in payload["message"]


@pytest.mark.parametrize("service", ["unlock", "open", "UNLOCK", "Open"])
def test_lock_unlock_and_open_are_permanently_blocked(service):
    decision = _decision(
        domain="lock",
        service=service,
        entity_id="lock.front_door",
        allowed_domains=["lock", "light"],
    )
    assert decision.allowed is False
    assert decision.code == "security_blocked"
    assert decision.as_tool_result()["blocked"] is True


def test_lock_lock_is_not_a_permanent_block_when_domain_is_allowed():
    decision = _decision(
        domain="lock",
        service="lock",
        entity_id="lock.front_door",
        allowed_domains=["lock"],
    )
    assert decision.allowed is True
    assert decision.code == "ok"


def test_lock_lock_is_refused_by_the_default_allowlist():
    decision = _decision(domain="lock", service="lock", entity_id="lock.front_door")
    assert decision.allowed is False
    assert decision.code == "domain_not_allowed"
    assert decision.as_tool_result()["blocked"] is False


def test_arm_home_follows_the_domain_allowlist():
    refused = _decision(domain="alarm_control_panel", service="alarm_arm_home")
    assert refused.code == "domain_not_allowed"
    allowed = _decision(
        domain="alarm_control_panel",
        service="alarm_arm_home",
        allowed_domains=["alarm_control_panel"],
    )
    assert allowed.allowed is True


def test_custom_service_and_entity_patterns():
    service_block = _decision(
        domain="cover",
        service="open_cover",
        entity_id="cover.patio",
        extra_blocked_services=["cover.open_cover"],
        allowed_domains=["cover", "light"],
    )
    assert service_block.code == "security_blocked"

    entity_block = _decision(
        domain="cover",
        service="close_cover",
        entity_id="cover.garage_door",
        extra_blocked_entities=["cover.garage*"],
        allowed_domains=["cover"],
    )
    assert entity_block.code == "security_blocked"
    assert "cover.garage_door" in entity_block.message

    kitchen = _decision(
        domain="light",
        service="turn_on",
        entity_id="light.kitchen",
        extra_blocked_services=["cover.open_cover"],
        extra_blocked_entities=["cover.garage*"],
    )
    assert kitchen.allowed is True


def test_entity_pattern_blocks_even_when_the_domain_is_safe():
    decision = _decision(
        domain="light",
        service="turn_on",
        entity_id="cover.garage_main",
        extra_blocked_entities=["cover.garage*"],
    )
    assert decision.code == "security_blocked"


def test_script_turn_on_of_a_disarm_script_is_blocked():
    blocked = _decision(domain="script", service="turn_on", entity_id="script.disarm_alarm")
    assert blocked.code == "security_blocked"
    bedtime = _decision(domain="script", service="turn_on", entity_id="script.bedtime")
    assert bedtime.allowed is True


def test_safe_domains_pass():
    cases = [
        ("light", "turn_on", "light.kitchen"),
        ("switch", "turn_off", "switch.porch"),
        ("scene", "turn_on", "scene.movie"),
        ("climate", "set_temperature", "climate.hall"),
        ("media_player", "media_play", "media_player.living_room"),
        ("input_boolean", "turn_on", "input_boolean.guest"),
        ("select", "select_option", "select.outback_climate_preset"),
        ("script", "turn_on", "script.bedtime"),
    ]
    for domain, service, entity_id in cases:
        decision = _decision(domain=domain, service=service, entity_id=entity_id)
        assert decision.allowed is True, decision


def test_dotted_action_and_nested_entity_are_normalized():
    decision = _decision(
        domain="alarm_control_panel.alarm_disarm",
        service="",
        service_data={"target": {"entity_id": ["alarm_control_panel.home"]}},
    )
    assert decision.action == "alarm_control_panel.alarm_disarm"
    assert decision.code == "security_blocked"


def test_case_insensitive_extra_pattern():
    decision = _decision(
        domain="Cover",
        service="Open_Cover",
        extra_blocked_services=["COVER.OPEN_COVER"],
        allowed_domains=["cover"],
    )
    assert decision.code == "security_blocked"


def test_safe_select_option_is_allowed():
    decision = _decision(
        domain="select",
        service="select_option",
        entity_id="select.outback_climate_preset",
        service_data={"option": "Full Heat"},
    )
    assert decision.allowed is True
    assert decision.code == "ok"


def test_security_select_and_disarm_option_are_blocked():
    alarm_mode = _decision(
        domain="select",
        service="select_option",
        entity_id="select.alarm_mode",
        service_data={"option": "Armed Away"},
    )
    assert alarm_mode.code == "security_blocked"
    garage = _decision(
        domain="select",
        service="select_option",
        entity_id="select.garage_door_mode",
        service_data={"option": "Open"},
    )
    assert garage.code == "security_blocked"
    disarm_option = _decision(
        domain="select",
        service="select_option",
        entity_id="select.house_mode",
        service_data={"option": "Disarmed"},
    )
    assert disarm_option.code == "security_blocked"


def test_script_call_checks_entity_ids_inside_service_data():
    blocked = _decision(
        domain="script",
        service="announce_to_person",
        service_data={"message": "Hello", "target": "lock.front_door"},
    )
    assert blocked.code == "security_blocked"
    implied = _decision(domain="script", service="unlock_door")
    assert implied.code == "security_blocked"
    allowed = _decision(
        domain="script",
        service="announce_to_person",
        service_data={"message": "Dinner is ready", "person": "person.sam", "room": "kitchen"},
    )
    assert allowed.allowed is True
    assert allowed.entity_ids == ()
