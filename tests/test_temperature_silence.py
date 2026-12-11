"""A precise HomeKit sensor that stops answering its own climate characteristic."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from time import time
from unittest.mock import Mock, patch

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_DEVICE_CLASS, ATTR_UNIT_OF_MEASUREMENT
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ecobee_unified.const import (
    CONF_READ_POLICIES,
    CONF_RELOAD_SILENT_TEMPERATURE_SOURCE,
    DOMAIN,
    HOMEKIT_PAIR_SETTLE_SECONDS,
    SILENT_TEMPERATURE_RELOAD_COOLDOWN_SECONDS,
)
from custom_components.ecobee_unified.issue_ids import silent_temperature_issue_id
from custom_components.ecobee_unified.manager import MappingManager
from custom_components.ecobee_unified.models import (
    SourceHealth,
    degradation_problem_reasons,
)
from custom_components.ecobee_unified.repairs import (
    ReloadSilentTemperatureSourceFlow,
    async_create_fix_flow,
)
from custom_components.ecobee_unified.runtime import EcobeeUnifiedRuntime

from .runtime_fixture import CoreRuntimeTestCase, unified_entry

PRECISE_ATTRIBUTES = {
    ATTR_DEVICE_CLASS: SensorDeviceClass.TEMPERATURE,
    ATTR_UNIT_OF_MEASUREMENT: "°C",
}


class TemperatureSilenceRuntimeTests(CoreRuntimeTestCase):
    async def test_silence_deadline_without_another_source_event(self) -> None:
        """The earliest projection boundary detects silence and stops on unload."""

        manager = await self._start("temperature_deadline")
        mapping_id = self.silence_mapping.mapping_id
        first_change = dt_util.utcnow()
        self.base = first_change.timestamp()
        try:
            with (
                patch(
                    "custom_components.ecobee_unified.manager.dt_util.utcnow",
                    return_value=first_change + timedelta(seconds=20),
                ) as clock,
                self._record_timers() as (timers, cancels),
            ):
                await self._climate(manager, 21.0, 0)
                await self._climate(manager, 22.0, 1 / 6)
                self.assertNotIn(
                    "homekit_temperature_silent",
                    manager.snapshot(mapping_id).degradation,
                )
                delay, boundary = timers.call_args.args[1:]
                self.assertEqual(40, delay)
                for seconds, temperature in ((30, 23.0), (45, 24.0), (59, 25.0)):
                    clock.return_value = first_change + timedelta(seconds=seconds)
                    await self._climate(manager, temperature, seconds / 60)
                    self.assertEqual(60 - seconds, timers.call_args.args[1])
                    self.assertNotIn(
                        "homekit_temperature_silent",
                        manager.snapshot(mapping_id).degradation,
                    )
                clock.return_value = first_change + timedelta(
                    seconds=59, microseconds=999_999
                )
                boundary(clock.return_value)
                self.assertNotIn(
                    "homekit_temperature_silent",
                    manager.snapshot(mapping_id).degradation,
                )
                self.assertEqual(0.000001, timers.call_args.args[1])
                clock.return_value = first_change + timedelta(seconds=60)
                timers.call_args.args[2](clock.return_value)
                self.assertIn(
                    "homekit_temperature_silent",
                    manager.snapshot(mapping_id).degradation,
                )
                self.assertGreaterEqual(timers.call_args.args[1], 1)
                self.assertIsNotNone(self._issue())
                unsubscribe = cancels[-1]
                await manager.async_stop()
                unsubscribe.assert_called_once()
                boundary(clock.return_value)
                self.assertIsNone(self._issue())
        finally:
            await manager.async_stop()

    async def test_silence_deadline_requires_the_current_source_association(
        self,
    ) -> None:
        manager = await self._start("temperature_deadline")
        mapping_id = self.silence_mapping.mapping_id
        first_change = dt_util.utcnow()
        self.base = first_change.timestamp()
        try:
            with (
                patch(
                    "custom_components.ecobee_unified.manager.dt_util.utcnow",
                    return_value=first_change + timedelta(seconds=20),
                ),
                self._record_timers() as (timers, cancels),
            ):
                self.hass.states.async_remove(self.ecobee.entity_id)
                self.hass.states.async_remove(self.ecobee_aqi.entity_id)
                await self._climate(manager, 21.0, 0)
                await self._climate(manager, 22.0, 1 / 6)
                self.assertEqual(40, timers.call_args.args[1])
                cancel = cancels[-1]
                boundary = timers.call_args.args[2]

                er.async_get(self.hass).async_update_entity(
                    self.homekit_temperature.entity_id, device_id=None
                )
                await self.hass.async_block_till_done()

                cancel.assert_called_once()
                boundary(first_change + timedelta(seconds=60))
                self.assertNotIn(
                    "homekit_temperature_silent",
                    manager.snapshot(mapping_id).degradation,
                )
        finally:
            await manager.async_stop()

    async def test_coalesced_precise_answer_keeps_only_fresh_climate_evidence(
        self,
    ) -> None:
        """An answer cancels the old deadline without losing later paired changes."""

        manager = await self._start("temperature_answered_burst")
        mapping_id = self.silence_mapping.mapping_id
        first_change = dt_util.utcnow()
        self.base = first_change.timestamp()
        try:
            with (
                patch(
                    "custom_components.ecobee_unified.manager.dt_util.utcnow",
                    return_value=first_change + timedelta(seconds=20),
                ) as clock,
                self._record_timers() as (timers, cancels),
            ):
                for seconds, temperature in (
                    (0, 21.0),
                    (10, 22.0),
                    (30, 23.0),
                    (45, 24.0),
                ):
                    clock.return_value = first_change + timedelta(seconds=seconds)
                    await self._climate(manager, temperature, seconds / 60)
                old_boundary = timers.call_args.args[2]
                old_deadline = cancels[-1]
                clock.return_value = first_change + timedelta(seconds=59)
                self.hass.states.async_set(
                    self.homekit_temperature.entity_id,
                    "24.02",
                    PRECISE_ATTRIBUTES,
                    timestamp=self.base + 50,
                )
                # Deliver both new climate changes before the paired settle runs.
                for seconds, temperature in ((55, 25.0), (59, 26.0)):
                    self.hass.states.async_set(
                        self.homekit.entity_id,
                        "heat",
                        self._attributes(temperature),
                        timestamp=self.base + seconds,
                    )
                await self.hass.async_block_till_done()
                await self._settle_for_test()
                old_deadline.assert_called()
                self.assertEqual(56, timers.call_args.args[1])
                for seconds in (60, 114):
                    clock.return_value = first_change + timedelta(seconds=seconds)
                    old_boundary(clock.return_value)
                    self.assertNotIn(
                        "homekit_temperature_silent",
                        manager.snapshot(mapping_id).degradation,
                    )
                    self.assertIsNone(self._issue())
                clock.return_value = first_change + timedelta(seconds=115)
                timers.call_args.args[2](clock.return_value)
                self.assertIn(
                    "homekit_temperature_silent",
                    manager.snapshot(mapping_id).degradation,
                )
                self.assertIsNotNone(self._issue())
        finally:
            await manager.async_stop()

    @contextmanager
    def _record_timers(self):
        cancels = []

        def timer(*args):
            cancel = Mock()
            cancels.append(cancel)
            return cancel

        with patch(
            "custom_components.ecobee_unified.manager.async_call_later",
            side_effect=timer,
        ) as schedule:
            self.timer_schedule = schedule
            try:
                yield schedule, cancels
            finally:
                self.timer_schedule = None

    async def _settle_for_test(self) -> None:
        if (schedule := getattr(self, "timer_schedule", None)) is None:
            await self._settle_temperature()
        else:
            self._fire_deadline(
                self._scheduled_callback(schedule, HOMEKIT_PAIR_SETTLE_SECONDS)
            )

    async def _start(
        self, mapping_id: str, options: dict[str, object] | None = None
    ) -> MappingManager:
        self.silence_mapping = replace(
            self.mapping,
            mapping_id=mapping_id,
            homekit_temperature_entity=self.homekit_temperature.id,
        )
        # Place the last precise value change an hour ago so climate changes
        # can be spread over minutes, as a real frozen sensor's evidence is.
        # Removing the fixture's equal value first makes this a real change.
        self.base = time() - 3600
        self.hass.states.async_remove(self.homekit_temperature.entity_id)
        self.hass.states.async_set(
            self.homekit_temperature.entity_id,
            "20.04",
            PRECISE_ATTRIBUTES,
            timestamp=self.base,
        )
        manager = MappingManager(
            self.hass, mapping_id, (self.silence_mapping,), options or {}
        )
        await manager.async_start()
        return manager

    async def _climate(
        self, manager: MappingManager, temperature: float, minutes: float
    ) -> None:
        self.hass.states.async_set(
            self.homekit.entity_id,
            "heat",
            self._attributes(temperature),
            timestamp=self.base + minutes * 60,
        )
        await self.hass.async_block_till_done()
        await self._settle_for_test()
        await self.hass.async_block_till_done()

    async def _precise(self, manager: MappingManager, state: str) -> None:
        self.hass.states.async_set(
            self.homekit_temperature.entity_id, state, PRECISE_ATTRIBUTES
        )
        await self.hass.async_block_till_done()
        await self._settle_for_test()
        await self.hass.async_block_till_done()

    def _issue(self) -> ir.IssueEntry | None:
        return ir.async_get(self.hass).async_get_issue(
            DOMAIN,
            silent_temperature_issue_id(self.silence_mapping.mapping_id),
        )

    async def test_frozen_sensor_becomes_silent_then_recovers_on_report(self) -> None:
        """Two climate changes without a new precise value replace divergence."""

        manager = await self._start("temperature_silent")
        mapping_id = self.silence_mapping.mapping_id
        try:
            with (
                patch.object(
                    self.hass.config_entries, "async_reload", return_value=True
                ) as schedule_reload,
            ):
                await self._climate(manager, 21.0, 5)
                diverged = manager.snapshot(mapping_id)
                self.assertIn("homekit_temperature_diverged", diverged.degradation)
                self.assertIn(
                    "homekit_temperature_recovery_pending", diverged.degradation
                )
                self.assertIsNone(self._issue())

                await self._climate(manager, 22.0, 20)
                silent = manager.snapshot(mapping_id)
                self.assertIn(
                    "homekit_temperature_silent", degradation_problem_reasons(silent)
                )
                self.assertNotIn("homekit_temperature_diverged", silent.degradation)
                self.assertNotIn(
                    "homekit_temperature_recovery_pending", silent.degradation
                )
                self.assertIs(
                    SourceHealth.STALE, silent.source_health["homekit_temperature"]
                )
                self.assertEqual(22.0, silent.current_temperature)
                self.assertEqual("homekit", silent.provenance["current_temperature"])
                issue = self._issue()
                assert issue is not None
                self.assertTrue(issue.is_fixable)
                self.assertEqual("homekit_temperature_silent", issue.translation_key)
                self.assertEqual(
                    {
                        "source_entry_id": self.homekit.config_entry_id,
                        "entry_id": manager.entry_id,
                        "mapping_id": mapping_id,
                    },
                    issue.data,
                )
                self.assertEqual(
                    {"mapping": self.silence_mapping.name},
                    issue.translation_placeholders,
                )
                schedule_reload.assert_not_called()

                # A frozen entity can keep re-reporting its old value; that
                # refreshes its report time but answers no climate change.
                await self._precise(manager, "20.04")
                rereported = manager.snapshot(mapping_id)
                self.assertIn("homekit_temperature_silent", rereported.degradation)
                self.assertEqual(
                    "homekit", rereported.provenance["current_temperature"]
                )
                self.assertIsNotNone(self._issue())

                await self._precise(manager, "20.22")
                reported = manager.snapshot(mapping_id)
                self.assertNotIn("homekit_temperature_silent", reported.degradation)
                self.assertIn(
                    "homekit_temperature_recovery_pending", reported.degradation
                )
                self.assertEqual("homekit", reported.provenance["current_temperature"])
                self.assertIsNone(self._issue())

                await self._precise(manager, "22.02")
                recovered = manager.snapshot(mapping_id)
                self.assertEqual(22.02, recovered.current_temperature)
                self.assertEqual(
                    "homekit_temperature", recovered.provenance["current_temperature"]
                )
                self.assertFalse(
                    {
                        "homekit_temperature_silent",
                        "homekit_temperature_recovery_pending",
                    }
                    & set(recovered.degradation)
                )
                self.assertIsNone(self._issue())
        finally:
            await manager.async_stop()

    async def test_answered_climate_changes_are_not_silence(self) -> None:
        """Ordinary paired reports never accumulate silence evidence."""

        manager = await self._start("temperature_answered")
        try:
            with patch(
                "custom_components.ecobee_unified.manager.async_call_later",
                return_value=Mock(),
            ):
                for climate, precise in (
                    (21.0, "21.04"),
                    (22.0, "21.96"),
                    (23.0, "23"),
                ):
                    self.hass.states.async_set(
                        self.homekit.entity_id, "heat", self._attributes(climate)
                    )
                    self.hass.states.async_set(
                        self.homekit_temperature.entity_id,
                        precise,
                        PRECISE_ATTRIBUTES,
                    )
                    await self.hass.async_block_till_done()
                    await self._settle_for_test()
                    snapshot = manager.snapshot(self.silence_mapping.mapping_id)
                    self.assertNotIn("homekit_temperature_silent", snapshot.degradation)
                    self.assertEqual(
                        "homekit_temperature",
                        snapshot.provenance["current_temperature"],
                    )
                self.assertIsNone(self._issue())
        finally:
            await manager.async_stop()

    async def test_opt_in_reload_is_bounded_and_escalates_to_repair(self) -> None:
        """Reload once, then require fresh evidence and respect the cooldown."""

        manager = await self._start(
            "temperature_reload", {CONF_RELOAD_SILENT_TEMPERATURE_SOURCE: True}
        )
        source_entry_id = self.homekit.config_entry_id
        assert source_entry_id is not None
        try:
            with (
                patch.object(
                    self.hass.config_entries, "async_reload", return_value=True
                ) as schedule_reload,
            ):
                await self._climate(manager, 21.0, 5)
                await self._climate(manager, 22.0, 20)
                schedule_reload.assert_awaited_once_with(source_entry_id)
                self.assertIsNone(self._issue())

                # Evidence was reset: one further change is not yet silence.
                await self._climate(manager, 23.0, 30)
                self.assertNotIn(
                    "homekit_temperature_silent",
                    manager.snapshot(self.silence_mapping.mapping_id).degradation,
                )
                await self._climate(manager, 24.0, 40)
                self.assertEqual(1, schedule_reload.call_count)
                issue = self._issue()
                assert issue is not None
                self.assertTrue(issue.is_fixable)

                later = dt_util.utcnow() + timedelta(
                    seconds=SILENT_TEMPERATURE_RELOAD_COOLDOWN_SECONDS
                )
                with patch.object(dt_util, "utcnow", return_value=later):
                    await self._climate(manager, 25.0, 50)
                self.assertEqual(2, schedule_reload.call_count)
                self.assertIsNone(self._issue())
        finally:
            await manager.async_stop()

    async def test_cloud_temperature_preserves_silent_source_recovery(self) -> None:
        """Cloud projection does not disable manual or automatic source recovery."""

        source_entry_id = self.homekit.config_entry_id
        assert source_entry_id is not None
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                mapping_id = f"ecobee_only_{automatic}"
                manager = await self._start(
                    mapping_id,
                    {
                        CONF_READ_POLICIES: {
                            mapping_id: {"current_temperature": "ecobee_only"}
                        },
                        CONF_RELOAD_SILENT_TEMPERATURE_SOURCE: automatic,
                    },
                )
                try:
                    with (
                        patch.object(
                            self.hass.config_entries,
                            "async_reload",
                            return_value=True,
                        ) as reload,
                    ):
                        await self._climate(manager, 21.0, 5)
                        await self._climate(manager, 22.0, 20)
                        if not automatic:
                            self.assertIsNotNone(self._issue())
                            result = await manager.reload.async_repair(
                                mapping_id, source_entry_id
                            )
                            self.assertEqual("success", result)
                        reload.assert_awaited_once_with(source_entry_id)
                        self.assertIsNone(self._issue())
                        self.assertEqual(
                            "ecobee",
                            manager.snapshot(mapping_id).provenance[
                                "current_temperature"
                            ],
                        )
                finally:
                    await manager.async_stop()

    async def test_unowned_pairing_raises_manual_repair(self) -> None:
        """Without one HomeKit entry owning both entities, nothing is reloaded."""

        manager = await self._start(
            "temperature_unowned", {CONF_RELOAD_SILENT_TEMPERATURE_SOURCE: True}
        )
        registry = er.async_get(self.hass)
        registry.async_update_entity(
            self.homekit_temperature.entity_id, config_entry_id=None
        )
        await self.hass.async_block_till_done()
        try:
            with patch.object(
                self.hass.config_entries, "async_reload", return_value=True
            ) as schedule_reload:
                await self._climate(manager, 21.0, 5)
                await self._climate(manager, 22.0, 20)
                schedule_reload.assert_not_called()
                issue = self._issue()
                assert issue is not None
                self.assertFalse(issue.is_fixable)
                self.assertEqual(
                    "homekit_temperature_silent_manual", issue.translation_key
                )
                self.assertIsNone(issue.data)
        finally:
            await manager.async_stop()

    async def _start_fix_flow(
        self, mapping_id: str
    ) -> tuple[MappingManager, MockConfigEntry, ReloadSilentTemperatureSourceFlow, str]:
        manager = await self._start(mapping_id)
        entry = unified_entry(entry_id=manager.entry_id)
        entry.add_to_hass(self.hass)
        entry.runtime_data = EcobeeUnifiedRuntime(manager)
        entry.mock_state(self.hass, ConfigEntryState.LOADED)
        await self._climate(manager, 21.0, 5)
        await self._climate(manager, 22.0, 20)
        source_entry_id = self.homekit.config_entry_id
        assert source_entry_id is not None
        flow = await async_create_fix_flow(
            self.hass,
            silent_temperature_issue_id(mapping_id),
            {
                "source_entry_id": source_entry_id,
                "entry_id": manager.entry_id,
                "mapping_id": self.silence_mapping.mapping_id,
            },
        )
        assert isinstance(flow, ReloadSilentTemperatureSourceFlow)
        flow.hass = self.hass
        return manager, entry, flow, source_entry_id

    async def test_fix_flow_reloads_only_the_named_homekit_entry(self) -> None:
        manager, _, flow, source_entry_id = await self._start_fix_flow("mapping_a")
        issue_id = silent_temperature_issue_id("mapping_a")
        form = await flow.async_step_init()
        self.assertIs(FlowResultType.FORM, form["type"])
        self.assertEqual("confirm", form["step_id"])

        registry = er.async_get(self.hass)
        registry.async_update_entity(
            self.homekit_temperature.entity_id, config_entry_id=None
        )
        try:
            with patch.object(self.hass.config_entries, "async_reload") as reload:
                stale = await flow.async_step_confirm({})
                self.assertEqual("source_entry_missing", stale["reason"])
                reload.assert_not_awaited()
        finally:
            registry.async_update_entity(
                self.homekit_temperature.entity_id, config_entry_id=source_entry_id
            )

        with patch.object(
            self.hass.config_entries, "async_reload", return_value=True
        ) as reload:
            done = await flow.async_step_confirm({})
        reload.assert_awaited_once_with(source_entry_id)
        self.assertIs(FlowResultType.CREATE_ENTRY, done["type"])

        # Recreate silence after the successful reload reset its evidence.
        await self._climate(manager, 23.0, 30)
        await self._climate(manager, 24.0, 40)
        with patch.object(self.hass.config_entries, "async_reload", return_value=False):
            failed = await flow.async_step_confirm({})
        self.assertEqual("source_reload_failed", failed["reason"])

        ecobee_entry_id = self.ecobee.config_entry_id
        assert ecobee_entry_id is not None
        wrong = await async_create_fix_flow(
            self.hass,
            issue_id,
            {
                "source_entry_id": ecobee_entry_id,
                "entry_id": manager.entry_id,
                "mapping_id": self.silence_mapping.mapping_id,
            },
        )
        wrong.hass = self.hass
        with patch.object(self.hass.config_entries, "async_reload") as reload:
            aborted = await wrong.async_step_init()
        reload.assert_not_called()
        self.assertEqual("source_entry_missing", aborted["reason"])

        valid_data = {
            "mapping_id": self.silence_mapping.mapping_id,
            "source_entry_id": source_entry_id,
            "entry_id": manager.entry_id,
        }
        for name, bad_issue, data in (
            ("missing data", issue_id, None),
            ("different issue", silent_temperature_issue_id("other"), valid_data),
            ("numeric source entry ID", issue_id, valid_data | {"source_entry_id": 3}),
            ("numeric unified entry ID", issue_id, valid_data | {"entry_id": 3}),
        ):
            with (
                self.subTest(name),
                self.assertRaises(ValueError),
            ):
                await async_create_fix_flow(self.hass, bad_issue, data)
        await manager.async_stop()

    async def test_fix_flow_does_not_interrupt_admitted_command(self) -> None:
        manager, _, flow, _ = await self._start_fix_flow("repair_busy")
        entered, release = asyncio.Event(), asyncio.Event()

        async def writer(call) -> None:
            entered.set()
            await release.wait()

        self.hass.services.async_register("climate", "set_temperature", writer)
        active = asyncio.create_task(
            manager.commands.async_standard_command(
                self.silence_mapping.mapping_id,
                "set_temperature",
                {"temperature": 23.0},
                None,
            )
        )
        try:
            with patch.object(self.hass.config_entries, "async_reload") as reload:
                await self._wait_for_fixture_event(active, entered)
                self.assertEqual(
                    "source_busy", (await flow.async_step_confirm({}))["reason"]
                )
                release.set()
                await active
                self.assertEqual(
                    "source_busy", (await flow.async_step_confirm({}))["reason"]
                )
                reload.assert_not_awaited()
        finally:
            release.set()
            await self._settle_fixture_tasks(active)
            await manager.async_stop()

    async def test_repair_dispatch_rejects_changed_owner_or_answered_silence(
        self,
    ) -> None:
        for change in ("owner", "precise_value"):
            with self.subTest(change=change):
                mapping_id = f"repair_{change}"
                manager, _, flow, source_id = await self._start_fix_flow(mapping_id)
                caller = None
                try:
                    with patch.object(
                        self.hass.config_entries, "async_reload"
                    ) as reload:
                        caller = asyncio.create_task(flow.async_step_confirm({}))
                        await asyncio.sleep(0)
                        if change == "owner":
                            er.async_get(self.hass).async_update_entity(
                                self.homekit_temperature.entity_id, config_entry_id=None
                            )
                        else:
                            self.hass.states.async_set(
                                self.homekit_temperature.entity_id,
                                "22.02",
                                PRECISE_ATTRIBUTES,
                            )
                            self.assertIs(
                                SourceHealth.STALE,
                                manager.snapshot(mapping_id).source_health[
                                    "homekit_temperature"
                                ],
                            )
                        self.assertEqual(
                            "source_entry_missing", (await caller)["reason"]
                        )
                        reload.assert_not_awaited()
                finally:
                    await manager.async_stop()
                    await self._settle_fixture_tasks(caller)
                    if change == "owner":
                        er.async_get(self.hass).async_update_entity(
                            self.homekit_temperature.entity_id,
                            config_entry_id=source_id,
                        )

    async def test_repair_reload_is_owned_shielded_and_revalidated(self) -> None:
        manager, entry, flow, source_id = await self._start_fix_flow("repair_running")
        entered, release = asyncio.Event(), asyncio.Event()

        async def reload_source(entry_id: str) -> bool:
            entered.set()
            await release.wait()
            return True

        caller = None
        try:
            with patch.object(
                self.hass.config_entries, "async_reload", side_effect=reload_source
            ) as reload:
                caller = asyncio.create_task(flow.async_step_confirm({}))
                await self._wait_for_fixture_event(caller, entered)
                with self.assertRaises(ServiceValidationError):
                    await manager.commands.async_resume_program("repair_running", None)
                other = asyncio.create_task(flow.async_step_confirm({}))
                await asyncio.sleep(0)
                caller.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await caller
                self.assertTrue(manager.reload.is_reloading(source_id))
                release.set()
                self.assertIs(FlowResultType.CREATE_ENTRY, (await other)["type"])
                reload.assert_awaited_once_with(source_id)
                entry.mock_state(self.hass, ConfigEntryState.NOT_LOADED)
                unloaded = await flow.async_step_confirm({})
                self.assertEqual("source_entry_missing", unloaded["reason"])
        finally:
            release.set()
            await manager.async_stop()
