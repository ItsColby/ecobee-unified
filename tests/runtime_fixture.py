"""Shared real-Core registry, state, and manager fixture without test methods."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import Mock

from homeassistant import loader
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntries
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    EVENT_STATE_CHANGED,
    EVENT_STATE_REPORTED,
)
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed_exact

from custom_components.ecobee_unified.config_flow import EcobeeUnifiedConfigFlow
from custom_components.ecobee_unified.const import (
    CONF_MAPPINGS,
    DOMAIN,
    HOMEKIT_PAIR_SETTLE_SECONDS,
)
from custom_components.ecobee_unified.datapoints import DatapointManager
from custom_components.ecobee_unified.issue_ids import mapping_issue_id
from custom_components.ecobee_unified.manager import MappingManager
from custom_components.ecobee_unified.models import CommandStatus, MappingConfig


def unified_entry(**kwargs: Any) -> MockConfigEntry:
    """Build a current-schema entry for this integration."""
    return MockConfigEntry(
        domain=DOMAIN,
        version=EcobeeUnifiedConfigFlow.VERSION,
        minor_version=EcobeeUnifiedConfigFlow.MINOR_VERSION,
        **kwargs,
    )


def register_source(
    hass: HomeAssistant,
    platform: str,
    unique_id: str,
    *,
    device: bool = False,
    domain: str = "climate",
    physical_identity: str | None = None,
) -> er.RegistryEntry:
    """Register a source with the backend's native device identity when supplied."""
    source_entry = MockConfigEntry(domain=platform)
    source_entry.add_to_hass(hass)
    device_id = None
    if device:
        identifiers = {(platform, f"device_{unique_id}")}
        serial_number = None
        if platform == "homekit_controller":
            serial_number = physical_identity
        elif platform == "ecobee" and physical_identity:
            identifiers = {(platform, physical_identity)}
        device_id = (
            dr.async_get(hass)
            .async_get_or_create(
                config_entry_id=source_entry.entry_id,
                identifiers=identifiers,
                serial_number=serial_number,
            )
            .id
        )
    return er.async_get(hass).async_get_or_create(
        domain,
        platform,
        unique_id,
        config_entry=source_entry,
        device_id=device_id,
        suggested_object_id=unique_id,
    )


def datapoint_source(
    hass: HomeAssistant,
    platform: str,
    serial: str = "SENSORA",
    *,
    kind: str = "humidity",
    unit: str | None = "%",
    domain: str = "sensor",
    device: dr.DeviceEntry | None = None,
    unique_id: str | None = None,
    manufacturer: str = "ecobee",
) -> er.RegistryEntry:
    """Register a native datapoint source without publishing a state."""
    config = MockConfigEntry(domain=platform)
    config.add_to_hass(hass)
    if device is None:
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=config.entry_id,
            identifiers={(platform, serial)},
            serial_number=serial,
            manufacturer=manufacturer,
            model="EBERS41" if platform == "homekit_controller" else "Remote sensor",
        )
    return er.async_get(hass).async_get_or_create(
        domain,
        platform,
        unique_id or f"{serial}-{kind}",
        config_entry=config,
        device_id=device.id,
        original_device_class=kind,
        unit_of_measurement=unit,
    )


async def _open_reconfigure(
    hass: HomeAssistant, entry: MockConfigEntry
) -> dict[str, Any]:
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": entry.entry_id},
    )


async def datapoint_form(
    hass: HomeAssistant, entry: MockConfigEntry, edit_id: str | None = None
) -> dict[str, Any]:
    """Open the datapoint add form or select a saved row for editing."""
    flow = hass.config_entries.flow
    result = await _open_reconfigure(hass, entry)
    result = await flow.async_configure(
        result["flow_id"],
        {"next_step_id": "datapoint_edit" if edit_id else "datapoint_add"},
    )
    if edit_id:
        result = await flow.async_configure(
            result["flow_id"], {"datapoint_id": edit_id}
        )
    return result


class CoreRuntimeTestCase(unittest.IsolatedAsyncioTestCase):
    """Provide native fixtures and stop the manager before Core and storage."""

    def _capture_service(self, domain: str, *services: str) -> list[ServiceCall]:
        """Register recording handlers and return the list their calls fill."""

        calls: list[ServiceCall] = []

        async def capture(call: ServiceCall) -> None:
            calls.append(call)

        for service in services:
            self.hass.services.async_register(domain, service, capture)
        return calls

    def _assert_stopped(self, manager: MappingManager | None = None) -> None:
        """Check that stopped mappings reject refresh and retain no pending commands."""

        manager = manager or self.manager
        self.assertTrue(manager.commands.stopped)
        self.assertFalse(manager.reload.has_undispatched_tasks())
        self._assert_footprint_released(
            live_fixture_manager=manager is not self.manager
        )
        for mapping in manager.mappings:
            mapping_id = mapping.mapping_id
            try:
                snapshot = manager.snapshot(mapping_id)
            except KeyError:
                manager.refresh_mapping(mapping_id)
                with self.assertRaises(KeyError):
                    manager.snapshot(mapping_id)
            else:
                manager.refresh_mapping(mapping_id)
                self.assertIs(snapshot, manager.snapshot(mapping_id))
            self.assertIsNot(
                CommandStatus.PENDING, manager.commands.summary(mapping_id).status
            )

    async def _advance(self, seconds: float) -> None:
        """Fire real Core deadlines through the harness's virtual time change."""

        async_fire_time_changed_exact(
            self.hass, dt_util.utcnow() + timedelta(seconds=seconds)
        )
        await self.hass.async_block_till_done()

    @staticmethod
    def _scheduled_callback(
        schedule: Mock, seconds: float
    ) -> Callable[[datetime], None]:
        return next(
            call.args[2]
            for call in reversed(schedule.call_args_list)
            if call.args[1] == seconds
        )

    @staticmethod
    def _fire_deadline(callback: Callable[[datetime], None]) -> None:
        callback(dt_util.utcnow())

    async def _settle_temperature(self) -> None:
        await self._advance(HOMEKIT_PAIR_SETTLE_SECONDS + 0.01)

    async def _wait_for_admission_close(self, manager: MappingManager) -> None:
        async def closed() -> None:
            # Stop exposes no event to await.
            while not manager.commands.stopped:  # noqa: ASYNC110
                await asyncio.sleep(0)

        await asyncio.wait_for(closed(), 10)

    async def _prepare_frozen_pair(self) -> None:
        """Start near an agreeing value whose last precise change is old."""

        self.hass.states.async_set(
            self.homekit.entity_id, "heat", self._attributes(20.0)
        )
        self.hass.states.async_remove(self.homekit_temperature.entity_id)
        self.hass.states.async_set(
            self.homekit_temperature.entity_id,
            "20.04",
            {
                ATTR_DEVICE_CLASS: SensorDeviceClass.TEMPERATURE,
                ATTR_UNIT_OF_MEASUREMENT: "°C",
            },
            timestamp=(dt_util.utcnow() - timedelta(minutes=10)).timestamp(),
        )
        await self.hass.async_block_till_done()

    async def _record_unanswered_changes(self) -> None:
        """Deliver two old rounded changes to an active mapping."""

        for seconds, temperature in ((120, 21.0), (100, 22.0)):
            self.hass.states.async_set(
                self.homekit.entity_id,
                "heat",
                self._attributes(temperature),
                timestamp=(dt_util.utcnow() - timedelta(seconds=seconds)).timestamp(),
            )
            await asyncio.sleep(0)

    def _runtime_footprint(self) -> dict[str, int]:
        """Count the bus listeners a runtime can leak."""

        listeners = self.hass.bus.async_listeners()
        return {
            event_type: listeners.get(event_type, 0)
            for event_type in (
                EVENT_STATE_CHANGED,
                EVENT_STATE_REPORTED,
                er.EVENT_ENTITY_REGISTRY_UPDATED,
                dr.EVENT_DEVICE_REGISTRY_UPDATED,
            )
        }

    def _assert_footprint_released(self, *, live_fixture_manager: bool) -> None:
        """Fail when a stopped runtime left bus listeners behind.

        The fixture manager's own share stays expected while it still runs.
        """

        expected = dict(self._idle_footprint)
        if live_fixture_manager and not self.manager.commands.stopped:
            for key, value in self._running_footprint.items():
                expected[key] += value - self._idle_footprint[key]
        actual = self._runtime_footprint()
        self.assertEqual(expected, actual)

    def _assert_datapoints_stopped(self, datapoints: DatapointManager | None) -> None:
        assert datapoints is not None
        self.assertFalse(datapoints._running)
        self.assertFalse(datapoints._watch.entity_ids)
        self.assertIsNone(datapoints._report_unsub)
        self.assertIsNone(datapoints._timer)

    async def asyncSetUp(self) -> None:
        self._temp = self.enterContext(tempfile.TemporaryDirectory())
        self.hass = HomeAssistant(self._temp)
        self.hass.config_entries = ConfigEntries(self.hass, {})
        # The entity registry load waits for config entries to be initialized.
        await self.hass.config_entries.async_initialize()
        loader.async_setup(self.hass)
        # This bare hass bypasses enable_custom_integrations. Pytest prepends
        # the parent of the tests package, making custom_components importable
        # as a namespace package. Check that assumption before loading entries.
        await loader.async_get_integration(self.hass, DOMAIN)
        dr.async_setup(self.hass)
        await dr.async_load(self.hass, load_empty=True)
        await er.async_load(self.hass, load_empty=True)
        self.homekit = self._source(
            "homekit_controller",
            "hk_a",
            device=True,
            physical_identity="thermostat_a",
        )
        self.ecobee = self._source(
            "ecobee", "ec_a", device=True, physical_identity="thermostat_a"
        )
        homekit_entry = self.hass.config_entries.async_get_entry(
            self.homekit.config_entry_id
        )
        assert homekit_entry is not None
        registry = er.async_get(self.hass)
        self.homekit_preset = registry.async_get_or_create(
            "select",
            "homekit_controller",
            "hk_a_current_mode",
            config_entry=homekit_entry,
            device_id=self.homekit.device_id,
            suggested_object_id="hk_a_current_mode",
        )
        self.homekit_clear_hold = registry.async_get_or_create(
            "button",
            "homekit_controller",
            "hk_a_clear_hold",
            config_entry=homekit_entry,
            device_id=self.homekit.device_id,
            suggested_object_id="hk_a_clear_hold",
            translation_key="clear_hold",
        )
        self.hass.states.async_set(self.homekit_clear_hold.entity_id, "unknown")
        self.hass.states.async_set(
            self.homekit_preset.entity_id, "Home", {"options": ["Home", "Away"]}
        )
        ecobee_entry = self.hass.config_entries.async_get_entry(
            self.ecobee.config_entry_id
        )
        assert ecobee_entry is not None
        self.ecobee_aqi = registry.async_get_or_create(
            "sensor",
            "ecobee",
            "ec_a_air_quality_index",
            config_entry=ecobee_entry,
            device_id=self.ecobee.device_id,
            suggested_object_id="ec_a_air_quality_index",
        )
        self.hass.states.async_set(
            self.ecobee_aqi.entity_id,
            "42",
            {ATTR_DEVICE_CLASS: SensorDeviceClass.AQI},
        )
        self.homekit_temperature = registry.async_get_or_create(
            "sensor",
            "homekit_controller",
            "hk_a_current_temperature",
            config_entry=homekit_entry,
            device_id=self.homekit.device_id,
            suggested_object_id="hk_a_current_temperature",
            original_device_class=SensorDeviceClass.TEMPERATURE,
            unit_of_measurement="°C",
        )
        self.hass.states.async_set(
            self.homekit_temperature.entity_id,
            "20.04",
            {
                ATTR_DEVICE_CLASS: SensorDeviceClass.TEMPERATURE,
                ATTR_UNIT_OF_MEASUREMENT: "°C",
            },
        )
        self.ecobee_notify = registry.async_get_or_create(
            "notify",
            "ecobee",
            "ec_a_notify",
            config_entry=ecobee_entry,
            device_id=self.ecobee.device_id,
            suggested_object_id="ec_a_notify",
        )
        self.hass.states.async_set(self.ecobee_notify.entity_id, "unknown")
        self.mapping = MappingConfig(
            "mapping_a",
            "Zone A",
            self.homekit.id,
            self.ecobee.id,
            self.homekit_preset.id,
            self.homekit_clear_hold.id,
            self.ecobee_aqi.id,
        )
        self.manager = MappingManager(self.hass, "entry_a", (self.mapping,), {})
        self._idle_footprint = self._runtime_footprint()
        await self.manager.async_start()
        self._running_footprint = self._runtime_footprint()

    def _add_mapping_entry(self) -> MockConfigEntry:
        """Add the current-schema entry holding the fixture mapping."""
        entry = unified_entry(
            title="Ecobee Unified",
            unique_id=DOMAIN,
            data={CONF_MAPPINGS: [self.mapping.as_dict()]},
        )
        entry.add_to_hass(self.hass)
        return entry

    def _mapping_issue(self, mapping_id: str = "mapping_a") -> ir.IssueEntry | None:
        return ir.async_get(self.hass).async_get_issue(
            DOMAIN, mapping_issue_id(mapping_id)
        )

    async def asyncTearDown(self) -> None:
        await self.manager.async_stop()
        await self.hass.async_stop(force=True)

    async def _wait_for_fixture_event(
        self, task: asyncio.Task[Any], started: asyncio.Event
    ) -> None:
        """Report an early task result instead of waiting on its absent event."""
        waiter = asyncio.create_task(started.wait())
        try:
            done, _ = await asyncio.wait(
                (task, waiter), timeout=1, return_when=asyncio.FIRST_COMPLETED
            )
            if task in done:
                await task
                self.fail("Task completed before reaching the fixture event")
            self.assertIn(waiter, done, "Task did not reach the fixture event")
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

    async def _settle_fixture_tasks(self, *tasks: asyncio.Task[Any] | None) -> None:
        """Cancel and retrieve only the caller tasks created by a gated fixture."""
        owned = [task for task in tasks if task is not None]
        if not owned:
            return
        for task in owned:
            if not task.done():
                task.cancel()
        done, pending = await asyncio.wait(owned, timeout=1)
        for task in done:
            if not task.cancelled():
                task.exception()
        self.assertFalse(pending, "Fixture tasks did not settle")

    def _source(
        self,
        platform: str,
        unique_id: str,
        *,
        device: bool = False,
        domain: str = "climate",
        physical_identity: str | None = None,
    ) -> er.RegistryEntry:
        entry = register_source(
            self.hass,
            platform,
            unique_id,
            device=device,
            domain=domain,
            physical_identity=physical_identity,
        )
        attributes = self._attributes(20.0)
        if platform == "homekit_controller":
            attributes.pop("target_temp_step")
        self.hass.states.async_set(entry.entity_id, "heat", attributes)
        return entry

    @staticmethod
    def _attributes(temperature: float) -> dict[str, object]:
        return {
            "current_temperature": temperature,
            "humidity": 36,
            "min_humidity": 20,
            "max_humidity": 50,
            "temperature": 21.0,
            "hvac_action": "heating",
            "hvac_modes": ["off", "heat", "cool", "heat_cool"],
            "fan_mode": "auto",
            "fan_modes": ["auto", "on"],
            "supported_features": 385,
            "fan_min_on_time": 15,
            "equipment_running": "auxHeat1,fan",
            "min_temp": 7.0,
            "max_temp": 35.0,
            "target_temp_step": 0.5,
            "unit_of_measurement": "°C",
        }

    async def _open(self, entry: MockConfigEntry) -> dict[str, Any]:
        return await _open_reconfigure(self.hass, entry)

    async def _next(self, result: dict[str, Any], step: str) -> dict[str, Any]:
        return await self._submit(result, {"next_step_id": step})

    async def _submit(
        self, result: dict[str, Any], values: dict[str, Any]
    ) -> dict[str, Any]:
        return await self.hass.config_entries.flow.async_configure(
            result["flow_id"], values
        )

    async def _edit_row(
        self, entry: MockConfigEntry, datapoint_id: str
    ) -> dict[str, Any]:
        return await datapoint_form(self.hass, entry, edit_id=datapoint_id)
