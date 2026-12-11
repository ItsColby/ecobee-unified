"""Native config-entry cancellation releases a partially started manager."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock, patch

from homeassistant import setup as ha_setup
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, EntityStateAttribute
from homeassistant.core import ServiceCall
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ecobee_unified import async_setup_entry, async_unload_entry
from custom_components.ecobee_unified import manager as manager_module
from custom_components.ecobee_unified import source_watch as source_watch_module
from custom_components.ecobee_unified.const import (
    CONF_DATAPOINTS,
    CONF_MAPPINGS,
    DOMAIN,
    HOMEKIT_PAIR_SETTLE_SECONDS,
)
from custom_components.ecobee_unified.datapoints import (
    DatapointConfig,
    DatapointManager,
    SourceBinding,
)
from custom_components.ecobee_unified.manager import MappingManager
from custom_components.ecobee_unified.models import CommandStatus
from custom_components.ecobee_unified.source_watch import SourceWatch

from .runtime_fixture import CoreRuntimeTestCase, unified_entry


class SetupLifecycleTests(CoreRuntimeTestCase):
    """Exercise cancellation through native config-entry setup."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.manager.async_stop()
        self.assertTrue(await async_setup_component(self.hass, DOMAIN, {}))

    async def test_duplicate_saved_identities_do_not_start_or_remove_entities(
        self,
    ) -> None:
        """Ambiguous persistence must not select a writer or prune prior outputs."""
        row = self.mapping.as_dict()
        entry = unified_entry(
            data={CONF_MAPPINGS: [row, row | {"name": "Repeated identity"}]}
        )
        entry.add_to_hass(self.hass)
        original = deepcopy(dict(entry.data))
        registry = er.async_get(self.hass)
        prior = registry.async_get_or_create(
            "sensor", DOMAIN, "prior_output", config_entry=entry
        )
        with (
            patch.object(MappingManager, "async_start") as start,
            patch.object(self.hass.config_entries, "async_forward_entry_setups"),
            self.assertRaises(ConfigEntryError) as raised,
        ):
            await async_setup_entry(self.hass, entry)
        self.assertEqual("duplicate_mapping_identity", raised.exception.translation_key)
        self.assertEqual(original, entry.data)
        self.assertIsNotNone(registry.async_get(prior.entity_id))
        start.assert_not_called()

    async def test_cancel_during_forward_with_mismatch_deadline(self) -> None:
        await self._cancel_setup("mismatch")

    async def test_cancel_during_forward_with_settle_deadline(self) -> None:
        await self._cancel_setup("settle")

    async def test_unload_fences_datapoints_before_draining_reload(self) -> None:
        """A source reload cannot leave datapoint listeners live during unload."""
        await self._check_datapoint_cleanup("unload")

    async def test_failed_setup_fences_datapoints_before_draining_reload(self) -> None:
        """Failed setup fences datapoints even when a source reload is still running."""
        await self._check_datapoint_cleanup("failure")

    async def test_cancelled_setup_fences_datapoints_before_draining_reload(
        self,
    ) -> None:
        """Cancellation during cleanup cannot strand datapoint listeners."""
        await self._check_datapoint_cleanup("cancel")

    def _entry_with_datapoint(self, *, precise: bool = False) -> MockConfigEntry:
        datapoint = DatapointConfig(
            datapoint_id="temperature",
            name="Temperature",
            kind="temperature",
            unit="°C",
            semantic="physical_temperature",
            sources=(
                SourceBinding(self.homekit_temperature.id),
                SourceBinding(self.ecobee.id, "current_temperature"),
            ),
        )
        mapping = (
            replace(
                self.mapping, homekit_temperature_entity=self.homekit_temperature.id
            )
            if precise
            else self.mapping
        )
        entry = unified_entry(
            data={
                CONF_MAPPINGS: [mapping.as_dict()],
                CONF_DATAPOINTS: [datapoint.as_dict()],
            }
        )
        entry.add_to_hass(self.hass)
        return entry

    async def _check_datapoint_cleanup(self, phase: str) -> None:
        await self._prepare_frozen_pair()
        entry = self._entry_with_datapoint(precise=True)
        release = asyncio.Event()
        dispatched = asyncio.Event()
        forward_wait = asyncio.Event()
        source_id = self.homekit.config_entry_id
        assert source_id is not None
        reload_task = None
        lifecycle = None

        async def reload_source(_entry_id: str) -> bool:
            dispatched.set()
            await release.wait()
            return False

        async def dispatch_reload() -> None:
            nonlocal reload_task
            manager = entry.runtime_data.manager
            await self._record_unanswered_changes()
            manager.refresh_mapping(self.mapping.mapping_id)
            with patch.object(self.hass.config_entries, "async_reload", reload_source):
                reload_task = asyncio.create_task(
                    manager.reload.async_repair(self.mapping.mapping_id, source_id)
                )
                await self._wait_for_fixture_event(reload_task, dispatched)

        async def forward(*_args: object) -> None:
            await dispatch_reload()
            if phase == "failure":
                raise RuntimeError("forwarding failed")
            await forward_wait.wait()

        try:
            if phase == "unload":
                self.assertTrue(
                    await self.hass.config_entries.async_setup(entry.entry_id)
                )
                await dispatch_reload()
                lifecycle = asyncio.create_task(
                    self.hass.config_entries.async_unload(entry.entry_id)
                )
            else:
                with patch.object(
                    self.hass.config_entries, "async_forward_entry_setups", forward
                ):
                    lifecycle = asyncio.create_task(
                        self.hass.config_entries.async_setup(entry.entry_id)
                    )
                    await self._wait_for_fixture_event(lifecycle, dispatched)
                    if phase == "cancel":
                        lifecycle.cancel()
                    await self._wait_for_admission_close(entry.runtime_data.manager)
                    self._assert_datapoints_stopped(entry.runtime_data.datapoints)
                    if phase == "cancel":
                        lifecycle.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await lifecycle
                    else:
                        release.set()
                        self.assertFalse(await lifecycle)
                return
            await self._wait_for_admission_close(entry.runtime_data.manager)
            self._assert_datapoints_stopped(entry.runtime_data.datapoints)
            lifecycle.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await lifecycle
        finally:
            release.set()
            forward_wait.set()
            await self._settle_fixture_tasks(lifecycle, reload_task)
            self.manager = entry.runtime_data.manager
            if entry.runtime_data.datapoints is not None:
                await entry.runtime_data.datapoints.async_stop()

    async def test_datapoint_stop_error_still_closes_mapping_admission(self) -> None:
        """A failing datapoint cleanup cannot leave the mapping manager active."""
        for error in (RuntimeError("stop failed"), asyncio.CancelledError()):
            with self.subTest(error=type(error).__name__):
                entry = self._entry_with_datapoint()
                with patch.object(
                    self.hass.config_entries, "async_forward_entry_setups"
                ):
                    await async_setup_entry(self.hass, entry)
                self.manager = entry.runtime_data.manager
                with (
                    patch.object(
                        self.hass.config_entries, "async_unload_platforms_or_raise"
                    ),
                    patch.object(DatapointManager, "async_stop", side_effect=error),
                    self.assertRaises(type(error)),
                ):
                    await async_unload_entry(self.hass, entry)
                self.assertTrue(self.manager.commands.stopped)
                await entry.runtime_data.datapoints.async_stop()
                self._assert_stopped(self.manager)

    async def _cancel_gated_sensor_setup(self, gate, *, cold: bool):
        """Cancel an entry setup held at the sensor platform; return its old state.

        `gate(pending, release, sensor_task)` returns the patch context that
        holds sensor setup (`sensor_task` is a one-item list the gate fills).
        """
        entry = unified_entry(
            title="Ecobee Unified",
            unique_id=DOMAIN,
            data={CONF_MAPPINGS: [self.mapping.as_dict()]},
        )
        entry.add_to_hass(self.hass)
        pending = asyncio.Event()
        release = asyncio.Event()
        selected: set[str] = set()
        sensor_task: list[asyncio.Task] = []
        with (
            patch.object(
                self.hass.config_entries,
                "async_forward_entry_setups",
                self._sensor_last_forward(selected),
            ),
            gate(pending, release, sensor_task),
        ):
            setup = asyncio.create_task(
                self.hass.config_entries.async_setup(entry.entry_id)
            )
            try:
                await asyncio.wait_for(pending.wait(), 10)
                self.assertIn("sensor", selected)
                if cold:
                    self.assertNotIn("sensor", self.hass.config.components)
                    self.assertTrue(
                        selected - {"sensor"} <= self.hass.config.components
                    )
                else:
                    self.assertTrue(selected <= self.hass.config.components)
                old_manager = entry.runtime_data.manager
                self.manager = old_manager
                old_platforms, old_entities = self._entry_platforms_and_entities(entry)
                self.assertIn("climate", old_platforms)
                self.assertTrue(old_entities)
                self.assertTrue(all(self.hass.states.get(key) for key in old_entities))
                await self._cancel_setup_and_assert_cleanup(
                    entry,
                    setup,
                    sensor_task[0],
                    old_manager,
                    old_platforms,
                    old_entities,
                )
            finally:
                await self._release_setup(entry, setup, release)
        return entry, old_manager, old_platforms, old_entities

    async def test_cancel_after_platform_load_then_retry(self) -> None:
        """Entry cancellation releases ownership and retries after global setup."""

        def gate(pending, release, sensor_task):
            async def sensor_setup(*_args) -> None:
                sensor_task.append(asyncio.current_task())
                pending.set()
                await release.wait()

            return patch(
                "homeassistant.components.sensor.async_setup_entry", sensor_setup
            )

        (
            entry,
            old_manager,
            _old_platforms,
            old_entities,
        ) = await self._cancel_gated_sensor_setup(gate, cold=False)

        self.assertTrue(
            await asyncio.wait_for(
                self.hass.config_entries.async_reload(entry.entry_id), 10
            )
        )
        await self._async_drain_entry_tasks(entry)
        self.assertEqual(ConfigEntryState.LOADED, entry.state)
        self.assertFalse(entry.setup_lock.locked())
        new_manager = entry.runtime_data.manager
        self.manager = new_manager
        self.assertIsNot(new_manager, old_manager)
        self.assertFalse(new_manager.commands.stopped)
        new_platforms, new_entities = self._entry_platforms_and_entities(entry)
        for entity_id, old_entity in old_entities.items():
            entity = new_entities.get(entity_id)
            self.assertIsNotNone(entity)
            self.assertIsNot(entity, old_entity)
            self.assertIs(entity._manager, new_manager)
            self.assertIsNotNone(self.hass.states.get(entity_id))
        registry = er.async_get(self.hass)
        self.assertTrue(all(registry.async_get(key) for key in old_entities))
        self.assertTrue(
            await asyncio.wait_for(
                self.hass.config_entries.async_unload(entry.entry_id), 10
            )
        )
        await self._async_drain_entry_tasks(entry)
        self._assert_entry_cleanup(entry, new_manager, new_platforms, new_entities)

    async def test_cancel_cold_global_setup_releases_entry_ownership(self) -> None:
        """Pinned Core retains a cancelled global future; entry cleanup still holds."""
        native_deps_reqs = ha_setup.async_process_deps_reqs

        def gate(pending, release, sensor_task):
            async def deps_reqs(hass, config, integration) -> None:
                if integration.domain == "sensor":
                    sensor_task.append(asyncio.current_task())
                    pending.set()
                    await release.wait()
                await native_deps_reqs(hass, config, integration)

            return patch("homeassistant.setup.async_process_deps_reqs", deps_reqs)

        (
            entry,
            old_manager,
            old_platforms,
            old_entities,
        ) = await self._cancel_gated_sensor_setup(gate, cold=True)

        # Both patches are removed: exercise Core's cached failure and the
        # integration's ordinary concurrent forwarding on the failed retry.
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(async_setup_component(self.hass, "sensor", {}), 10)
        self.assertNotIn("sensor", self.hass.config.components)
        self.assertFalse(
            await asyncio.wait_for(
                self.hass.config_entries.async_reload(entry.entry_id), 10
            )
        )
        await self._async_drain_entry_tasks(entry)
        self.assertEqual(ConfigEntryState.SETUP_ERROR, entry.state)
        new_manager = entry.runtime_data.manager
        self.manager = new_manager
        self.assertIsNot(new_manager, old_manager)
        self._assert_entry_cleanup(entry, new_manager, old_platforms, old_entities)

    def _sensor_last_forward(self, selected: set[str]):
        """Wrap native forwarding so the sensor platform loads after the others."""
        native_forward = self.hass.config_entries.async_forward_entry_setups

        async def forward(config_entry, platforms) -> None:
            selected.update(platforms)
            await native_forward(
                config_entry,
                [platform for platform in platforms if platform != "sensor"],
            )
            await native_forward(config_entry, ["sensor"])

        return forward

    def _entry_platforms_and_entities(self, entry: MockConfigEntry):
        """Return the entry's loaded entity platforms and their entities."""
        platforms = {
            domain: component._platforms[entry.entry_id]
            for domain, component in self.hass.data["entity_components"].items()
            if entry.entry_id in component._platforms
        }
        entities = {
            entity_id: entity
            for platform in platforms.values()
            for entity_id, entity in platform.entities.items()
        }
        return platforms, entities

    async def _cancel_setup_and_assert_cleanup(
        self, entry, setup, sensor_task, old_manager, old_platforms, old_entities
    ) -> None:
        """Cancel a gated setup and assert the entry released everything."""
        setup.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(setup, 10)
        await self._async_drain_entry_tasks(entry)
        self.assertEqual(ConfigEntryState.SETUP_ERROR, entry.state)
        self.assertTrue(sensor_task.cancelled())
        self._assert_entry_cleanup(entry, old_manager, old_platforms, old_entities)

    async def _release_setup(self, entry, setup, release) -> None:
        """Unblock and drain a gated setup, whatever the test body did."""
        setup.cancel()
        release.set()
        await asyncio.wait_for(asyncio.gather(setup, return_exceptions=True), 10)
        await self._async_drain_entry_tasks(entry)

    async def _async_drain_entry_tasks(self, entry: MockConfigEntry) -> None:
        """Drain native forward tasks as well as HA-tracked work without retries."""
        # Core creates eager forwarding tasks outside HA's tracked task sets.
        prefixes = tuple(
            f"config entry forward {action} {entry.title} {entry.domain} {entry.entry_id} "
            for action in ("setup", "unload")
        )
        failures = []
        async with asyncio.timeout(10):
            while True:
                # Keep references before yielding: an untracked forward can
                # finish during HA's drain and disappear from all_tasks().
                pending = {
                    task
                    for task in asyncio.all_tasks()
                    if task.get_name().startswith(prefixes)
                }
                await self.hass.async_block_till_done()
                pending.update(
                    task
                    for task in asyncio.all_tasks()
                    if task.get_name().startswith(prefixes)
                )
                if not pending:
                    self.assertFalse(failures)
                    return
                outcomes = await asyncio.gather(*pending, return_exceptions=True)
                failures.extend(
                    outcome
                    for outcome in outcomes
                    if isinstance(outcome, BaseException)
                )

    def _assert_entry_cleanup(
        self,
        entry: MockConfigEntry,
        manager: MappingManager,
        platforms: dict[str, EntityPlatform],
        entities: dict[str, Entity],
    ) -> None:
        """Check complete entry ownership before teardown or any manual unload."""
        self.assertFalse(entry.setup_lock.locked())
        self.assertTrue(manager.commands.stopped)
        self._assert_stopped(manager)
        components = self.hass.data["entity_components"].values()
        for component in components:
            self.assertNotIn(entry.entry_id, component._platforms)
        for platform in platforms.values():
            self.assertFalse(platform.entities)
        rows = {
            row.entity_id: row
            for row in er.async_entries_for_config_entry(
                er.async_get(self.hass), entry.entry_id
            )
        }
        for entity_id, entity in entities.items():
            self.assertIn(entity_id, rows, entity_id)
            self.assertIsNotNone(entity.registry_entry, entity_id)
            self.assertEqual(entity.registry_entry.id, rows[entity_id].id, entity_id)
        for entity_id, row in rows.items():
            self.assertEqual(entry.entry_id, row.config_entry_id, entity_id)
            for component in components:
                self.assertIsNone(component.get_entity(entity_id), entity_id)
            if (state := self.hass.states.get(entity_id)) is not None:
                # Core preserves an unavailable placeholder for registry entries.
                self.assertEqual(STATE_UNAVAILABLE, state.state, entity_id)
                self.assertIs(
                    state.attributes[EntityStateAttribute.RESTORED], True, entity_id
                )
                self.assertFalse(row.disabled, entity_id)

    async def test_rollback_error_preserves_setup_error_and_stops_manager(self) -> None:
        """Failed platform rollback cannot hide the setup result or retain the manager."""
        for error in (RuntimeError("forwarding failed"), asyncio.CancelledError()):
            with self.subTest(error=type(error).__name__):
                entry = unified_entry(
                    data={CONF_MAPPINGS: [self.mapping.as_dict()]},
                )
                entry.add_to_hass(self.hass)
                with (
                    patch.object(
                        self.hass.config_entries,
                        "async_forward_entry_setups",
                        side_effect=error,
                    ),
                    patch.object(
                        self.hass.config_entries,
                        "async_unload_platforms",
                        side_effect=RuntimeError("rollback failed"),
                    ),
                    self.assertRaises(type(error)) as raised,
                ):
                    await async_setup_entry(self.hass, entry)
                self.assertIs(raised.exception, error)
                self.assertTrue(entry.runtime_data.manager.commands.stopped)
                self._assert_stopped(entry.runtime_data.manager)

    async def _cancel_setup(self, deadline: str) -> None:
        mapping = replace(
            self.mapping,
            homekit_temperature_entity=self.homekit_temperature.id,
        )
        if deadline == "mismatch":
            self.hass.states.async_set(
                self.homekit.entity_id,
                "heat",
                self._attributes(21.0),
            )
        entry = unified_entry(
            title="Ecobee Unified",
            unique_id=DOMAIN,
            data={CONF_MAPPINGS: [mapping.as_dict()]},
        )
        entry.add_to_hass(self.hass)
        native_cleanup = Mock(return_value=None)
        entry.async_on_unload(native_cleanup)
        reached = asyncio.Event()
        blocked = asyncio.Event()

        async def forward(*_args: object) -> None:
            reached.set()
            await blocked.wait()

        async def write(_call: ServiceCall) -> None:
            """A local fixture writer accepts without generating confirmation."""

        self.hass.services.async_register("climate", "set_temperature", write)
        deadlines = []
        subscriptions = []
        bus_class = type(self.hass.bus)

        def schedule(hass, delay, action):
            cancel = Mock()
            deadlines.append((delay, cancel))
            return cancel

        def capture_subscription(subscribe):
            def subscribe_with_record(*args, **kwargs):
                cancel = Mock(wraps=subscribe(*args, **kwargs))
                subscriptions.append(cancel)
                return cancel

            return subscribe_with_record

        registry_listeners: list[str] = []
        listen = bus_class.async_listen

        def capture_registry_listener(bus, event_type, listener, *args, **kwargs):
            cancel = listen(bus, event_type, listener, *args, **kwargs)
            if isinstance(getattr(listener, "__self__", None), SourceWatch):
                cancel = Mock(wraps=cancel)
                subscriptions.append(cancel)
                registry_listeners.append(event_type)
            return cancel

        with (
            patch.object(
                self.hass.config_entries, "async_forward_entry_setups", forward
            ),
            patch.object(manager_module, "async_call_later", new=schedule),
            patch(
                "custom_components.ecobee_unified.command_service.async_call_later",
                new=schedule,
            ),
            patch.object(
                source_watch_module,
                "async_track_state_change_event",
                new=capture_subscription(
                    source_watch_module.async_track_state_change_event
                ),
            ),
            patch.object(
                manager_module,
                "async_track_state_report_event",
                new=capture_subscription(manager_module.async_track_state_report_event),
            ),
            patch.object(bus_class, "async_listen", new=capture_registry_listener),
        ):
            setup = asyncio.create_task(
                self.hass.config_entries.async_setup(entry.entry_id)
            )
            manager = None
            try:
                await asyncio.wait_for(reached.wait(), 5)
                manager = entry.runtime_data.manager
                self.manager = manager
                self.assertEqual(ConfigEntryState.SETUP_IN_PROGRESS, entry.state)
                await manager.commands.async_standard_command(
                    mapping.mapping_id,
                    "set_temperature",
                    {"temperature": 22.0},
                    None,
                )
                source = self.hass.states.get(self.homekit_temperature.entity_id)
                self.assertIsNotNone(source)
                if deadline == "settle":
                    self.hass.states.async_set(
                        source.entity_id, "21.2", source.attributes
                    )
                    await self.hass.async_block_till_done()
                self.assertTrue(
                    any(delay == HOMEKIT_PAIR_SETTLE_SECONDS for delay, _ in deadlines)
                )
                self.assertIsNotNone(
                    manager.commands.pending_revision(mapping.mapping_id)
                )
                self.assertGreaterEqual(len(deadlines), 3)
                self.assertCountEqual(
                    ["entity_registry_updated", "device_registry_updated"],
                    registry_listeners,
                )
                self.assertGreaterEqual(len(subscriptions), 4)
                setup.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(setup), timeout=5)
                self.assertEqual(ConfigEntryState.SETUP_ERROR, entry.state)
                self.assertFalse(entry.setup_lock.locked())
                native_cleanup.assert_called_once_with()
                self.assertTrue(manager.commands.stopped)
                for unsubscribe in (
                    *subscriptions,
                    *(cancel for _, cancel in deadlines),
                ):
                    unsubscribe.assert_called_once_with()
                self.assertEqual(
                    CommandStatus.UNCONFIRMED,
                    manager.diagnostic_command_summary(mapping.mapping_id).status,
                )
                snapshot = manager.snapshot(mapping.mapping_id)
                self.hass.states.async_set(
                    self.ecobee.entity_id,
                    "heat",
                    self._attributes(23.0),
                )
                await self.hass.async_block_till_done()
                self.assertIs(snapshot, manager.snapshot(mapping.mapping_id))
                self._assert_stopped(manager)
            finally:
                blocked.set()
                try:
                    await self._settle_fixture_tasks(setup)
                finally:
                    if manager is not None:
                        stop = asyncio.create_task(manager.async_stop())
                        try:
                            await asyncio.wait_for(asyncio.shield(stop), timeout=5)
                        finally:
                            await self._settle_fixture_tasks(stop)
