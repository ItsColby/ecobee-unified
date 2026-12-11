"""Exact Home Assistant Core integration-contract tests."""

from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import probatio
import pytest
import yaml
from homeassistant import config_entries
from homeassistant.components.climate import ClimateEntity
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers import (
    issue_registry as ir,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed_exact,
)

from custom_components.ecobee_unified import async_migrate_entry
from custom_components.ecobee_unified.climate import EcobeeUnifiedClimate
from custom_components.ecobee_unified.config_flow import EcobeeUnifiedConfigFlow
from custom_components.ecobee_unified.const import (
    CONF_ADD_ANOTHER,
    CONF_ECOBEE_ENTITY,
    CONF_HOMEKIT_ENTITY,
    CONF_MAPPING_ID,
    CONF_MAPPINGS,
    DOMAIN,
    SIGNAL_SNAPSHOT_UPDATED,
)
from custom_components.ecobee_unified.issue_ids import mapping_issue_id
from custom_components.ecobee_unified.models import MappingConfig

from .runtime_fixture import CoreRuntimeTestCase, register_source, unified_entry

SERVICES_YAML = (
    Path(__file__).parents[1] / "custom_components" / "ecobee_unified" / "services.yaml"
)


class NativeActionTests(CoreRuntimeTestCase):
    async def test_native_action_names_are_trimmed_before_length_validation(
        self,
    ) -> None:
        assert self.ecobee.device_id is not None
        cases = (
            (
                "create_vacation",
                "vacation_name",
                12,
                {"cool_temp": 28, "heat_temp": 15},
            ),
            ("delete_vacation", "vacation_name", 12, {}),
            (
                "set_sensors_used_in_climate",
                "preset_mode",
                64,
                {"device_ids": [self.ecobee.device_id]},
            ),
        )
        calls = self._capture_service("ecobee", *(case[0] for case in cases))
        entry = unified_entry(
            unique_id=DOMAIN,
            data={CONF_MAPPINGS: [self.mapping.as_dict()]},
        )
        entry.add_to_hass(self.hass)
        self.assertTrue(await self.hass.config_entries.async_setup(entry.entry_id))
        await self.hass.async_block_till_done()
        try:
            unified_id = er.async_get(self.hass).async_get_entity_id(
                "climate", DOMAIN, self.mapping.mapping_id
            )
            assert unified_id is not None
            for service, field, limit, data in cases:
                with self.subTest(service=service):
                    name = "A" + "b" * (limit - 1)
                    calls.clear()
                    await self.hass.services.async_call(
                        DOMAIN,
                        service,
                        {"entity_id": unified_id, field: f"  {name}  ", **data},
                        blocking=True,
                    )
                    self.assertEqual(1, len(calls))
                    self.assertEqual(service, calls[0].service)
                    self.assertEqual(self.ecobee.entity_id, calls[0].data["entity_id"])
                    self.assertEqual(name, calls[0].data[field])

                    for invalid_name in ("   ", f"  {name}x  "):
                        calls.clear()
                        with self.assertRaises(probatio.Invalid):
                            await self.hass.services.async_call(
                                DOMAIN,
                                service,
                                {"entity_id": unified_id, field: invalid_name, **data},
                                blocking=True,
                            )
                        self.assertFalse(calls)

            state = self.hass.states.get(self.ecobee.entity_id)
            assert state is not None
            self.hass.states.async_set(
                self.ecobee.entity_id,
                state.state,
                dict(state.attributes) | {"climate_mode": "Away"},
            )
            await self.hass.async_block_till_done()
            calls.clear()
            await self.hass.services.async_call(
                DOMAIN,
                "set_sensors_used_in_climate",
                {"entity_id": unified_id, "device_ids": [self.ecobee.device_id]},
                blocking=True,
            )
            self.assertEqual(1, len(calls))
            self.assertEqual("Away", calls[0].data["preset_mode"])
        finally:
            self.assertTrue(await self.hass.config_entries.async_unload(entry.entry_id))


async def test_config_flow_creates_two_explicit_mappings(
    hass: HomeAssistant,
) -> None:
    hk_a, ec_a = _source_pair(hass, "a")
    hk_b, ec_b = _source_pair(hass, "b")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "mapping"

    wrong = register_source(hass, "demo", "wrong")
    hass.states.async_set(wrong.entity_id, "heat", _climate_attributes(20.0))
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "Zone A",
            CONF_HOMEKIT_ENTITY: wrong.entity_id,
            CONF_ECOBEE_ENTITY: ec_a.entity_id,
            CONF_ADD_ANOTHER: False,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"]["base"] == "invalid_homekit_controller_source"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "Zone A",
            CONF_HOMEKIT_ENTITY: hk_a.entity_id,
            CONF_ECOBEE_ENTITY: ec_a.entity_id,
            CONF_ADD_ANOTHER: True,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "mapping"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "  zone a  ",
            CONF_HOMEKIT_ENTITY: hk_b.entity_id,
            CONF_ECOBEE_ENTITY: ec_b.entity_id,
            CONF_ADD_ANOTHER: False,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "mapping"
    assert result["errors"]["base"] == "duplicate_mapping_name"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "Zone B",
            CONF_HOMEKIT_ENTITY: hk_b.entity_id,
            CONF_ECOBEE_ENTITY: ec_b.entity_id,
            CONF_ADD_ANOTHER: False,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(result["data"][CONF_MAPPINGS]) == 2
    assert (
        len({mapping[CONF_MAPPING_ID] for mapping in result["data"][CONF_MAPPINGS]})
        == 2
    )
    assert result["data"][CONF_MAPPINGS][0][CONF_HOMEKIT_ENTITY] == hk_a.id
    assert result["data"][CONF_MAPPINGS][1][CONF_ECOBEE_ENTITY] == ec_b.id


async def test_load_links_entities_to_source_devices_and_unloads_cleanly(
    hass: HomeAssistant,
    freezer: Any,
) -> None:
    now = datetime(2026, 9, 1, tzinfo=UTC)
    freezer.move_to(now)
    hk_a, ec_a = _source_pair(hass, "a")
    hk_b, ec_b = _source_pair(hass, "b")
    entry = _entry(
        hass,
        (
            _mapping("mapping_a", "Zone A", hk_a, ec_a),
            _mapping("mapping_b", "Zone B", hk_b, ec_b),
        ),
    )

    added: list[str] = []
    writes: list[str] = []
    native_added = ClimateEntity.async_added_to_hass
    native_write = EcobeeUnifiedClimate.async_write_ha_state

    async def track_added(entity: ClimateEntity) -> None:
        added.append(entity.entity_id)
        await native_added(entity)

    @callback
    def track_write(entity: EcobeeUnifiedClimate) -> None:
        writes.append(entity.entity_id)
        native_write(entity)

    with (
        patch.object(ClimateEntity, "async_added_to_hass", track_added),
        patch.object(EcobeeUnifiedClimate, "async_write_ha_state", track_write),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        registry = er.async_get(hass)
        unified_a = registry.async_get_entity_id("climate", DOMAIN, "mapping_a")
        unified_b = registry.async_get_entity_id("climate", DOMAIN, "mapping_b")
        assert unified_a is not None
        assert unified_b is not None
        assert registry.async_get(unified_a).device_id == hk_a.device_id
        assert registry.async_get(unified_b).device_id == hk_b.device_id
        assert sorted(added) == sorted([unified_a, unified_b])

        last_reported = {
            entity_id: hass.states.get(entity_id).last_reported
            for entity_id in (unified_a, unified_b)
        }
        quiet_time = now + timedelta(seconds=61)
        freezer.move_to(quiet_time)
        async_fire_time_changed_exact(hass, quiet_time)
        await hass.async_block_till_done()
        assert {
            entity_id: hass.states.get(entity_id).last_reported
            for entity_id in (unified_a, unified_b)
        } == last_reported

        writes.clear()
        async_dispatcher_send(hass, f"{SIGNAL_SNAPSHOT_UPDATED}_mapping_a")
        await hass.async_block_till_done()
        assert writes == [unified_a]
        writes.clear()
        async_dispatcher_send(hass, f"{SIGNAL_SNAPSHOT_UPDATED}_mapping_b")
        await hass.async_block_till_done()
        assert writes == [unified_b]

        source_device = dr.async_get(hass).async_get(hk_a.device_id)
        assert source_device is not None
        assert source_device.config_entry_id != entry.entry_id
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        writes.clear()
        async_dispatcher_send(hass, f"{SIGNAL_SNAPSHOT_UPDATED}_mapping_a")
        async_dispatcher_send(hass, f"{SIGNAL_SNAPSHOT_UPDATED}_mapping_b")
        await hass.async_block_till_done()
        assert writes == []


async def test_failed_platform_unload_keeps_the_manager_running(
    hass: HomeAssistant,
) -> None:
    hk, ec = _source_pair(hass, "a")
    entry = _entry(hass, (_mapping("mapping_a", "Zone A", hk, ec),))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    manager = entry.runtime_data.manager

    with (
        patch.object(hass.config_entries, "async_unload_platforms", return_value=False),
        patch.object(manager, "async_stop") as stop,
    ):
        assert not await hass.config_entries.async_unload(entry.entry_id)

    assert entry.state is ConfigEntryState.FAILED_UNLOAD
    assert entry.error_reason_translation_key == "unload_platforms_failed"
    stop.assert_not_called()
    await manager.async_stop()


class RecorderContractTests(CoreRuntimeTestCase):
    async def test_live_diagnostics_are_excluded_from_recorder_attributes(self) -> None:
        entry = self._add_mapping_entry()
        self.assertTrue(await self.hass.config_entries.async_setup(entry.entry_id))
        await self.hass.async_block_till_done()

        for domain, unique_id, excluded in (
            (
                "climate",
                "mapping_a",
                {
                    "action_reported_at",
                    "equipment_reported_at",
                    "active_comfort_sensors",
                    "advisories",
                    "command_confirmation",
                    "problem_reasons",
                },
            ),
            (
                "sensor",
                "mapping_a_equipment_stage",
                {"action_reported_at", "equipment_reported_at"},
            ),
            (
                "binary_sensor",
                "mapping_a_source_degraded",
                {"advisories", "problem_reasons", "source_health"},
            ),
        ):
            with self.subTest(unique_id):
                entity_id = er.async_get(self.hass).async_get_entity_id(
                    domain, DOMAIN, unique_id
                )
                assert entity_id is not None
                state = self.hass.states.get(entity_id)
                assert state is not None and state.state_info is not None
                self.assertLessEqual(
                    excluded, state.state_info["unrecorded_attributes"]
                )


async def test_rename_loss_fallback_recovery_and_removal_repair(
    hass: HomeAssistant,
) -> None:
    hk, ec = _source_pair(hass, "a")
    entry = _entry(hass, (_mapping("mapping_a", "Zone A", hk, ec),))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    manager = entry.runtime_data.manager
    assert manager.snapshot("mapping_a").current_temperature == 20.0

    registry = er.async_get(hass)
    registry.async_update_entity(hk.entity_id, new_entity_id="climate.zone_a_renamed")
    hass.states.async_set("climate.zone_a_renamed", "heat", _climate_attributes(20.5))
    await hass.async_block_till_done()
    assert manager.resolve_entity_id(hk.id) == "climate.zone_a_renamed"
    assert manager.snapshot("mapping_a").current_temperature == 20.5

    hass.states.async_set("climate.zone_a_renamed", "unavailable", {})
    await hass.async_block_till_done()
    fallback = manager.snapshot("mapping_a")
    assert fallback.available
    assert not fallback.homekit_writable
    assert fallback.provenance["current_temperature"] == "ecobee"

    hass.states.async_set("climate.zone_a_renamed", "heat", _climate_attributes(19.5))
    await hass.async_block_till_done()
    recovered = manager.snapshot("mapping_a")
    assert recovered.homekit_writable
    assert recovered.current_temperature == 19.5

    registry.async_remove("climate.zone_a_renamed")
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, mapping_issue_id("mapping_a"))
    assert issue is not None


@pytest.mark.parametrize("selection", ["explicit_split", "partial_fallback"])
async def test_serialized_climate_withholds_conflicting_range_and_recovers(
    hass: HomeAssistant, selection: str
) -> None:
    sources = {zone: _source_pair(hass, zone) for zone in ("a", "b")}
    local_attributes = _climate_attributes(20.0) | {
        "target_temp_low": 24.0,
        "supported_features": 387,
    }
    if selection == "explicit_split":
        local_attributes["target_temp_high"] = 26.0
    cloud_attributes = _climate_attributes(20.5) | {
        "target_temp_low": 18.0,
        "target_temp_high": 27.0,
    }
    for hk, ec in sources.values():
        hass.states.async_set(hk.entity_id, "heat_cool", local_attributes)
        hass.states.async_set(ec.entity_id, "heat_cool", cloud_attributes)
    entry = _entry(
        hass,
        tuple(
            _mapping(f"mapping_{zone}", f"Zone {zone.upper()}", hk, ec)
            for zone, (hk, ec) in sources.items()
        ),
    )
    if selection == "explicit_split":
        hass.config_entries.async_update_entry(
            entry,
            options={
                "read_policies": {
                    f"mapping_{zone}": {"target_temperature_high": "ecobee_only"}
                    for zone in sources
                }
            },
        )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    for zone, (_, ec) in sources.items():
        unified = registry.async_get_entity_id("climate", DOMAIN, f"mapping_{zone}")
        assert unified is not None
        initial = hass.states.get(unified)
        assert initial is not None
        assert initial.attributes["target_temp_low"] == 24.0
        assert initial.attributes["target_temp_high"] == 27.0

        hass.states.async_set(
            ec.entity_id,
            "heat_cool",
            cloud_attributes | {"target_temp_high": 20.0},
        )
        await hass.async_block_till_done()
        conflict = hass.states.get(unified)
        assert conflict is not None
        assert conflict.state == "heat_cool"
        assert conflict.attributes["target_temp_low"] is None
        assert conflict.attributes["target_temp_high"] is None
        assert conflict.attributes["current_temperature"] == 20.0
        assert conflict.attributes["temperature"] == 21.0
        assert (
            "target_temperature_range_conflict"
            in conflict.attributes["problem_reasons"]
        )
        assert (
            conflict.attributes["selected_sources"]["target_temperature_low"]
            == "homekit"
        )
        assert (
            conflict.attributes["selected_sources"]["target_temperature_high"]
            == "ecobee"
        )
        other_zone = "b" if zone == "a" else "a"
        other_unified = registry.async_get_entity_id(
            "climate", DOMAIN, f"mapping_{other_zone}"
        )
        assert other_unified is not None
        other_state = hass.states.get(other_unified)
        assert other_state is not None
        assert other_state.attributes["target_temp_low"] == 24.0
        assert other_state.attributes["target_temp_high"] == 27.0

        hass.states.async_set(ec.entity_id, "heat_cool", cloud_attributes)
        await hass.async_block_till_done()
        recovered = hass.states.get(unified)
        assert recovered is not None
        assert recovered.attributes["target_temp_low"] == 24.0
        assert recovered.attributes["target_temp_high"] == 27.0
        assert (
            "target_temperature_range_conflict"
            not in recovered.attributes["problem_reasons"]
        )


async def test_actions_exist_before_any_entry_loads(hass: HomeAssistant) -> None:
    """Actions validate and report a missing target instead of being unknown."""

    assert await async_setup_component(hass, DOMAIN, {})
    assert not hass.config_entries.async_entries(DOMAIN)
    for service in yaml.safe_load(SERVICES_YAML.read_text(encoding="utf-8")):
        assert hass.services.has_service(DOMAIN, service)

    await hass.services.async_call(
        DOMAIN,
        "delete_vacation",
        {"entity_id": "climate.missing", "vacation_name": "Trip"},
        blocking=True,
    )


async def test_vendor_action_services_target_unified_climate_once(
    hass: HomeAssistant,
) -> None:
    hk, ec = _source_pair(hass, "a")
    entry = _entry(hass, (_mapping("mapping_a", "Zone A", hk, ec),))
    calls = []

    async def capture(call) -> None:
        calls.append(call)

    hass.services.async_register("ecobee", "set_occupancy_modes", capture)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    unified = registry.async_get_entity_id("climate", DOMAIN, "mapping_a")
    assert unified is not None

    await hass.services.async_call(
        DOMAIN,
        "set_occupancy_modes",
        {"entity_id": unified, "auto_away": True},
        blocking=True,
    )
    assert len(calls) == 1
    assert calls[0].domain == "ecobee"
    assert calls[0].service == "set_occupancy_modes"
    assert dict(calls[0].data) == {
        "entity_id": ec.entity_id,
        "auto_away": True,
    }


@pytest.mark.parametrize("platform", ["climate", "button", "number", "notify"])
@pytest.mark.parametrize("cancel_first", [False, True])
async def test_native_service_dispatch_keeps_mappings_independent(
    hass: HomeAssistant, platform: str, cancel_first: bool
) -> None:
    """Core dispatch must not hold one thermostat behind another's writer."""
    registry = er.async_get(hass)
    mappings = []
    writers = {}
    for zone in ("a", "b"):
        hk, ec = _source_pair(hass, zone)
        hass.states.async_set(
            ec.entity_id, "heat", _climate_attributes(20.0) | {"fan_min_on_time": 15}
        )
        mapping = _mapping(f"mapping_{zone}", f"Zone {zone.upper()}", hk, ec)
        if platform in {"button", "notify"}:
            source = hk if platform == "button" else ec
            optional = registry.async_get_or_create(
                platform,
                source.platform,
                f"{zone}_{platform}",
                config_entry=hass.config_entries.async_get_entry(
                    source.config_entry_id
                ),
                device_id=source.device_id,
            )
            hass.states.async_set(optional.entity_id, "unknown")
            mapping = replace(
                mapping,
                **{
                    "homekit_clear_hold_entity"
                    if platform == "button"
                    else "ecobee_notify_entity": optional.id
                },
            )
            writers[zone] = optional.entity_id
        else:
            writers[zone] = hk.entity_id if platform == "climate" else ec.entity_id
        mappings.append(mapping)
    entry = _entry(hass, tuple(mappings))

    async def vendor_writer(_call) -> None:
        pass

    hass.services.async_register("ecobee", "set_fan_min_on_time", vendor_writer)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    service, data, suffix = {
        "climate": ("set_temperature", {"temperature": 22}, ""),
        "button": ("press", {}, "_resume_program"),
        "number": ("set_value", {"value": 20}, "_minimum_fan_runtime"),
        "notify": ("send_message", {"message": "Example"}, "_notification"),
    }[platform]
    targets = {
        zone: registry.async_get_entity_id(platform, DOMAIN, f"mapping_{zone}{suffix}")
        for zone in writers
    }
    assert all(targets.values())
    first_started = asyncio.Event()
    release = asyncio.Event()
    other_started = asyncio.Event()
    calls = []
    native_call = hass.services.async_call

    async def dispatch(_registry, domain, action, service_data=None, **kwargs):
        target = (service_data or {}).get("entity_id") or (
            kwargs.get("target") or {}
        ).get("entity_id")
        if target in writers.values():
            calls.append(target)
            if target == writers["a"] and calls.count(target) == 1:
                first_started.set()
                await release.wait()
            if target == writers["b"]:
                other_started.set()
            return None
        return await native_call(domain, action, service_data, **kwargs)

    async def command(zone):
        await hass.services.async_call(
            platform, service, data | {"entity_id": targets[zone]}, blocking=True
        )

    tasks = []
    with patch.object(type(hass.services), "async_call", dispatch):
        try:
            tasks.append(asyncio.create_task(command("a")))
            await asyncio.wait_for(first_started.wait(), 2)
            tasks.extend(
                [asyncio.create_task(command("a")), asyncio.create_task(command("b"))]
            )
            await asyncio.wait_for(other_started.wait(), 2)
            assert calls == [writers["a"], writers["b"]]
            if cancel_first:
                tasks[0].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await tasks[0]
            else:
                release.set()
                await tasks[0]
            await asyncio.wait_for(asyncio.gather(*tasks[1:]), 2)
            assert calls == [writers["a"], writers["b"], writers["a"]]
        finally:
            release.set()
            # Let Core's queued service coroutines finish after a failed assertion.
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 2)


@pytest.mark.parametrize("schema", ["future_major", "old_minor"])
async def test_native_setup_rejects_unsupported_schema_without_writes(
    hass: HomeAssistant, schema: str
) -> None:
    version = EcobeeUnifiedConfigFlow.VERSION + (schema == "future_major")
    minor = EcobeeUnifiedConfigFlow.MINOR_VERSION - (schema == "old_minor")
    homekit, ecobee = _source_pair(hass, "a")
    mapping = _mapping("mapping_a", "Zone A", homekit, ecobee)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=version,
        minor_version=minor,
        data={CONF_MAPPINGS: [mapping.as_dict()], "future": "preserve"},
        options={"policy": "preserve"},
    )
    original_data = deepcopy(dict(entry.data))
    original_options = deepcopy(dict(entry.options))
    entry.add_to_hass(hass)
    with patch(
        "custom_components.ecobee_unified.async_migrate_entry",
        wraps=async_migrate_entry,
    ) as migrate:
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR
    if schema == "future_major":
        migrate.assert_not_called()
    else:
        migrate.assert_awaited_once()
        assert entry.error_reason_translation_key == "unsupported_entry_version"
    assert entry.data == original_data
    assert entry.options == original_options
    assert (entry.version, entry.minor_version) == (version, minor)


def test_climate_provides_no_deprecated_temperature_members(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Core reports a subclass still providing a legacy temperature member."""

    with caplog.at_level(logging.WARNING):
        type(
            "ClimateProbe",
            (EcobeeUnifiedClimate,),
            {"__module__": "custom_components.ecobee_unified.probe"},
        )
    assert "provides the deprecated" not in caplog.text


async def test_climate_publishes_native_temperatures_in_system_unit(
    hass: HomeAssistant,
) -> None:
    """Sources report in the system unit; the native values publish unchanged."""

    hass.config.units = US_CUSTOMARY_SYSTEM
    hk, ec = _source_pair(hass, "a")
    attributes = _climate_attributes(68.0) | {
        "temperature": 70.0,
        "target_temp_low": 64.0,
        "target_temp_high": 75.0,
        "min_temp": 45.0,
        "max_temp": 95.0,
        "target_temp_step": 1.0,
        "supported_features": 387,
        "unit_of_measurement": "°F",
    }
    hass.states.async_set(hk.entity_id, "heat_cool", attributes)
    hass.states.async_set(ec.entity_id, "heat_cool", attributes)
    entry = _entry(hass, (_mapping("mapping_a", "Zone A", hk, ec),))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    unified = er.async_get(hass).async_get_entity_id("climate", DOMAIN, "mapping_a")
    assert unified is not None
    state = hass.states.get(unified)
    assert state is not None
    assert state.attributes["temperature_unit"] == "°F"
    assert state.attributes["current_temperature"] == 68.0
    assert state.attributes["temperature"] == 70.0
    assert state.attributes["target_temp_low"] == 64.0
    assert state.attributes["target_temp_high"] == 75.0
    assert state.attributes["min_temp"] == 45.0
    assert state.attributes["max_temp"] == 95.0


def _source_pair(
    hass: HomeAssistant, zone: str
) -> tuple[er.RegistryEntry, er.RegistryEntry]:
    homekit = register_source(
        hass,
        "homekit_controller",
        f"hk_{zone}",
        device=True,
        physical_identity=f"thermostat_{zone}",
    )
    ecobee = register_source(
        hass,
        "ecobee",
        f"ec_{zone}",
        device=True,
        physical_identity=f"thermostat_{zone}",
    )
    for entity in (homekit, ecobee):
        hass.states.async_set(entity.entity_id, "heat", _climate_attributes(20.0))
    return homekit, ecobee


def _climate_attributes(temperature: float) -> dict[str, object]:
    return {
        "current_temperature": temperature,
        "temperature": 21.0,
        "hvac_action": "heating",
        "hvac_modes": ["off", "heat", "cool", "heat_cool"],
        "fan_mode": "auto",
        "fan_modes": ["auto", "on"],
        "supported_features": 385,
        "min_temp": 7.0,
        "max_temp": 35.0,
        "target_temp_step": 0.5,
        "unit_of_measurement": "°C",
    }


def _mapping(
    mapping_id: str,
    name: str,
    homekit: er.RegistryEntry,
    ecobee: er.RegistryEntry,
) -> MappingConfig:
    return MappingConfig(mapping_id, name, homekit.id, ecobee.id)


def _entry(hass: HomeAssistant, mappings: tuple[MappingConfig, ...]) -> MockConfigEntry:
    entry = unified_entry(
        title="Ecobee Unified",
        unique_id=DOMAIN,
        data={CONF_MAPPINGS: [mapping.as_dict() for mapping in mappings]},
    )
    entry.add_to_hass(hass)
    return entry
