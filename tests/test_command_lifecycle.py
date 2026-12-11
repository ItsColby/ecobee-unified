"""Command admission, unload, cancellation and native confirmation events."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from inspect import iscoroutine
from unittest.mock import Mock, patch

from homeassistant.components.climate.const import ClimateEntityFeature, HVACMode
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Event, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import (
    MockModule,
    mock_integration,
    mock_platform,
)

from custom_components.ecobee_unified.climate import EcobeeUnifiedClimate
from custom_components.ecobee_unified.const import (
    CONF_MAPPINGS,
    CONF_RELOAD_SILENT_TEMPERATURE_SOURCE,
    DEFAULT_CONFIRMATION_SECONDS,
    DOMAIN,
    HOMEKIT_SOURCE_DOMAIN,
)
from custom_components.ecobee_unified.issue_ids import silent_temperature_issue_id
from custom_components.ecobee_unified.manager import MappingManager
from custom_components.ecobee_unified.models import CommandStatus

from .runtime_fixture import CoreRuntimeTestCase, unified_entry


class CommandLifecycleTests(CoreRuntimeTestCase):
    """Exercise command lifecycle through real Core registries and states."""

    async def _enable_temperature_recovery(self) -> None:
        await self.manager.async_stop()
        self.mapping = replace(
            self.mapping, homekit_temperature_entity=self.homekit_temperature.id
        )
        await self._prepare_frozen_pair()
        sibling = replace(
            self.mapping, mapping_id="mapping_b", homekit_temperature_entity=None
        )
        self.manager = MappingManager(
            self.hass,
            "entry_a",
            (self.mapping, sibling),
            {CONF_RELOAD_SILENT_TEMPERATURE_SOURCE: True},
        )
        await self.manager.async_start()
        await self.hass.async_block_till_done()

    async def test_recovery_waits_for_admission_dispatch_queue_and_confirmation(
        self,
    ) -> None:
        issues = ir.async_get(self.hass)
        issue_id = silent_temperature_issue_id("mapping_a")
        for kind in ("notification", "standard"):
            with self.subTest(kind=kind):
                await self._enable_temperature_recovery()
                started, release = asyncio.Event(), asyncio.Event()

                async def writer(
                    call: ServiceCall, *, started=started, release=release
                ) -> None:
                    started.set()
                    self.manager.refresh_mapping("mapping_a")
                    await release.wait()

                self._register_writer(kind, writer)
                active = queued = None
                with patch.object(
                    self.hass.config_entries, "async_reload", return_value=True
                ) as reload:
                    try:
                        active = asyncio.create_task(self._command(kind))
                        await self._wait_for_fixture_event(active, started)
                        await self._record_unanswered_changes()
                        reload.assert_not_awaited()
                        queued = asyncio.create_task(self._command(kind))
                        await asyncio.sleep(0)
                        self.assertFalse(queued.done())
                        self.manager.refresh_mapping("mapping_a")
                        reload.assert_not_awaited()
                        release.set()
                        await asyncio.gather(active, queued)
                        if kind == "standard":
                            await self.hass.async_block_till_done()
                            reload.assert_not_called()
                            self.assertIsNotNone(
                                issues.async_get_issue(DOMAIN, issue_id)
                            )
                            await self._advance(DEFAULT_CONFIRMATION_SECONDS + 0.01)
                        await self.hass.async_block_till_done()
                        reload.assert_awaited_once_with(self.homekit.config_entry_id)
                        self.assertIsNone(issues.async_get_issue(DOMAIN, issue_id))

                        self.assertFalse(
                            self.manager.reload.is_reloading(
                                self.homekit.config_entry_id
                            )
                        )
                    finally:
                        release.set()
                        await self._settle_fixture_tasks(active, queued)

    async def test_sibling_command_admission_blocks_source_recovery(self) -> None:
        for already_scheduled in (False, True):
            with self.subTest(already_scheduled=already_scheduled):
                await self._enable_temperature_recovery()
                entered, release = asyncio.Event(), asyncio.Event()

                async def writer(call, *, entered=entered, release=release):
                    entered.set()
                    await release.wait()

                async def sibling_command(*, already_scheduled=already_scheduled):
                    if already_scheduled:
                        self.manager.refresh_mapping("mapping_a")
                    await self.manager.commands.async_resume_program("mapping_b", None)

                self._register_writer("resume", writer)
                active = None
                with patch.object(
                    self.hass.config_entries, "async_reload", return_value=True
                ) as reload:
                    try:
                        if already_scheduled:
                            await self._record_unanswered_changes()
                        active = asyncio.create_task(sibling_command())
                        await self._wait_for_fixture_event(active, entered)
                        if not already_scheduled:
                            await self._record_unanswered_changes()
                            self.manager.refresh_mapping("mapping_a")
                        reload.assert_not_awaited()
                        release.set()
                        await active
                        await self.hass.async_block_till_done()
                        reload.assert_awaited_once_with(self.homekit.config_entry_id)
                    finally:
                        release.set()
                        await self._settle_fixture_tasks(active)

    async def test_sibling_confirmation_blocks_recovery_until_observed(self) -> None:
        await self._enable_temperature_recovery()
        issues = ir.async_get(self.hass)
        issue_id = silent_temperature_issue_id("mapping_a")
        self._capture_service("climate", "set_temperature")
        await self.manager.commands.async_standard_command(
            "mapping_b", "set_temperature", {"temperature": 22.0}, None
        )
        await self._record_unanswered_changes()
        with patch.object(
            self.hass.config_entries, "async_reload", return_value=True
        ) as reload:
            self.manager.refresh_mapping("mapping_a")
            await self.hass.async_block_till_done()
            reload.assert_not_awaited()
            self.assertIsNotNone(issues.async_get_issue(DOMAIN, issue_id))
            self.hass.states.async_set(
                self.ecobee.entity_id,
                "heat",
                self._attributes(20.0) | {"temperature": 22.0},
            )
            await self.hass.async_block_till_done()
            self.assertIs(
                CommandStatus.CONFIRMED,
                self.manager.snapshot("mapping_b").command.status,
            )
            reload.assert_awaited_once_with(self.homekit.config_entry_id)

    async def test_stop_cancels_deferred_recovery_before_dispatch(self) -> None:
        await self._enable_temperature_recovery()
        await self._record_unanswered_changes()
        issues = ir.async_get(self.hass)
        issue_id = silent_temperature_issue_id("mapping_a")
        with patch.object(self.hass.config_entries, "async_reload") as reload:
            self.manager.refresh_mapping("mapping_a")
            self.assertIsNotNone(issues.async_get_issue(DOMAIN, issue_id))
            await self.manager.async_stop()
            await self.hass.async_block_till_done()
            reload.assert_not_awaited()
            self.assertIsNone(issues.async_get_issue(DOMAIN, issue_id))

            self.assertFalse(
                self.manager.reload.is_reloading(self.homekit.config_entry_id)
            )

    async def test_running_recovery_rejects_writers_and_cleans_up(self) -> None:
        for result in (True, False):
            with self.subTest(result=result):
                await self._enable_temperature_recovery()
                started, release = asyncio.Event(), asyncio.Event()

                async def recover(
                    entry_id: str, *, started=started, release=release, result=result
                ) -> bool:
                    started.set()
                    await release.wait()
                    return result is True

                with patch.object(
                    self.hass.config_entries, "async_reload", side_effect=recover
                ) as reload:
                    await self._record_unanswered_changes()
                    self.manager.refresh_mapping("mapping_a")
                    task = asyncio.create_task(
                        self.manager.reload.async_repair(
                            "mapping_a", self.homekit.config_entry_id
                        )
                    )
                    await self._wait_for_fixture_event(task, started)
                    for kind in (
                        "standard",
                        "vendor",
                        "action",
                        "resume",
                        "preset",
                        "notification",
                    ):
                        with (
                            self.subTest(kind=kind),
                            self.assertRaises(ServiceValidationError) as error,
                        ):
                            await self._command(kind)
                        self.assertEqual(
                            "source_recovery_in_progress",
                            error.exception.translation_key,
                        )
                    release.set()
                    await task
                    # A sibling refresh must not resurrect pre-reload evidence.
                    self.manager.refresh_mapping("mapping_b")
                    issue = ir.async_get(self.hass).async_get_issue(
                        DOMAIN, silent_temperature_issue_id("mapping_a")
                    )
                    self.assertEqual(result is False, issue is not None)
                    self.manager.refresh_mapping("mapping_a")
                    issue = ir.async_get(self.hass).async_get_issue(
                        DOMAIN, silent_temperature_issue_id("mapping_a")
                    )
                    self.assertEqual(result is False, issue is not None)

                    self.assertFalse(
                        self.manager.reload.is_reloading(self.homekit.config_entry_id)
                    )
                    reload.assert_awaited_once()

    async def test_native_source_reload_finishes_during_unified_unload(self) -> None:
        """Never strand Core's source unload or setup by cancelling its reload."""

        for phase in ("unload", "setup"):
            with self.subTest(phase=phase):
                await self._enable_temperature_recovery()
                await self.manager.async_stop()
                entry = unified_entry(
                    data={CONF_MAPPINGS: [self.mapping.as_dict()]},
                    options={CONF_RELOAD_SILENT_TEMPERATURE_SOURCE: True},
                )
                entry.add_to_hass(self.hass)
                self.assertTrue(
                    await self.hass.config_entries.async_setup(entry.entry_id)
                )
                self.manager = entry.runtime_data.manager
                source = self.hass.config_entries.async_get_entry(
                    self.homekit.config_entry_id
                )
                assert source is not None
                source.mock_state(self.hass, ConfigEntryState.LOADED)
                entered, release = asyncio.Event(), asyncio.Event()
                calls: list[str] = []

                async def boundary(
                    current: str,
                    *,
                    calls=calls,
                    phase=phase,
                    entered=entered,
                    release=release,
                ) -> None:
                    calls.append(current)
                    if current == phase:
                        entered.set()
                        await release.wait()

                async def source_unload(
                    hass, config_entry, *, boundary=boundary
                ) -> None:
                    await boundary("unload")

                async def source_setup(
                    hass, config_entry, *, boundary=boundary
                ) -> None:
                    await boundary("setup")

                mock_integration(
                    self.hass,
                    MockModule(
                        HOMEKIT_SOURCE_DOMAIN,
                        async_unload_entry=source_unload,
                        async_setup_entry=source_setup,
                    ),
                    top_level_files={"config_flow.py"},
                )
                mock_platform(self.hass, f"{HOMEKIT_SOURCE_DOMAIN}.config_flow", Mock())
                self.hass.config.components.add(HOMEKIT_SOURCE_DOMAIN)
                recovery = stop = None
                with patch.object(source, "async_migrate", return_value=True):
                    try:
                        await self._record_unanswered_changes()
                        self.manager.refresh_mapping("mapping_a")
                        recovery = asyncio.create_task(
                            self.manager.reload.async_repair(
                                "mapping_a", source.entry_id
                            )
                        )
                        await self._wait_for_fixture_event(recovery, entered)
                        self.assertIs(
                            ConfigEntryState.UNLOAD_IN_PROGRESS
                            if phase == "unload"
                            else ConfigEntryState.SETUP_IN_PROGRESS,
                            source.state,
                        )
                        stop = asyncio.create_task(
                            self.hass.config_entries.async_unload(entry.entry_id)
                        )
                        # Platform teardown may await Core; wait for manager admission to close.
                        await self._wait_for_admission_close(self.manager)
                        self._assert_stopped()
                        self.assertFalse(recovery.done())
                        self.assertFalse(stop.done())
                        self.assertTrue(
                            self.manager.reload.is_reloading(source.entry_id)
                        )
                        with self.assertRaises(ServiceValidationError) as error:
                            await self._command("standard")
                        self.assertEqual(
                            "command_unavailable", error.exception.translation_key
                        )
                        with patch(
                            "custom_components.ecobee_unified.manager.async_dispatcher_send"
                        ) as publish:
                            self.manager.refresh_all()
                            release.set()
                            self.assertTrue(
                                await asyncio.wait_for(asyncio.shield(stop), 1)
                            )
                            self.assertEqual("success", await recovery)
                            publish.assert_not_called()
                        self.assertFalse(recovery.cancelled())
                        self.assertIs(ConfigEntryState.LOADED, source.state)
                        self.assertTrue(source.state.recoverable)
                        self.assertFalse(source.setup_lock.locked())

                        self.assertFalse(
                            self.manager.reload.is_reloading(
                                self.homekit.config_entry_id
                            )
                        )
                        self.assertEqual(["unload", "setup"], calls)
                        self.assertTrue(
                            await self.hass.config_entries.async_reload(source.entry_id)
                        )
                        self.assertIs(ConfigEntryState.LOADED, source.state)
                        self.assertEqual(["unload", "setup"] * 2, calls)
                    finally:
                        release.set()
                        await self._settle_fixture_tasks(recovery, stop)

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.source_mapping = self.mapping
        await self._new_manager()

    async def _new_manager(self) -> None:
        await self.manager.async_stop()
        self.mapping = replace(
            self.source_mapping,
            ecobee_notify_entity=self.ecobee_notify.id,
        )
        self.manager = MappingManager(self.hass, "entry_a", (self.mapping,), {})
        await self.manager.async_start()
        await self.hass.async_block_till_done()

    async def _command(self, kind: str, manager: MappingManager | None = None) -> None:
        manager = manager or self.manager
        if kind == "standard":
            await manager.commands.async_standard_command(
                "mapping_a",
                "set_temperature",
                {"temperature": 22.0},
                None,
            )
        elif kind == "vendor":
            await manager.commands.async_set_minimum_fan_runtime("mapping_a", 20, None)
        elif kind == "action":
            await manager.commands.async_vendor_action(
                "mapping_a", "set_occupancy_modes", {"follow_me": True}, None
            )
        elif kind == "resume":
            await manager.commands.async_resume_program("mapping_a", None)
        elif kind == "preset":
            await manager.commands.async_set_preset_mode("mapping_a", "Away", None)
        else:
            await manager.commands.async_send_notification(
                "mapping_a", "Test message", None
            )

    def _register_writer(self, kind: str, writer) -> None:
        domain, service = {
            "standard": ("climate", "set_temperature"),
            "vendor": ("ecobee", "set_fan_min_on_time"),
            "action": ("ecobee", "set_occupancy_modes"),
            "resume": ("button", "press"),
            "preset": ("select", "select_option"),
            "notification": ("notify", "send_message"),
        }[kind]
        self.hass.services.async_register(domain, service, writer)

    async def test_stopped_manager_rejects_every_writer_entry_point(self) -> None:
        calls = []

        async def writer(call: ServiceCall) -> None:
            calls.append(call)

        kinds = ("standard", "vendor", "action", "resume", "preset", "notification")
        for kind in kinds:
            self._register_writer(kind, writer)
        await self.manager.async_stop()
        for kind in kinds:
            with (
                self.subTest(kind=kind),
                self.assertRaises(ServiceValidationError) as error,
            ):
                await self._command(kind)
            self.assertEqual("command_unavailable", error.exception.translation_key)
        self.assertFalse(calls)
        self._assert_stopped()

    @asynccontextmanager
    async def _queued_command(self, command: Awaitable[None]):
        """Queue a real command behind a writer without changing tracked state."""

        started, release = asyncio.Event(), asyncio.Event()
        calls: list[ServiceCall] = []

        async def blocker(call: ServiceCall) -> None:
            started.set()
            await release.wait()

        async def capture(call: ServiceCall) -> None:
            calls.append(call)

        self.hass.services.async_register("notify", "send_message", blocker)
        for domain, services in (
            (
                "climate",
                (
                    "set_temperature",
                    "set_humidity",
                    "set_fan_mode",
                    "set_hvac_mode",
                    "turn_on",
                    "turn_off",
                ),
            ),
            ("ecobee", ("create_vacation", "set_sensors_used_in_climate")),
        ):
            for service in services:
                self.hass.services.async_register(domain, service, capture)
        active = asyncio.create_task(
            self.manager.commands.async_send_notification(
                "mapping_a", "Test message", None
            )
        )
        queued = None
        try:
            await self._wait_for_fixture_event(active, started)
            queued = asyncio.create_task(command)
            await asyncio.sleep(0)
            self.assertFalse(queued.done())
            yield queued, calls, release
            release.set()
            await asyncio.wait_for(asyncio.shield(active), timeout=1)
        finally:
            release.set()
            if queued is None and iscoroutine(command):
                command.close()
            await self._settle_fixture_tasks(active, queued)

    async def test_queued_standard_commands_revalidate_current_writer_contracts(
        self,
    ) -> None:
        with patch(
            "custom_components.ecobee_unified.source_watch.async_track_state_change_event"
        ):
            await self._new_manager()
        attributes = self._attributes(20.0) | {
            "supported_features": int(
                ClimateEntityFeature.TARGET_TEMPERATURE
                | ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
                | ClimateEntityFeature.TARGET_HUMIDITY
                | ClimateEntityFeature.FAN_MODE
                | ClimateEntityFeature.TURN_ON
                | ClimateEntityFeature.TURN_OFF
            )
        }
        cases = (
            (
                "set_temperature",
                {"temperature": 30.0},
                {"max_temp": 25.0},
                "invalid_temperature",
            ),
            (
                "set_temperature",
                {"temperature": 22.0},
                {
                    "supported_features": int(
                        ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
                    )
                },
                "unsupported_command",
            ),
            (
                "set_temperature",
                {"target_temp_low": 20.0, "target_temp_high": 23.0},
                {"supported_features": 1},
                "unsupported_command",
            ),
            (
                "set_humidity",
                {"humidity": 45},
                {"max_humidity": 40},
                "invalid_humidity",
            ),
            (
                "set_humidity",
                {"humidity": 40},
                {"supported_features": 0},
                "unsupported_command",
            ),
            (
                "set_fan_mode",
                {"fan_mode": "on"},
                {"fan_modes": ["auto"]},
                "unsupported_fan_mode",
            ),
            (
                "set_fan_mode",
                {"fan_mode": "on"},
                {
                    "supported_features": attributes["supported_features"]
                    & ~ClimateEntityFeature.FAN_MODE
                },
                "unsupported_command",
            ),
            (
                "set_hvac_mode",
                {"hvac_mode": HVACMode.COOL},
                {"hvac_modes": ["off", "heat"]},
                "unsupported_hvac_mode",
            ),
            (
                "turn_on",
                {},
                {
                    "supported_features": attributes["supported_features"]
                    & ~ClimateEntityFeature.TURN_ON
                },
                "unsupported_command",
            ),
            (
                "turn_off",
                {},
                {
                    "supported_features": attributes["supported_features"]
                    & ~ClimateEntityFeature.TURN_OFF
                },
                "unsupported_command",
            ),
        )
        for service, payload, changed, error in cases:
            with self.subTest(service=service, changed=changed):
                self.hass.states.async_set(self.homekit.entity_id, "heat", attributes)
                self.manager.refresh_mapping("mapping_a")
                climate = EcobeeUnifiedClimate(self.manager, self.mapping)
                climate.hass = self.hass
                command = getattr(climate, f"async_{service}")(**payload)
                async with self._queued_command(command) as (queued, calls, release):
                    previous = self.manager.snapshot("mapping_a").command
                    self.hass.states.async_set(
                        self.homekit.entity_id, "heat", attributes | changed
                    )
                    release.set()
                    with self.assertRaises(ServiceValidationError) as raised:
                        await asyncio.wait_for(asyncio.shield(queued), timeout=1)
                    self.assertEqual(error, raised.exception.translation_key)
                    self.assertFalse(calls)
                    self.assertEqual(
                        previous, self.manager.snapshot("mapping_a").command
                    )

    async def test_queued_vendor_actions_revalidate_bounds_and_device_ownership(
        self,
    ) -> None:
        registry = dr.async_get(self.hass)
        owned = registry.async_get_or_create(
            config_entry_id=self.ecobee.config_entry_id,
            identifiers={("ecobee", "selected_sensor")},
        )
        climate = EcobeeUnifiedClimate(self.manager, self.mapping)
        climate.hass = self.hass
        mutations: tuple[
            tuple[Callable[[], Awaitable[None]], Callable[[], object]], ...
        ] = (
            (
                lambda: climate.async_create_vacation("Trip", 30.0, 20.0),
                lambda: self.hass.states.async_set(
                    self.ecobee.entity_id,
                    "heat",
                    self._attributes(20.0) | {"max_temp": 25.0},
                ),
            ),
            (
                lambda: climate.async_set_sensors_used_in_climate([owned.id], "Home"),
                lambda: registry.async_update_device(
                    owned.id, new_config_entry_id=self.homekit.config_entry_id
                ),
            ),
        )
        for command, mutate in mutations:
            async with self._queued_command(command()) as (queued, calls, release):
                previous = self.manager.snapshot("mapping_a").command
                mutate()
                release.set()
                with self.assertRaises(ServiceValidationError):
                    await asyncio.wait_for(asyncio.shield(queued), timeout=1)
                self.assertFalse(calls)
                self.assertEqual(previous, self.manager.snapshot("mapping_a").command)
        registry.async_update_device(
            owned.id, new_config_entry_id=self.ecobee.config_entry_id
        )
        async with self._queued_command(
            climate.async_set_sensors_used_in_climate([owned.id], "Home")
        ) as (queued, calls, release):
            release.set()
            await asyncio.wait_for(asyncio.shield(queued), timeout=1)
            self.assertEqual(1, len(calls))
            self.assertEqual([owned.id], calls[0].data["device_ids"])
            self.assertEqual(self.ecobee.entity_id, calls[0].data["entity_id"])
            self.assertIs(
                CommandStatus.SUBMITTED,
                self.manager.snapshot("mapping_a").command.status,
            )

    async def test_oversized_command_numbers_fail_validation_before_tracking(
        self,
    ) -> None:
        self.hass.states.async_set(
            self.homekit.entity_id,
            "heat",
            self._attributes(20.0) | {"supported_features": 389},
        )
        self.manager.refresh_mapping("mapping_a")
        climate = EcobeeUnifiedClimate(self.manager, self.mapping)
        climate.hass = self.hass
        huge = 10**1000
        for command in (
            lambda: climate.async_set_temperature(temperature=huge),
            lambda: climate.async_set_humidity(huge),
            lambda: climate.async_create_vacation("Trip", huge, 20),
            lambda: self.manager.commands.async_set_minimum_fan_runtime(
                "mapping_a", huge, None
            ),
        ):
            with self.assertRaises(ServiceValidationError):
                await command()
            self.assertIs(
                CommandStatus.NONE, self.manager.snapshot("mapping_a").command.status
            )

    async def test_stop_rejects_queue_and_fences_late_writer_results(self) -> None:
        for kind in ("standard", "action", "notification"):
            for fail in (False, True):
                with self.subTest(kind=kind, fail=fail):
                    await self._new_manager()
                    started, release = asyncio.Event(), asyncio.Event()
                    calls = []

                    async def writer(
                        call: ServiceCall,
                        *,
                        calls=calls,
                        started=started,
                        release=release,
                        fail=fail,
                    ) -> None:
                        calls.append(call)
                        started.set()
                        await release.wait()
                        if fail:
                            raise RuntimeError("private writer detail")

                    self._register_writer(kind, writer)
                    active = asyncio.create_task(self._command(kind))
                    queued = None
                    stop_task = None
                    try:
                        await self._wait_for_fixture_event(active, started)
                        queued = asyncio.create_task(self._command(kind))
                        await asyncio.sleep(0)
                        stop_task = asyncio.create_task(self.manager.async_stop())
                        await asyncio.wait_for(asyncio.shield(stop_task), timeout=1)
                        self.assertFalse(active.done())
                        with self.assertRaises(ServiceValidationError) as error:
                            await asyncio.wait_for(queued, 1)
                        self.assertEqual(
                            "command_unavailable", error.exception.translation_key
                        )
                        self._assert_stopped()
                        if kind != "notification":
                            self.assertIs(
                                CommandStatus.UNCONFIRMED,
                                self.manager.diagnostic_command_summary(
                                    "mapping_a"
                                ).status,
                            )
                        with (
                            patch(
                                "custom_components.ecobee_unified.manager.async_dispatcher_send"
                            ) as publish,
                            patch.object(
                                self.manager, "resubscribe_reports"
                            ) as subscribe,
                            patch.object(self.manager, "refresh_mapping") as refresh,
                        ):
                            release.set()
                            if fail:
                                with self.assertRaises(HomeAssistantError) as raised:
                                    await asyncio.wait_for(
                                        asyncio.shield(active), timeout=1
                                    )
                                self.assertNotIn(
                                    "private writer detail", str(raised.exception)
                                )
                            else:
                                await asyncio.wait_for(
                                    asyncio.shield(active), timeout=1
                                )
                            publish.assert_not_called()
                            subscribe.assert_not_called()
                            refresh.assert_not_called()
                        self.assertEqual(1, len(calls))
                        self._assert_stopped()

                    finally:
                        release.set()
                        await self._settle_fixture_tasks(active, queued, stop_task)

    async def test_cancelled_writer_preserves_uncertainty_without_retry(self) -> None:
        for kind in ("standard", "action", "notification"):
            for stop in (False, True):
                with self.subTest(kind=kind, stopped=stop):
                    await self._new_manager()
                    started, release = asyncio.Event(), asyncio.Event()
                    calls = []

                    async def writer(
                        call: ServiceCall,
                        *,
                        calls=calls,
                        started=started,
                        release=release,
                    ) -> None:
                        calls.append(call)
                        started.set()
                        await release.wait()

                    self._register_writer(kind, writer)
                    active = asyncio.create_task(self._command(kind))
                    stop_task = None
                    try:
                        await self._wait_for_fixture_event(active, started)
                        if stop:
                            stop_task = asyncio.create_task(self.manager.async_stop())
                            await asyncio.wait_for(asyncio.shield(stop_task), timeout=1)
                        with (
                            patch.object(
                                self.manager,
                                "resubscribe_reports",
                                wraps=self.manager.resubscribe_reports,
                            ) as subscribe,
                            patch.object(
                                self.manager,
                                "refresh_mapping",
                                wraps=self.manager.refresh_mapping,
                            ) as refresh,
                        ):
                            active.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await asyncio.wait_for(
                                    asyncio.shield(active), timeout=1
                                )
                            if stop or kind == "notification":
                                subscribe.assert_not_called()
                                refresh.assert_not_called()
                            else:
                                subscribe.assert_called_once_with()
                                refresh.assert_called_once_with("mapping_a")
                        if kind != "notification":
                            self.assertIs(
                                CommandStatus.UNCONFIRMED,
                                self.manager.diagnostic_command_summary(
                                    "mapping_a"
                                ).status,
                            )
                            self.assertIsNone(
                                self.manager.commands.pending_revision("mapping_a")
                            )
                            if not stop:
                                self.assertIs(
                                    CommandStatus.UNCONFIRMED,
                                    self.manager.snapshot("mapping_a").command.status,
                                )
                        self.assertEqual(1, len(calls))
                        self.assertFalse(
                            self.manager.commands.has_commands(
                                self.homekit.config_entry_id
                            )
                        )
                        if stop:
                            self._assert_stopped()

                    finally:
                        release.set()
                        await self._settle_fixture_tasks(active, stop_task)

    async def test_cancelled_queue_does_not_leak_or_dispatch(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def writer(call: ServiceCall) -> None:
            calls.append(call)
            started.set()
            await release.wait()

        self._register_writer("standard", writer)
        active = asyncio.create_task(self._command("standard"))
        queued = None
        try:
            await self._wait_for_fixture_event(active, started)
            queued = asyncio.create_task(self._command("standard"))
            await asyncio.sleep(0)
            queued.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(queued), timeout=1)
            release.set()
            await asyncio.wait_for(asyncio.shield(active), timeout=1)
            self.assertEqual(1, len(calls))
            await asyncio.wait_for(self._command("standard"), timeout=1)
            self.assertEqual(2, len(calls))

        finally:
            release.set()
            await self._settle_fixture_tasks(active, queued)

    async def test_cancellation_after_writer_return_releases_command_lock(self) -> None:
        for kind in ("standard", "action", "notification"):
            with self.subTest(kind=kind):
                await self._new_manager()
                calls = []

                async def writer(call: ServiceCall, *, calls=calls) -> None:
                    calls.append(call)
                    if len(calls) == 1:
                        command_task = asyncio.current_task()
                        assert command_task is not None
                        # The writer returns synchronously; cancellation arrives at
                        # the command slot's next await, while its helpers are drained.
                        asyncio.get_running_loop().call_soon(command_task.cancel)

                self._register_writer(kind, writer)
                active = asyncio.create_task(self._command(kind))
                try:
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(asyncio.shield(active), timeout=1)
                    self.assertEqual(1, len(calls))

                    self.assertTrue(active.cancelled())
                    if kind != "notification":
                        summary = self.manager.diagnostic_command_summary("mapping_a")
                        self.assertEqual(1, summary.revision)
                        self.assertEqual(
                            "set_temperature"
                            if kind == "standard"
                            else "set_occupancy_modes",
                            summary.operation,
                        )
                        self.assertIs(
                            CommandStatus.PENDING
                            if kind == "standard"
                            else CommandStatus.SUBMITTED,
                            summary.status,
                        )
                    await asyncio.wait_for(self._command(kind), 1)
                    self.assertEqual(2, len(calls))

                finally:
                    await self._settle_fixture_tasks(active)

    async def test_already_queued_source_events_cannot_revive_stopped_manager(
        self,
    ) -> None:
        bus_class = type(self.hass.bus)
        with (
            patch(
                "custom_components.ecobee_unified.source_watch.async_track_state_change_event"
            ) as state,
            patch.object(
                bus_class,
                "async_listen",
                autospec=True,
                side_effect=bus_class.async_listen,
            ) as listen,
        ):
            await self._new_manager()
        listeners = {
            call.args[1]: call.args[2]
            for call in listen.call_args_list
            if len(call.args) >= 3
        }
        state_handler = state.call_args.args[2]
        entity_id = self.homekit.entity_id
        device_id = self.homekit.device_id
        assert device_id is not None
        state_entity_id = self.ecobee.entity_id
        old_state = self.hass.states.get(state_entity_id)
        self.hass.states.async_set(state_entity_id, "heat", self._attributes(20.3))
        new_state = self.hass.states.get(state_entity_id)
        await self.manager.async_stop()
        for name, handler, event, effect in (
            (
                "state change",
                state_handler,
                Event(
                    "state_changed",
                    {
                        "entity_id": state_entity_id,
                        "old_state": old_state,
                        "new_state": new_state,
                    },
                ),
                (self.manager, "refresh_mapping"),
            ),
            (
                "entity registry update",
                listeners["entity_registry_updated"],
                Event(
                    "entity_registry_updated",
                    {
                        "action": "update",
                        "entity_id": entity_id,
                        "changes": {"name": "Old name"},
                    },
                ),
                (self.manager._watch, "subscribe"),
            ),
            (
                "device registry update",
                listeners["device_registry_updated"],
                Event(
                    "device_registry_updated",
                    {
                        "action": "update",
                        "device_id": device_id,
                        "changes": {"name": "Old name"},
                    },
                ),
                (self.manager._watch, "subscribe"),
            ),
        ):
            with (
                self.subTest(name),
                patch.object(*effect) as handle,
                patch(
                    "custom_components.ecobee_unified.manager.async_dispatcher_send"
                ) as publish,
            ):
                handler(event)
                await self.hass.async_block_till_done()
                handle.assert_not_called()
                publish.assert_not_called()
            self._assert_stopped()

    async def test_native_unload_fences_old_manager_without_waiting_for_writer(
        self,
    ) -> None:
        entry = unified_entry(
            title="Ecobee Unified",
            unique_id=DOMAIN,
            data={CONF_MAPPINGS: [self.source_mapping.as_dict()]},
        )
        entry.add_to_hass(self.hass)
        self.assertTrue(await self.hass.config_entries.async_setup(entry.entry_id))
        await self.hass.async_block_till_done()
        manager = entry.runtime_data.manager
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def writer(call: ServiceCall) -> None:
            calls.append(call)
            started.set()
            await release.wait()

        self._register_writer("standard", writer)
        active = asyncio.create_task(self._command("standard", manager))
        queued = None
        unload = None
        try:
            await self._wait_for_fixture_event(active, started)
            queued = asyncio.create_task(self._command("standard", manager))
            await asyncio.sleep(0)
            unload = asyncio.create_task(
                self.hass.config_entries.async_unload(entry.entry_id)
            )
            self.assertTrue(await asyncio.wait_for(asyncio.shield(unload), timeout=1))
            self.assertFalse(active.done())
            with self.assertRaises(ServiceValidationError):
                await asyncio.wait_for(queued, 1)
            self.assertTrue(await self.hass.config_entries.async_setup(entry.entry_id))
            with patch(
                "custom_components.ecobee_unified.manager.async_dispatcher_send"
            ) as publish:
                release.set()
                await asyncio.wait_for(asyncio.shield(active), timeout=1)
                publish.assert_not_called()
            self.assertEqual(1, len(calls))
            self.assertIsNot(manager, entry.runtime_data.manager)
            self.assertTrue(await self.hass.config_entries.async_unload(entry.entry_id))
            self._assert_stopped(manager)

        finally:
            release.set()
            await self._settle_fixture_tasks(active, queued, unload)

    async def test_native_local_observations_wait_for_writer_acceptance(self) -> None:
        for operation in ("set_preset_mode", "set_humidity"):
            for unchanged in (False, True):
                for fail in (False, True):
                    with self.subTest(
                        operation=operation, unchanged=unchanged, fail=fail
                    ):
                        await self._new_manager()
                        is_preset = operation == "set_preset_mode"
                        entity_id = (
                            self.homekit_preset.entity_id
                            if is_preset
                            else self.homekit.entity_id
                        )
                        wanted_state = "Away" if is_preset else "heat"
                        initial_state = "Home" if is_preset else "heat"
                        attributes = (
                            {"options": ["Home", "Away"]}
                            if is_preset
                            else self._attributes(20.0)
                            | {"humidity": 40, "supported_features": 389}
                        )
                        initial_attributes = (
                            attributes if is_preset else attributes | {"humidity": 36}
                        )
                        self.hass.states.async_set(
                            entity_id,
                            wanted_state if unchanged else initial_state,
                            attributes if unchanged else initial_attributes,
                        )
                        await self.hass.async_block_till_done()
                        calls = []

                        async def report(
                            call: ServiceCall,
                            *,
                            calls=calls,
                            entity_id=entity_id,
                            wanted_state=wanted_state,
                            attributes=attributes,
                            fail=fail,
                        ) -> None:
                            calls.append(call)
                            self.hass.states.async_set(
                                entity_id, wanted_state, attributes
                            )
                            await self.hass.async_block_till_done()
                            self.assertIs(
                                CommandStatus.PENDING,
                                self.manager.diagnostic_command_summary(
                                    "mapping_a"
                                ).status,
                            )
                            if fail:
                                raise RuntimeError(
                                    "writer failed after its observation"
                                )

                        self.hass.services.async_register(
                            "select" if is_preset else "climate",
                            "select_option" if is_preset else "set_humidity",
                            report,
                        )

                        async def command(is_preset=is_preset) -> None:
                            if is_preset:
                                await self.manager.commands.async_set_preset_mode(
                                    "mapping_a", "Away", None
                                )
                            else:
                                await self.manager.commands.async_standard_command(
                                    "mapping_a",
                                    "set_humidity",
                                    {"humidity": 40},
                                    None,
                                )

                        if fail:
                            with self.assertRaises(HomeAssistantError):
                                await command()
                        else:
                            await command()
                        summary = self.manager.diagnostic_command_summary("mapping_a")
                        self.assertEqual(operation, summary.operation)
                        self.assertIs(
                            CommandStatus.FAILED if fail else CommandStatus.CONFIRMED,
                            summary.status,
                        )
                        self.assertIsNone(
                            self.manager.commands.pending_revision("mapping_a")
                        )
                        self.assertEqual(1, len(calls))

    async def test_preset_rejects_cloud_confirmation_then_accepts_local_report(
        self,
    ) -> None:
        async def writer(call: ServiceCall) -> None:
            return None

        self._register_writer("preset", writer)
        preset_attributes = {"options": ["Home", "Away"]}
        self.hass.states.async_set(
            self.homekit_preset.entity_id, "Away", preset_attributes
        )
        await self.hass.async_block_till_done()
        await self.manager.commands.async_set_preset_mode("mapping_a", "Away", None)
        cloud = self.hass.states.get(self.ecobee.entity_id)
        assert cloud is not None
        self.hass.states.async_set(cloud.entity_id, cloud.state, cloud.attributes)
        await self.hass.async_block_till_done()
        self.assertIs(
            CommandStatus.PENDING,
            self.manager.snapshot("mapping_a").command.status,
        )
        self.hass.states.async_set(
            self.homekit_preset.entity_id, "Away", preset_attributes
        )
        await self.hass.async_block_till_done()
        self.assertIs(
            CommandStatus.CONFIRMED,
            self.manager.snapshot("mapping_a").command.status,
        )
