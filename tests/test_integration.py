"""Integration tests running inside Home Assistant."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.blind_control.const import COMMAND_GRACE, DEFAULTS, DOMAIN
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Context, CoreState, HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.json import json_bytes
from homeassistant.util import dt as dt_util

COVER = "cover.living_room"
FEATURES = 15  # open | close | set_position | stop


def _options(**kw):
    return {**DEFAULTS, "covers": [COVER], **kw}


@pytest.fixture
async def setup(hass: HomeAssistant, freezer: FrozenDateTimeFactory):
    """Set up HA at local noon with one cover."""
    await hass.config.async_set_time_zone("America/Chicago")
    hass.config.latitude, hass.config.longitude = 41.88, -87.63
    freezer.move_to("2026-06-17 12:00:00-05:00")
    hass.states.async_set(COVER, "open", {"current_position": 100, "supported_features": FEATURES})
    calls: list[ServiceCall] = []

    async def set_position(call: ServiceCall) -> None:
        """Record the call and move the fake cover, like a real device would."""
        calls.append(call)
        hass.states.async_set(
            COVER,
            "open" if call.data["position"] else "closed",
            {"current_position": call.data["position"], "supported_features": FEATURES},
            context=call.context,
        )

    hass.services.async_register("cover", "set_cover_position", set_position)

    async def _setup(options=None, subentries=()):
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="Living room",
            options=options or _options(),
            subentries_data=list(subentries),
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry

    return _setup, calls


def rule(name, position, *, start=None, end=None, **kw) -> ConfigSubentryData:
    return ConfigSubentryData(
        subentry_type="rule",
        title=name,
        unique_id=None,
        data={
            "name": name,
            "action": "position",
            "position": position,
            "start": start or {"kind": "none"},
            "end": end or {"kind": "none"},
            "weekdays": [],
            "order": 10,
            "priority": 0,
            "reset_override": False,
            **kw,
        },
    )


async def test_config_flow(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Office", "covers": [COVER]}
    )
    assert result["step_id"] == "settings"
    sections = {
        "positions": {
            "default_position": 100,
            "min_position": 0,
            "max_position": 100,
            "min_delta": 5,
        },
        "sun": {
            "sun_mode": "maximize",
            "sun_position": 0,
            "azimuth": 200,
            "azimuth_left": 70,
            "azimuth_right": 70,
            "min_elevation": 5,
            "max_elevation": 90,
        },
        "window": {"window_top": 2.2, "window_bottom": 0.4, "floor_length": 0.8},
        "override": {
            "detect_manual": True,
            "override_duration": 60,
            "manual_priority": 1,
            "tolerance": 3,
            "update_interval": 5,
        },
    }
    result = await hass.config_entries.flow.async_configure(result["flow_id"], sections)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Office"
    assert result["options"]["sun_mode"] == "maximize"
    assert result["options"]["covers"] == [COVER]
    assert result["options"]["floor_length"] == 0.8


async def test_rule_subentry_flow(hass: HomeAssistant, setup) -> None:
    do_setup, _ = setup
    entry = await do_setup()
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "rule"), context={"source": "user"}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Afternoon",
            "action": "position",
            "position": 30,
            "start": {"kind": "time", "time": "11:00:00", "offset": 0},
            "end": {"kind": "sunset", "offset": -30},
            "conditions": [
                {"condition": "state", "entity_id": "input_boolean.home", "state": "on"}
            ],
            "order": 10,
            "priority": 0,
            "reset_override": False,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()  # entry reloads
    status = hass.states.get("sensor.living_room_status")
    rules = status.attributes["rules"]
    assert rules[0]["name"] == "Afternoon"
    assert rules[0]["detail"] == "conditions not met"
    hass.states.async_set("input_boolean.home", "on")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_status").state == "rule"
    assert hass.states.get("sensor.living_room_target_position").state == "30"


async def test_rule_moves_cover_and_reports(hass: HomeAssistant, setup) -> None:
    do_setup, calls = setup
    await do_setup(
        subentries=[
            rule(
                "Midday",
                40,
                start={"kind": "time", "time": "11:00:00"},
                end={"kind": "time", "time": "15:00:00"},
            )
        ]
    )
    assert len(calls) == 1
    assert calls[0].data == {"entity_id": COVER, "position": 40}
    status = hass.states.get("sensor.living_room_status")
    assert status.state == "rule"
    assert "Midday" in hass.states.get("sensor.living_room_reason").state
    nxt = hass.states.get("sensor.living_room_next_action")
    assert dt_util.parse_datetime(nxt.state) == dt_util.parse_datetime("2026-06-17T15:00:00-05:00")
    assert nxt.attributes["position"] == 100
    assert "100% at 15:00" in hass.states.get("sensor.living_room_next_action_summary").state


async def test_manual_change_creates_override(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    do_setup, calls = setup
    await do_setup(subentries=[rule("Midday", 40)])
    assert len(calls) == 1
    # Our own movement arriving at the target (new device context): not an override.
    hass.states.async_set(COVER, "open", {"current_position": 41, "supported_features": FEATURES})
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.living_room_override_active").state == "off"

    # Someone moves it with the wall switch.
    freezer.tick(timedelta(minutes=10))
    hass.states.async_set(
        COVER, "open", {"current_position": 80, "supported_features": FEATURES}, context=Context()
    )
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.living_room_override_active").state == "on"
    assert hass.states.get("sensor.living_room_status").state == "override"
    assert "Manual override to 80%" in hass.states.get("sensor.living_room_reason").state
    assert len(calls) == 1  # no fighting the user

    # Expires after the default duration and returns to the rule.
    freezer.tick(timedelta(minutes=121))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_status").state == "rule"
    assert len(calls) == 2
    assert calls[-1].data["position"] == 40


async def test_set_and_clear_override_actions(hass: HomeAssistant, setup) -> None:
    do_setup, calls = setup
    entry = await do_setup()
    assert not calls  # default 100 and the cover already is at 100
    await hass.services.async_call(
        DOMAIN,
        "set_override",
        {
            "config_entry_id": entry.entry_id,
            "position": 25,
            "duration": {"minutes": 30},
            "note": "movie",
        },
        blocking=True,
    )
    await hass.async_block_till_done()
    assert calls[-1].data["position"] == 25
    assert "movie" in hass.states.get("sensor.living_room_reason").state
    expires = hass.states.get("sensor.living_room_override_expires").state
    assert dt_util.parse_datetime(expires) == dt_util.parse_datetime("2026-06-17T12:30:00-05:00")

    hass.states.async_set(COVER, "open", {"current_position": 25, "supported_features": FEATURES})
    await hass.services.async_call(
        DOMAIN, "clear_override", {"config_entry_id": entry.entry_id}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_status").state == "default"
    assert calls[-1].data["position"] == 100


async def test_automation_switch(hass: HomeAssistant, setup) -> None:
    do_setup, _ = setup
    await do_setup()
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.living_room_automation"}, blocking=True
    )
    assert hass.states.get("sensor.living_room_status").state == "disabled"
    assert hass.states.get("sensor.living_room_next_action").state == "unknown"


async def test_sun_maximize(hass: HomeAssistant, setup) -> None:
    do_setup, calls = setup
    await do_setup(
        options=_options(
            sun_mode="maximize",
            azimuth=180,
            azimuth_left=89,
            azimuth_right=89,
            window_top=2.0,
            window_bottom=0.0,
            floor_length=0.3,
        )
    )
    status = hass.states.get("sensor.living_room_status")
    assert status.state == "sun"
    assert hass.states.get("binary_sensor.living_room_sun_in_window").state == "on"
    target = int(hass.states.get("sensor.living_room_target_position").state)
    assert 0 < target < 100
    assert calls[-1].data["position"] == target
    assert hass.states.get("sensor.living_room_next_action").state != "unknown"


async def test_override_survives_restart(hass: HomeAssistant, setup) -> None:
    do_setup, _ = setup
    entry = await do_setup()
    await hass.services.async_call(
        DOMAIN, "set_override", {"config_entry_id": entry.entry_id, "position": 10}, blocking=True
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_status").state == "override"


async def test_options_flow(hass: HomeAssistant, setup) -> None:
    do_setup, _ = setup
    entry = await do_setup()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "covers": [COVER],
            "positions": {
                "default_position": 100,
                "min_position": 50,
                "max_position": 40,
                "min_delta": 5,
            },
            "sun": {
                "sun_mode": "off",
                "sun_position": 0,
                "azimuth": 180,
                "azimuth_left": 80,
                "azimuth_right": 80,
                "min_elevation": 0,
                "max_elevation": 90,
            },
            "window": {"window_top": 2.1, "window_bottom": 0.0, "floor_length": 0.5},
            "override": {
                "detect_manual": True,
                "override_duration": 120,
                "manual_priority": 1,
                "tolerance": 3,
                "update_interval": 5,
            },
        },
    )
    assert result["errors"] == {"base": "min_above_max"}


async def test_oversteer_subentry(hass: HomeAssistant, setup) -> None:
    do_setup, calls = setup
    entry = await do_setup(
        options=_options(
            sun_mode="restrict", sun_position=20, azimuth=180, azimuth_left=89, azimuth_right=89
        )
    )
    assert hass.states.get("sensor.living_room_status").state == "sun"
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "oversteer"), context={"source": "user"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Cloudy",
            "conditions": [
                {
                    "condition": "numeric_state",
                    "entity_id": "sensor.cloud_cover",
                    "above": 80,
                }
            ],
            "position": 100,
            "only_when_sun_in_window": True,
            "order": 10,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    hass.states.async_set("sensor.cloud_cover", "95")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_status").state == "oversteer"
    assert calls[-1].data["position"] == 100
    hass.states.async_set("sensor.cloud_cover", "10")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_status").state == "sun"
    assert calls[-1].data["position"] == 20


async def test_reset_override_rule(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    do_setup, calls = setup
    entry = await do_setup(
        subentries=[
            rule(
                "Evening",
                0,
                start={"kind": "time", "time": "18:00:00"},
                end={"kind": "time", "time": "23:00:00"},
                reset_override=True,
            )
        ]
    )
    await hass.services.async_call(
        DOMAIN,
        "set_override",
        {"config_entry_id": entry.entry_id, "position": 60, "duration": {"hours": 0}},
        blocking=True,
    )
    assert hass.states.get("sensor.living_room_override_expires").state == "unknown"
    nxt = hass.states.get("sensor.living_room_next_action")
    assert dt_util.parse_datetime(nxt.state) == dt_util.parse_datetime("2026-06-17T18:00:00-05:00")
    freezer.move_to("2026-06-17 18:00:05-05:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.living_room_override_active").state == "off"
    assert hass.states.get("sensor.living_room_status").state == "rule"
    assert calls[-1].data["position"] == 0


async def test_unavailable_cover_gets_target_when_back(hass: HomeAssistant, setup) -> None:
    """Regression: a cover unavailable at command time must be retried."""
    do_setup, calls = setup
    hass.states.async_set(COVER, "unavailable", {"supported_features": FEATURES})
    await do_setup(subentries=[rule("Midday", 40)])
    assert not calls
    hass.states.async_set(COVER, "open", {"current_position": 100, "supported_features": FEATURES})
    await hass.async_block_till_done()
    assert len(calls) == 1
    assert calls[0].data["position"] == 40
    # Not treated as a manual override when it comes back.
    assert hass.states.get("binary_sensor.living_room_override_active").state == "off"


async def test_failed_move_is_retried(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Regression: a command that did not move the cover is retried later."""
    do_setup, _ = setup
    hass.services.async_remove("cover", "set_cover_position")
    stuck: list[ServiceCall] = []
    hass.services.async_register("cover", "set_cover_position", stuck.append)
    await do_setup(subentries=[rule("Midday", 40)])
    assert len(stuck) == 1
    for _ in range(5):
        freezer.tick(timedelta(minutes=5))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert len(stuck) == 3  # MAX_ATTEMPTS, then gives up


async def test_added_cover_receives_current_target(hass: HomeAssistant, setup) -> None:
    """Regression: a cover added to the group gets the current target."""
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Midday", 40)])
    other = "cover.kitchen"
    hass.states.async_set(other, "open", {"current_position": 100, "supported_features": FEATURES})
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "covers": [COVER, other]}
    )
    await hass.async_block_till_done()
    assert calls[-1].data == {"entity_id": other, "position": 40}


async def test_manual_move_reported_while_opening(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Regression: final position reported in the 'opening' state is still detected."""
    do_setup, _ = setup
    await do_setup(subentries=[rule("Midday", 40)])
    freezer.tick(timedelta(minutes=10))
    attrs = {"current_position": 90, "supported_features": FEATURES}
    hass.states.async_set(COVER, "opening", attrs, context=Context())
    hass.states.async_set(COVER, "open", attrs, context=Context())
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.living_room_override_active").state == "on"
    assert hass.states.get("sensor.living_room_target_position").state == "90"


async def test_template_condition_tracks_referenced_entities(hass: HomeAssistant, setup) -> None:
    """Regression: entities inside template conditions trigger re-evaluation."""
    do_setup, calls = setup
    hass.states.async_set("sensor.lux", "100")
    await do_setup(
        subentries=[
            rule(
                "Bright",
                20,
                conditions=[
                    {
                        "condition": "template",
                        "value_template": "{{ states('sensor.lux') | int > 5000 }}",
                    }
                ],
            )
        ]
    )
    assert hass.states.get("sensor.living_room_status").state == "default"
    hass.states.async_set("sensor.lux", "20000")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_status").state == "rule"
    assert calls[-1].data["position"] == 20


async def test_wide_tolerance_still_delivers(hass: HomeAssistant, setup) -> None:
    """Regression: manual-detection tolerance must not mark a target as delivered."""
    do_setup, calls = setup
    await do_setup(options=_options(tolerance=20), subentries=[rule("Midday", 85)])
    assert calls[-1].data["position"] == 85


async def test_new_target_while_moving_is_sent(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Regression: a target change during travel is not deferred to the next interval."""
    do_setup, _ = setup
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []
    hass.services.async_register("cover", "set_cover_position", sent.append)
    entry = await do_setup(subentries=[rule("Midday", 40)])
    assert sent[-1].data["position"] == 40
    hass.states.async_set(
        COVER, "closing", {"current_position": 70, "supported_features": FEATURES}
    )
    await hass.services.async_call(
        DOMAIN, "set_override", {"config_entry_id": entry.entry_id, "position": 10}, blocking=True
    )
    await hass.async_block_till_done()
    assert sent[-1].data["position"] == 10


async def test_passing_new_target_while_moving_is_not_delivered(hass: HomeAssistant, setup) -> None:
    """Regression: a cover moving past a new target still gets the new command."""
    do_setup, _ = setup
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []
    hass.services.async_register("cover", "set_cover_position", sent.append)
    entry = await do_setup(subentries=[rule("Midday", 0)])
    hass.states.async_set(
        COVER, "closing", {"current_position": 51, "supported_features": FEATURES}
    )
    await hass.services.async_call(
        DOMAIN, "set_override", {"config_entry_id": entry.entry_id, "position": 50}, blocking=True
    )
    await hass.async_block_till_done()
    assert sent[-1].data["position"] == 50


async def test_user_movement_is_not_interrupted(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Regression: a target change during a user's movement waits for it to settle."""
    do_setup, _ = setup
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []
    hass.services.async_register("cover", "set_cover_position", sent.append)
    hass.states.async_set("input_boolean.away", "off")
    await do_setup(
        subentries=[
            rule(
                "Away",
                0,
                conditions=[
                    {"condition": "state", "entity_id": "input_boolean.away", "state": "on"}
                ],
            )
        ]
    )
    assert not sent  # default 100, cover already at 100
    freezer.tick(timedelta(minutes=10))
    hass.states.async_set(
        COVER,
        "closing",
        {"current_position": 70, "supported_features": FEATURES},
        context=Context(),
    )
    hass.states.async_set("input_boolean.away", "on")
    await hass.async_block_till_done()
    assert not sent  # user is moving it: don't interrupt
    hass.states.async_set(
        COVER, "open", {"current_position": 30, "supported_features": FEATURES}, context=Context()
    )
    await hass.async_block_till_done()
    assert not sent
    assert hass.states.get("binary_sensor.living_room_override_active").state == "on"


async def test_settle_delivers_deferred_target_without_detection(
    hass: HomeAssistant, setup
) -> None:
    """Regression: with manual detection off, settling still delivers a deferred target."""
    do_setup, _ = setup
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []
    hass.services.async_register("cover", "set_cover_position", sent.append)
    hass.states.async_set("input_boolean.away", "off")
    await do_setup(
        options=_options(detect_manual=False),
        subentries=[
            rule(
                "Away",
                0,
                conditions=[
                    {"condition": "state", "entity_id": "input_boolean.away", "state": "on"}
                ],
            )
        ],
    )
    hass.states.async_set(
        COVER,
        "closing",
        {"current_position": 70, "supported_features": FEATURES},
        context=Context(),
    )
    hass.states.async_set("input_boolean.away", "on")
    await hass.async_block_till_done()
    assert not sent
    hass.states.async_set(
        COVER, "open", {"current_position": 60, "supported_features": FEATURES}, context=Context()
    )
    await hass.async_block_till_done()
    assert sent[-1].data["position"] == 0


async def test_recent_command_does_not_own_a_later_user_move(hass: HomeAssistant, setup) -> None:
    """Regression: once our move settled, a new user movement is not ours to interrupt."""
    do_setup, _ = setup
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []
    hass.services.async_register("cover", "set_cover_position", sent.append)
    entry = await do_setup(subentries=[rule("Midday", 40)])
    assert len(sent) == 1
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(
        COVER, "closing", {**attrs, "current_position": 70}, context=sent[0].context
    )
    hass.states.async_set(COVER, "open", {**attrs, "current_position": 40}, context=Context())
    await hass.async_block_till_done()
    # Within seconds, someone starts moving it.
    hass.states.async_set(COVER, "opening", {**attrs, "current_position": 55}, context=Context())
    await hass.services.async_call(
        DOMAIN, "set_override", {"config_entry_id": entry.entry_id, "position": 10}, blocking=True
    )
    assert len(sent) == 1


async def test_ownership_requires_observed_movement(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Regression: a command that produced no movement does not own a later user move."""
    do_setup, _ = setup
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []
    hass.services.async_register("cover", "set_cover_position", sent.append)
    entry = await do_setup(subentries=[rule("Midday", 40)])
    assert len(sent) == 1  # the cover never reacts
    freezer.tick(timedelta(minutes=1))
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(COVER, "closing", {**attrs, "current_position": 80}, context=Context())
    await hass.services.async_call(
        DOMAIN, "set_override", {"config_entry_id": entry.entry_id, "position": 10}, blocking=True
    )
    assert len(sent) == 1


async def test_ownership_survives_unavailable_blip(hass: HomeAssistant, setup) -> None:
    """Regression: a brief unavailable state mid-move keeps our ownership."""
    do_setup, _ = setup
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []
    hass.services.async_register("cover", "set_cover_position", sent.append)
    entry = await do_setup(subentries=[rule("Midday", 40)])
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(COVER, "closing", {**attrs, "current_position": 80}, context=Context())
    hass.states.async_set(COVER, "unavailable", attrs)
    hass.states.async_set(COVER, "closing", {**attrs, "current_position": 70}, context=Context())
    await hass.services.async_call(
        DOMAIN, "set_override", {"config_entry_id": entry.entry_id, "position": 10}, blocking=True
    )
    await hass.async_block_till_done()
    assert sent[-1].data["position"] == 10


async def test_unknown_stop_ends_ownership(hass: HomeAssistant, setup) -> None:
    """Regression: a cover that stops in 'unknown' no longer counts as moved by us."""
    do_setup, _ = setup
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []
    hass.services.async_register("cover", "set_cover_position", sent.append)
    entry = await do_setup(subentries=[rule("Midday", 40)])
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(
        COVER, "closing", {**attrs, "current_position": 80}, context=sent[0].context
    )
    hass.states.async_set(COVER, "unknown", attrs, context=Context())
    hass.states.async_set(COVER, "opening", {**attrs, "current_position": 85}, context=Context())
    await hass.services.async_call(
        DOMAIN, "set_override", {"config_entry_id": entry.entry_id, "position": 10}, blocking=True
    )
    assert len(sent) == 1


@pytest.mark.parametrize("error", [HomeAssistantError("offline"), ValueError("bug")])
async def test_failed_call_drops_claim(hass: HomeAssistant, setup, error: Exception) -> None:
    """Regression: a failed command does not claim a user move right after it."""
    do_setup, _ = setup
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []

    async def failing(call: ServiceCall) -> None:
        sent.append(call)
        raise error

    hass.services.async_register("cover", "set_cover_position", failing)
    entry = await do_setup(subentries=[rule("Midday", 40)])
    assert len(sent) == 1
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(COVER, "closing", {**attrs, "current_position": 80}, context=Context())
    await hass.services.async_call(
        DOMAIN, "set_override", {"config_entry_id": entry.entry_id, "position": 10}, blocking=True
    )
    await hass.async_block_till_done()
    assert len(sent) == 1


async def test_stale_failure_keeps_newer_claim(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Regression: a slow failing command does not drop the claim of a newer one."""
    do_setup, _ = setup
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []
    release = asyncio.Event()

    async def handler(call: ServiceCall) -> None:
        sent.append(call)
        if call.data["position"] == 20:
            await release.wait()
            raise HomeAssistantError("timeout")

    hass.services.async_register("cover", "set_cover_position", handler)
    entry = await do_setup(subentries=[rule("Midday", 40)])

    async def override(position: int) -> None:
        await hass.services.async_call(
            DOMAIN,
            "set_override",
            {"config_entry_id": entry.entry_id, "position": position},
            blocking=True,
        )
        for _ in range(5):
            await asyncio.sleep(0)

    await override(20)  # hangs, then fails
    freezer.tick(timedelta(seconds=1))
    await override(30)  # newer command
    assert [c.data["position"] for c in sent] == [40, 20, 30]
    release.set()
    await hass.async_block_till_done()
    # The newer command's movement shows up (fresh context, within the window).
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(COVER, "closing", {**attrs, "current_position": 80}, context=Context())
    await override(10)
    await hass.async_block_till_done()
    assert sent[-1].data["position"] == 10


async def test_child_context_movement_is_owned(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Regression: movement reported under a child of our context is ours."""
    do_setup, _ = setup
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []
    hass.services.async_register("cover", "set_cover_position", sent.append)
    entry = await do_setup(subentries=[rule("Midday", 40)])
    freezer.tick(timedelta(minutes=1))  # past the ownership window
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(
        COVER,
        "closing",
        {**attrs, "current_position": 80},
        context=Context(parent_id=sent[0].context.id),
    )
    await hass.services.async_call(
        DOMAIN, "set_override", {"config_entry_id": entry.entry_id, "position": 10}, blocking=True
    )
    await hass.async_block_till_done()
    assert sent[-1].data["position"] == 10


async def test_unknown_before_movement_keeps_claim(hass: HomeAssistant, setup) -> None:
    """Regression: 'unknown' right after a command does not drop the command's claim."""
    do_setup, _ = setup
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []
    hass.services.async_register("cover", "set_cover_position", sent.append)
    entry = await do_setup(subentries=[rule("Midday", 40)])
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(COVER, "unknown", attrs, context=Context())
    hass.states.async_set(COVER, "closing", {**attrs, "current_position": 80}, context=Context())
    await hass.services.async_call(
        DOMAIN, "set_override", {"config_entry_id": entry.entry_id, "position": 10}, blocking=True
    )
    await hass.async_block_till_done()
    assert sent[-1].data["position"] == 10


async def _override(hass: HomeAssistant, entry, **data) -> None:
    await hass.services.async_call(
        DOMAIN, "set_override", {"config_entry_id": entry.entry_id, **data}, blocking=True
    )
    await hass.async_block_till_done()


async def _clear(hass: HomeAssistant, entry, **data) -> None:
    await hass.services.async_call(
        DOMAIN, "clear_override", {"config_entry_id": entry.entry_id, **data}, blocking=True
    )
    await hass.async_block_till_done()


async def test_lower_priority_override_is_ignored(hass: HomeAssistant, setup) -> None:
    """Like importance: a lower-priority override does not replace a higher one."""
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Midday", 40)])
    await _override(hass, entry, position=0, priority=50, note="Storm")
    assert calls[-1].data["position"] == 0
    await _override(hass, entry, position=80, priority=5)
    assert calls[-1].data["position"] == 0
    controller = entry.runtime_data
    assert controller.override.priority == 50
    assert "ignored" in controller.last_override_event
    # Equal priority replaces it.
    await _override(hass, entry, position=20, priority=50)
    assert calls[-1].data["position"] == 20


async def test_forced_override_replaces_higher_priority(hass: HomeAssistant, setup) -> None:
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Midday", 40)])
    await _override(hass, entry, position=0, priority=50)
    await _override(hass, entry, position=80, priority=5, force=True)
    assert calls[-1].data["position"] == 80
    assert entry.runtime_data.override.priority == 5


async def test_expired_override_does_not_block(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Midday", 40)])
    await _override(hass, entry, position=0, priority=50, duration={"minutes": 5})
    freezer.tick(timedelta(minutes=6))
    await _override(hass, entry, position=80, priority=5)
    assert calls[-1].data["position"] == 80


async def test_clear_respects_priority(hass: HomeAssistant, setup) -> None:
    """Like resetOverwrite with importance: a lower priority does not clear."""
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Midday", 40)])
    await _override(hass, entry, position=0, priority=50)
    await _clear(hass, entry, priority=10)
    assert entry.runtime_data.override is not None
    assert calls[-1].data["position"] == 0
    await _clear(hass, entry, priority=50)
    assert entry.runtime_data.override is None
    assert calls[-1].data["position"] == 40
    # Without a priority, clearing always works.
    await _override(hass, entry, position=0, priority=90)
    await _clear(hass, entry)
    assert entry.runtime_data.override is None


async def test_manual_move_does_not_replace_higher_priority_override(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """A wall-switch move is a manual-priority override: below a priority-50 one it is undone."""
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Midday", 40)])
    await _override(hass, entry, position=0, priority=50, note="Away")
    assert calls[-1].data["position"] == 0
    n = len(calls)
    freezer.tick(timedelta(minutes=10))
    hass.states.async_set(
        COVER, "open", {"current_position": 80, "supported_features": FEATURES}, context=Context()
    )
    await hass.async_block_till_done()
    controller = entry.runtime_data
    assert controller.override.priority == 50
    assert controller.override.position == 0
    assert "ignored" in controller.last_override_event
    assert len(calls) == n + 1
    assert calls[-1].data["position"] == 0
    assert hass.states.get(COVER).attributes["current_position"] == 0


async def test_manual_move_replaces_manual_override_after_priority_change(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Regression: lowering the manual priority doesn't lock in an older manual override."""
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Midday", 40)])
    attrs = {"supported_features": FEATURES}
    freezer.tick(timedelta(minutes=10))
    hass.states.async_set(COVER, "open", {**attrs, "current_position": 80}, context=Context())
    await hass.async_block_till_done()
    controller = entry.runtime_data
    assert controller.override.position == 80
    controller.manual_priority = 0  # as if the setting was lowered
    freezer.tick(timedelta(minutes=1))
    hass.states.async_set(COVER, "open", {**attrs, "current_position": 60}, context=Context())
    await hass.async_block_till_done()
    assert controller.override.position == 60
    assert controller.override.priority == 0
    assert len(calls) == 1


# ------------------------------------------------- stored data stays raw JSON


def _assert_serializable(entry) -> None:
    """The entry (as HA stores it) must serialise, or core.config_entries can't save."""
    for sub in entry.subentries.values():
        json.dumps(dict(sub.data))
    json_bytes(entry.as_dict())


LOW_LIGHT = "binary_sensor.low_brightness_south"


@pytest.mark.parametrize("for_", [{"minutes": 10}, "00:10:00"])
@pytest.mark.parametrize("kind", ["rule", "oversteer"])
async def test_subentry_flow_with_for_keeps_data_serializable(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory, kind: str, for_
) -> None:
    """Regression: validating a `for:` condition must not store a timedelta."""
    do_setup, calls = setup
    # Sun control on (oversteers need it), but the window faces away from the sun.
    entry = await do_setup(
        options=_options(sun_mode="restrict", azimuth=0, azimuth_left=10, azimuth_right=10)
    )
    hass.states.async_set(LOW_LIGHT, "off")
    conditions = [{"condition": "state", "entity_id": LOW_LIGHT, "state": "on", "for": for_}]
    if kind == "rule":
        user_input = {
            "name": "Dim",
            "action": "position",
            "position": 30,
            "start": {"kind": "none", "offset": 0},
            "end": {"kind": "none", "offset": 0},
            "weekdays": [],
            "conditions": conditions,
            "order": 10,
            "priority": 0,
            "reset_override": False,
        }
    else:
        user_input = {
            "name": "Dim",
            "conditions": conditions,
            "position": 30,
            "only_when_sun_in_window": False,
            "order": 10,
        }
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, kind), context={"source": "user"}
    )
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()  # reloads the entry (controller async_setup)

    (sub,) = entry.subentries.values()
    assert sub.data["conditions"] == conditions
    _assert_serializable(entry)

    # The condition still works: only after 10 minutes of low light.
    assert hass.states.get("sensor.living_room_status").state == "default"
    hass.states.async_set(LOW_LIGHT, "on")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_status").state == "default"
    freezer.tick(timedelta(minutes=5, seconds=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_status").state == "default"
    freezer.tick(timedelta(minutes=5, seconds=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_status").state == kind
    assert calls[-1].data["position"] == 30

    # Editing it keeps the data raw too.
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, kind), context={"source": "reconfigure", "subentry_id": sub.subentry_id}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**user_input, "position": 25}
    )
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    assert entry.subentries[sub.subentry_id].data["conditions"] == conditions
    _assert_serializable(entry)


async def test_setup_keeps_stored_conditions_serializable(hass: HomeAssistant, setup) -> None:
    """Regression: loading a subentry must not rewrite its conditions in memory."""
    do_setup, _ = setup
    conditions = [
        {"condition": "state", "entity_id": LOW_LIGHT, "state": "on", "for": {"minutes": 10}},
        {
            "condition": "or",
            "conditions": [
                {"condition": "state", "entity_id": LOW_LIGHT, "state": "on", "for": "00:10:00"},
                {"condition": "template", "value_template": "{{ false }}"},
            ],
        },
    ]
    entry = await do_setup(subentries=[rule("Dim", 30, conditions=conditions)])
    assert entry.runtime_data._checkers  # conditions compiled
    (sub,) = entry.subentries.values()
    assert sub.data["conditions"] == conditions
    _assert_serializable(entry)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    _assert_serializable(entry)


# --------------------------------------------- restart reconciles positions


async def test_restart_drives_cover_left_away_from_target(hass: HomeAssistant, setup) -> None:
    """Regression: stored last_commanded == target must not hide a cover elsewhere."""
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Closed", 0)])
    assert calls[-1].data["position"] == 0
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(COVER, "open", {"current_position": 100, "supported_features": FEATURES})
    calls.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.last_commanded == 0
    assert [c.data["position"] for c in calls] == [0]


async def test_ha_start_drives_cover_left_away_from_target(
    hass: HomeAssistant, setup, hass_storage
) -> None:
    """Same as above, but reconciled when Home Assistant finishes starting."""
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Closed", 0)])
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(COVER, "open", {"current_position": 100, "supported_features": FEATURES})
    calls.clear()
    hass.set_state(CoreState.not_running)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not calls
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert [c.data["position"] for c in calls] == [0]


@pytest.mark.parametrize("started", [True, False])
async def test_unload_after_setup_during_startup(
    hass: HomeAssistant, setup, caplog: pytest.LogCaptureFixture, started: bool
) -> None:
    """Regression: the startup listener is only cancelled if it has not fired."""
    do_setup, _ = setup
    hass.set_state(CoreState.not_running)
    entry = await do_setup()
    if started:
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
    before = hass.bus.async_listeners().get(EVENT_HOMEASSISTANT_STARTED, 0)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    after = hass.bus.async_listeners().get(EVENT_HOMEASSISTANT_STARTED, 0)
    assert before - after == (0 if started else 1)
    assert "Unable to remove unknown job listener" not in caplog.text


async def test_restart_leaves_cover_under_manual_override(hass: HomeAssistant, setup) -> None:
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Closed", 0)])
    hass.states.async_set(
        COVER, "open", {"current_position": 70, "supported_features": FEATURES}, context=Context()
    )
    await hass.async_block_till_done()
    assert entry.runtime_data.override is not None
    calls.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not calls


async def test_restart_respects_min_delta(hass: HomeAssistant, setup) -> None:
    """A cover within min_delta of the target was deliberately left alone."""
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Mostly", 40)], options=_options(min_delta=5))
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(COVER, "open", {"current_position": 43, "supported_features": FEATURES})
    calls.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not calls


async def test_subentry_flow_with_template_keeps_data_serializable(
    hass: HomeAssistant, setup
) -> None:
    """Regression: a template condition must not be stored as a Template object."""
    do_setup, _ = setup
    entry = await do_setup()
    conditions = [{"condition": "template", "value_template": "{{ is_state('sun.sun', 'x') }}"}]
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "oversteer"), context={"source": "user"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Tpl",
            "conditions": conditions,
            "position": 30,
            "only_when_sun_in_window": False,
            "order": 10,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    (sub,) = entry.subentries.values()
    assert sub.data["conditions"] == conditions
    _assert_serializable(entry)


async def test_subentry_flow_rejects_invalid_conditions(hass: HomeAssistant, setup) -> None:
    do_setup, _ = setup
    entry = await do_setup()
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "oversteer"), context={"source": "user"}
    )
    with pytest.raises(InvalidData):
        await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                "name": "Bad",
                "conditions": [{"condition": "state", "entity_id": LOW_LIGHT, "for": "nope"}],
                "position": 30,
                "only_when_sun_in_window": False,
                "order": 10,
            },
        )


@pytest.mark.parametrize("initial", ["unavailable", None])
async def test_restart_drives_cover_that_reports_later(
    hass: HomeAssistant, setup, initial: str | None
) -> None:
    """A cover without a position at start is reconciled once it reports one."""
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Closed", 0)])
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    if initial is None:
        hass.states.async_remove(COVER)
    else:
        hass.states.async_set(COVER, initial, {"supported_features": FEATURES})
    calls.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not calls
    hass.states.async_set(COVER, "open", {"current_position": 100, "supported_features": FEATURES})
    await hass.async_block_till_done()
    assert [c.data["position"] for c in calls] == [0]
    assert entry.runtime_data.override is None


async def test_late_cover_under_manual_override_is_left_alone(hass: HomeAssistant, setup) -> None:
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Closed", 0)])
    hass.states.async_set(
        COVER, "open", {"current_position": 70, "supported_features": FEATURES}, context=Context()
    )
    await hass.async_block_till_done()
    assert entry.runtime_data.override is not None
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(COVER, "unavailable", {"supported_features": FEATURES})
    calls.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(COVER, "open", {"current_position": 70, "supported_features": FEATURES})
    await hass.async_block_till_done()
    assert not calls


async def test_reconciled_command_is_tracked_as_last_commanded(hass: HomeAssistant, setup) -> None:
    """Regression: a reconcile within min_delta of the old command must not look manual."""
    do_setup, _ = setup
    entry = await do_setup(
        subentries=[rule("Mostly", 45)], options=_options(min_delta=10, tolerance=3)
    )
    entry.runtime_data.last_commanded = 50  # as if the target moved by < min_delta
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(COVER, "open", {"current_position": 100, "supported_features": FEATURES})

    # A cover whose updates carry fresh contexts and report the final position
    # while still moving.
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []

    async def set_position(call: ServiceCall) -> None:
        sent.append(call)
        pos = call.data["position"]
        attrs = {"current_position": pos, "supported_features": FEATURES}
        hass.states.async_set(COVER, "closing", attrs, context=Context())
        hass.states.async_set(COVER, "open", attrs, context=Context())

    hass.services.async_register("cover", "set_cover_position", set_position)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert [c.data["position"] for c in sent] == [45]
    assert entry.runtime_data.override is None


async def test_reconcile_keeps_group_baseline(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Regression: reconciling one cover must not hide a later target from the others."""
    do_setup, _ = setup
    other = "cover.kitchen"
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(other, "open", {**attrs, "current_position": 100})
    sent: list[ServiceCall] = []

    async def set_position(call: ServiceCall) -> None:
        sent.append(call)
        pos = call.data["position"]
        hass.states.async_set(
            call.data["entity_id"],
            "open" if pos else "closed",
            {**attrs, "current_position": pos},
            context=call.context,
        )

    hass.services.async_remove("cover", "set_cover_position")
    hass.services.async_register("cover", "set_cover_position", set_position)
    entry = await do_setup(
        subentries=[
            rule("Early", 45, end={"kind": "time", "time": "13:00:00"}),
            rule("Late", 40, start={"kind": "time", "time": "13:00:00"}),
        ],
        options=_options(covers=[COVER, other], min_delta=10),
    )
    entry.runtime_data.last_commanded = 50  # as if the target moved by < min_delta
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(COVER, "open", {**attrs, "current_position": 100})
    hass.states.async_set(other, "open", {**attrs, "current_position": 50})
    sent.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert [(c.data["entity_id"], c.data["position"]) for c in sent] == [(COVER, 45)]
    assert entry.runtime_data.override is None

    sent.clear()
    freezer.move_to("2026-06-17 13:00:05-05:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert sorted((c.data["entity_id"], c.data["position"]) for c in sent) == [
        (other, 40),
        (COVER, 40),
    ]


async def _reconcile_one_cover(hass: HomeAssistant, do_setup, sent, features=FEATURES, **opts):
    """Restored command 50, target 45, cover at 100: reconcile sends 45 (or close)."""
    entry = await do_setup(
        subentries=[rule("Mostly", 45)], options=_options(min_delta=10, tolerance=3, **opts)
    )
    entry.runtime_data.last_commanded = 50  # as if the target moved by < min_delta
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(COVER, "open", {"current_position": 100, "supported_features": features})
    sent.clear()
    return entry


async def test_reconciled_cover_moved_back_to_group_baseline_is_manual(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Once reconciled to 45, a wall-switch move to the old baseline 50 is manual."""
    do_setup, calls = setup
    entry = await _reconcile_one_cover(hass, do_setup, calls)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert [c.data["position"] for c in calls] == [45]
    freezer.tick(timedelta(minutes=5))
    hass.states.async_set(
        COVER, "open", {"current_position": 50, "supported_features": FEATURES}, context=Context()
    )
    await hass.async_block_till_done()
    assert entry.runtime_data.override is not None
    assert entry.runtime_data.override.position == 50


async def test_reconciled_target_survives_reload(hass: HomeAssistant, setup) -> None:
    """A reconcile command still travelling across a reload is recognised on arrival."""
    do_setup, calls = setup
    hass.services.async_remove("cover", "set_cover_position")
    hass.services.async_register("cover", "set_cover_position", calls.append)  # no state change
    entry = await _reconcile_one_cover(hass, do_setup, calls)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert [c.data["position"] for c in calls] == [45]
    # Reloaded before the cover moved: the restored pending command is re-sent.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert [c.data["position"] for c in calls] == [45, 45]
    # It reports its final position while still moving, with fresh contexts.
    attrs = {"current_position": 45, "supported_features": FEATURES}
    hass.states.async_set(COVER, "closing", attrs, context=Context())
    hass.states.async_set(COVER, "open", attrs, context=Context())
    await hass.async_block_till_done()
    assert entry.runtime_data.override is None


async def test_reconciled_open_close_cover_arrival_is_not_manual(
    hass: HomeAssistant, setup
) -> None:
    """A cover without set_position is closed (goal 0) for a 45% target."""
    do_setup, _ = setup
    features = 3  # open | close
    closes: list[ServiceCall] = []

    async def close_cover(call: ServiceCall) -> None:
        closes.append(call)
        hass.states.async_set(COVER, "closing", {"supported_features": features}, context=Context())
        hass.states.async_set(COVER, "closed", {"supported_features": features}, context=Context())

    hass.services.async_register("cover", "close_cover", close_cover)
    entry = await _reconcile_one_cover(hass, do_setup, [], features=features)
    hass.states.async_set(COVER, "open", {"supported_features": features})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(closes) == 1
    assert hass.states.get(COVER).state == "closed"
    assert entry.runtime_data.override is None


@pytest.mark.parametrize(("detect", "final"), [(True, 100), (False, 100), (True, 0)])
async def test_cover_moving_at_start_is_checked_when_it_settles(
    hass: HomeAssistant, setup, detect: bool, final: int
) -> None:
    """A cover moving at start is a manual move (if detected) or reconciled on settle."""
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Closed", 0)], options=_options(detect_manual=detect))
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(COVER, "opening", {**attrs, "current_position": 40})
    calls.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not calls
    hass.states.async_set(
        COVER,
        "open" if final else "closed",
        {**attrs, "current_position": final},
        context=Context(),
    )
    await hass.async_block_till_done()
    controller = entry.runtime_data
    if final == 0:  # settled at the target
        assert not calls
        assert controller.override is None
    elif detect:
        assert not calls
        assert controller.override is not None
        assert controller.override.position == final
    else:
        assert [c.data["position"] for c in calls] == [0]
        assert controller.override is None


@pytest.mark.parametrize("before", ["first_setup", "unavailable"])
async def test_unowned_move_without_baseline_is_manual(
    hass: HomeAssistant, setup, before: str
) -> None:
    """A movement we did not start, on a cover with no settled baseline, is manual."""
    do_setup, calls = setup
    attrs = {"supported_features": FEATURES}
    if before == "first_setup":
        hass.states.async_set(COVER, "opening", {**attrs, "current_position": 40})
        entry = await do_setup(subentries=[rule("Closed", 0)])
    else:
        hass.states.async_set(COVER, "unavailable", attrs)
        entry = await do_setup(subentries=[rule("Closed", 0)])
        hass.states.async_set(
            COVER, "opening", {**attrs, "current_position": 40}, context=Context()
        )
        await hass.async_block_till_done()
    assert not calls
    hass.states.async_set(COVER, "open", {**attrs, "current_position": 100}, context=Context())
    await hass.async_block_till_done()
    assert not calls
    assert entry.runtime_data.override is not None
    assert entry.runtime_data.override.position == 100


async def test_inflight_command_across_reload_is_not_manual(hass: HomeAssistant, setup) -> None:
    """A cover reaching a goal sent before a reload is ours; the new target follows."""
    do_setup, calls = setup
    hass.services.async_remove("cover", "set_cover_position")
    hass.services.async_register("cover", "set_cover_position", calls.append)  # no state change
    entry = await do_setup(subentries=[rule("Mostly", 45)])
    assert [c.data["position"] for c in calls] == [45]
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(COVER, "closing", {**attrs, "current_position": 80}, context=Context())
    await hass.async_block_till_done()
    (sub,) = entry.subentries.values()
    hass.config_entries.async_update_subentry(entry, sub, data={**sub.data, "position": 30})
    await hass.async_block_till_done()  # reloads while the cover is still moving
    assert [c.data["position"] for c in calls] == [45]
    hass.states.async_set(COVER, "open", {**attrs, "current_position": 45}, context=Context())
    await hass.async_block_till_done()
    assert entry.runtime_data.override is None
    assert [c.data["position"] for c in calls] == [45, 30]


async def test_manual_move_toward_completed_goal_across_reload_is_manual(
    hass: HomeAssistant, setup
) -> None:
    """A goal already delivered before unloading is not an in-flight command."""
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Mostly", 45)])
    assert [c.data["position"] for c in calls] == [45]  # delivered
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    (sub,) = entry.subentries.values()
    hass.config_entries.async_update_subentry(entry, sub, data={**sub.data, "position": 30})
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(COVER, "opening", {**attrs, "current_position": 40})  # by hand
    calls.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(COVER, "open", {**attrs, "current_position": 45}, context=Context())
    await hass.async_block_till_done()
    assert entry.runtime_data.override is not None
    assert entry.runtime_data.override.position == 45
    assert not calls


@pytest.mark.parametrize("blip", ["unavailable", "unknown"])
async def test_unowned_move_through_blip_is_manual(hass: HomeAssistant, setup, blip: str) -> None:
    """A move under way at start stays unowned through an unavailable/unknown blip."""
    do_setup, calls = setup
    entry = await do_setup(subentries=[rule("Closed", 0)])
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(COVER, "opening", {**attrs, "current_position": 40})
    calls.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(COVER, blip, attrs)
    await hass.async_block_till_done()
    hass.states.async_set(COVER, "open", {**attrs, "current_position": 100}, context=Context())
    await hass.async_block_till_done()
    assert entry.runtime_data.override is not None
    assert entry.runtime_data.override.position == 100
    assert not calls


async def test_manual_move_toward_failed_goal_across_reload_is_manual(
    hass: HomeAssistant, setup
) -> None:
    """A pending goal whose call failed is not an in-flight command after a reload."""
    do_setup, calls = setup
    hass.services.async_remove("cover", "set_cover_position")

    async def fail(call: ServiceCall) -> None:
        calls.append(call)
        raise HomeAssistantError("device offline")

    hass.services.async_register("cover", "set_cover_position", fail)
    entry = await do_setup(subentries=[rule("Mostly", 45)])
    assert [c.data["position"] for c in calls] == [45]
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(COVER, "closing", {**attrs, "current_position": 80}, context=Context())
    await hass.async_block_till_done()  # moved by hand toward 45
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    (sub,) = entry.subentries.values()
    hass.config_entries.async_update_subentry(entry, sub, data={**sub.data, "position": 30})
    calls.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(COVER, "open", {**attrs, "current_position": 45}, context=Context())
    await hass.async_block_till_done()
    assert entry.runtime_data.override is not None
    assert entry.runtime_data.override.position == 45
    assert not calls


async def test_inflight_command_across_two_reloads_is_not_manual(
    hass: HomeAssistant, setup
) -> None:
    """The in-flight goal is carried through several reloads until the cover settles."""
    do_setup, calls = setup
    hass.services.async_remove("cover", "set_cover_position")
    hass.services.async_register("cover", "set_cover_position", calls.append)  # no state change
    entry = await do_setup(subentries=[rule("Mostly", 45)])
    attrs = {"supported_features": FEATURES}
    hass.states.async_set(COVER, "closing", {**attrs, "current_position": 80}, context=Context())
    await hass.async_block_till_done()
    for position in (30, 20):  # reload twice while the cover is still moving
        (sub,) = entry.subentries.values()
        hass.config_entries.async_update_subentry(
            entry, sub, data={**sub.data, "position": position}
        )
        await hass.async_block_till_done()
    assert [c.data["position"] for c in calls] == [45]
    hass.states.async_set(COVER, "open", {**attrs, "current_position": 45}, context=Context())
    await hass.async_block_till_done()
    assert entry.runtime_data.override is None
    assert [c.data["position"] for c in calls] == [45, 20]


async def test_failed_retarget_keeps_previous_goal(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """A failed retarget mid-travel must not replace the goal the cover is moving to."""
    do_setup, calls = setup
    attrs = {"supported_features": FEATURES}

    async def set_position(call: ServiceCall) -> None:
        calls.append(call)
        if call.data["position"] != 45:
            raise HomeAssistantError("device busy")
        hass.states.async_set(
            COVER, "closing", {**attrs, "current_position": 80}, context=call.context
        )

    hass.services.async_remove("cover", "set_cover_position")
    hass.services.async_register("cover", "set_cover_position", set_position)
    entry = await do_setup(
        subentries=[
            rule("Early", 45, end={"kind": "time", "time": "12:00:30"}),
            rule("Late", 30, start={"kind": "time", "time": "12:00:30"}),
        ]
    )
    assert entry.runtime_data._owned == {COVER}
    freezer.move_to("2026-06-17 12:00:35-05:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert [c.data["position"] for c in calls] == [45, 30]  # retarget failed
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(COVER, "open", {**attrs, "current_position": 45}, context=Context())
    await hass.async_block_till_done()
    assert entry.runtime_data.override is None


async def test_volatile_attributes_are_not_recorded(hass: HomeAssistant, setup) -> None:
    entry = await setup[0]()
    unrecorded = {
        entity_id: hass.states.get(entity_id).state_info["unrecorded_attributes"]
        for entity_id in (
            "sensor.living_room_status",
            "sensor.living_room_target_position",
            "sensor.living_room_sun_shade_position",
            "binary_sensor.living_room_sun_in_window",
        )
    }
    status = entry.runtime_data.status_attributes()
    assert set(status) - unrecorded["sensor.living_room_status"] == {
        "reason",
        "target_position",
        "rule",
        "oversteer",
        "override",
    }
    assert "cover_positions" in unrecorded["sensor.living_room_target_position"]
    sun_keys = set(entry.runtime_data.decision.sun.as_dict())
    assert sun_keys <= unrecorded["binary_sensor.living_room_sun_in_window"]
    assert sun_keys <= unrecorded["sensor.living_room_sun_shade_position"]


async def test_noisy_condition_writes_state_only_on_change(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """A condition entity updating every few seconds must not rewrite every entity."""
    hass.states.async_set("sensor.lux", "100")
    entry = await setup[0](
        subentries=[
            rule(
                "Bright",
                20,
                conditions=[
                    {"condition": "numeric_state", "entity_id": "sensor.lux", "above": 5000}
                ],
            )
        ]
    )
    watched = {"sensor.living_room_status", "binary_sensor.living_room_sun_in_window"}
    writes: list[str] = []
    hass.bus.async_listen(
        "state_changed",
        lambda e: writes.append(e.data["entity_id"]) if e.data["entity_id"] in watched else None,
    )

    async def lux(value: int, seconds: float = 10) -> None:
        freezer.tick(timedelta(seconds=seconds))
        hass.states.async_set("sensor.lux", str(value))
        await hass.async_block_till_done()

    for value in range(200, 1200, 100):  # 100 s of evaluations, nothing visible changes
        await lux(value)
    assert entry.runtime_data.last_trigger == "state change: sensor.lux"  # it did evaluate
    assert writes == []
    assert hass.states.get("sensor.living_room_status").attributes["trigger"] == "setup"

    await lux(20000)  # the decision changes: written at once
    assert writes == ["sensor.living_room_status"]
    assert hass.states.get("sensor.living_room_status").state == "rule"

    writes.clear()
    await lux(20001, seconds=301)  # volatile attributes are refreshed once per update interval
    assert sorted(writes) == sorted(watched)
    assert hass.states.get("sensor.living_room_status").attributes["trigger"] == (
        "state change: sensor.lux"
    )


async def test_moving_cover_does_not_rewrite_sensors(hass: HomeAssistant, setup) -> None:
    """Position reports while a cover travels must not write a state each."""
    await setup[0]()
    watched = {"sensor.living_room_status", "sensor.living_room_target_position"}
    writes: list[str] = []
    hass.bus.async_listen(
        "state_changed",
        lambda e: writes.append(e.data["entity_id"]) if e.data["entity_id"] in watched else None,
    )
    for pos in (90, 80, 70):
        hass.states.async_set(
            COVER, "closing", {"current_position": pos, "supported_features": FEATURES}
        )
        await hass.async_block_till_done()
    assert writes == []


def _recording_cover(hass: HomeAssistant) -> list[ServiceCall]:
    """Replace set_cover_position with one that records calls and moves nothing."""
    hass.services.async_remove("cover", "set_cover_position")
    sent: list[ServiceCall] = []
    hass.services.async_register("cover", "set_cover_position", sent.append)
    return sent


async def _report_positions(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, positions: tuple[int, ...]
) -> None:
    """Report positions every 1.2 s with state 'open', like a cover that never
    reports opening/closing."""
    for position in positions:
        freezer.tick(timedelta(seconds=1.2))
        hass.states.async_set(
            COVER,
            "open",
            {"current_position": position, "supported_features": FEATURES},
            context=Context(),
        )
        await hass.async_block_till_done()


async def _wait_for_recheck(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    freezer.tick(timedelta(seconds=COMMAND_GRACE))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _retarget_before_movement(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory, *, detect_manual: bool
):
    """Command 0, then retarget to 100 before the cover reports any movement."""
    do_setup, _ = setup
    sent = _recording_cover(hass)
    entry = await do_setup(options=_options(detect_manual=detect_manual))
    assert not sent  # default 100, cover already at 100
    await _override(hass, entry, position=0)
    freezer.tick(timedelta(seconds=3))
    await _clear(hass, entry)
    return entry, sent


@pytest.mark.parametrize("detect_manual", [False, True])
async def test_retarget_before_movement_is_sent(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory, detect_manual: bool
) -> None:
    """Regression: a new target equal to the start position is not 'delivered'.

    A Tuya/Zigbee shade whose state stays 'open' while it travels looks settled
    at its start position until it reports its first move.
    """
    entry, sent = await _retarget_before_movement(hass, setup, freezer, detect_manual=detect_manual)
    assert [c.data["position"] for c in sent] == [0, 100]
    # The shade carries out the command to 0 all the same: that is ours.
    await _report_positions(hass, freezer, tuple(range(95, -1, -5)))
    assert entry.runtime_data.override is None
    assert [c.data["position"] for c in sent] == [0, 100]
    # Checked again once the replaced command would be done.
    await _wait_for_recheck(hass, freezer)
    assert [c.data["position"] for c in sent] == [0, 100, 100]


async def test_echoed_target_then_closing_is_rechecked(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Regression: a cover that reports the new target, then closes anyway, is retried."""
    _, sent = await _retarget_before_movement(hass, setup, freezer, detect_manual=False)
    await _report_positions(hass, freezer, (98, 100, *range(95, -1, -5)))
    await _wait_for_recheck(hass, freezer)
    assert [c.data["position"] for c in sent] == [0, 100, 100]


async def test_replaced_command_not_carried_out_is_not_rechecked(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """A cover that obeys the new target is left alone at the recheck."""
    _, sent = await _retarget_before_movement(hass, setup, freezer, detect_manual=True)
    await _wait_for_recheck(hass, freezer)
    assert [c.data["position"] for c in sent] == [0, 100]


async def test_move_toward_completed_earlier_goal_is_manual(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """A command the cover finished is not replaced: moving back toward it is manual."""
    do_setup, _ = setup
    sent = _recording_cover(hass)
    entry = await do_setup()
    await _override(hass, entry, position=0)
    await _report_positions(hass, freezer, (50, 0))
    await _override(hass, entry, position=40)
    await _report_positions(hass, freezer, (20, 10, 5))  # someone reverses it
    override = entry.runtime_data.override
    assert override is not None
    assert override.source.value == "manual"
    await _wait_for_recheck(hass, freezer)
    assert [c.data["position"] for c in sent] == [0, 40]


async def test_every_replaced_command_is_recognised(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Regression: two retargets before any movement keep the first goal known."""
    do_setup, _ = setup
    sent = _recording_cover(hass)
    entry = await do_setup()
    await _override(hass, entry, position=0)
    freezer.tick(timedelta(seconds=1))
    await _override(hass, entry, position=80)
    freezer.tick(timedelta(seconds=1))
    await _override(hass, entry, position=50)
    assert [c.data["position"] for c in sent] == [0, 80, 50]
    # It carries out the command to 0, past 50.
    await _report_positions(hass, freezer, tuple(range(95, -1, -5)))
    assert entry.runtime_data.override.source.value == "service"  # not manual
    await _wait_for_recheck(hass, freezer)
    assert [c.data["position"] for c in sent] == [0, 80, 50, 50]


async def test_move_toward_replaced_goal_after_reaching_it_is_manual(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Regression: once the cover finished a replaced command, it is forgotten."""
    entry, sent = await _retarget_before_movement(hass, setup, freezer, detect_manual=True)
    await _report_positions(hass, freezer, (50, 0))  # finishes the replaced command
    entry.runtime_data.evaluate("test", force=True)  # sent back to 100
    await hass.async_block_till_done()
    assert [c.data["position"] for c in sent] == [0, 100, 100]
    await _report_positions(hass, freezer, (50, 100))  # reaches 100
    await _report_positions(hass, freezer, (80, 60))  # someone closes it
    override = entry.runtime_data.override
    assert override is not None
    assert override.source.value == "manual"


async def test_replaced_goal_passed_without_report_is_forgotten(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """Regression: a replaced goal the cover moved past is forgotten too."""
    do_setup, _ = setup
    sent = _recording_cover(hass)
    entry = await do_setup()
    await _override(hass, entry, position=0)
    freezer.tick(timedelta(seconds=1))
    await _override(hass, entry, position=80)
    freezer.tick(timedelta(seconds=1))
    await _override(hass, entry, position=50)
    assert [c.data["position"] for c in sent] == [0, 80, 50]
    await _report_positions(hass, freezer, (95, 75))  # passes 80, heading for 0
    assert entry.runtime_data.override.source.value == "service"
    await _report_positions(hass, freezer, (80,))  # someone moves it up
    override = entry.runtime_data.override
    assert override.source.value == "manual"
    assert override.position == 80
