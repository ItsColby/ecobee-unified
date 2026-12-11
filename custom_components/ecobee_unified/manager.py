"""State subscriptions, normalization, repairs, and command routing."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import Any

from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    UnitOfTemperature,
)
from homeassistant.core import (
    Event,
    EventStateReportedData,
    HomeAssistant,
    callback,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    EventStateChangedData,
    async_call_later,
    async_track_state_report_event,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .command_service import CommandService
from .const import (
    CONF_ECOBEE_STALE_SECONDS,
    CONF_HOMEKIT_PRESET_ENTITY,
    CONF_READ_POLICIES,
    DEFAULT_ECOBEE_STALE_SECONDS,
    DOMAIN,
    HOMEKIT_PAIR_SETTLE_SECONDS,
    SIGNAL_SNAPSHOT_UPDATED,
)
from .issue_ids import mapping_issue_id
from .manager_sources import SourceReader, _state_age_seconds
from .models import (
    UNAVAILABLE_STATES,
    CommandSummary,
    MappingConfig,
    NormalizedSnapshot,
    RawSource,
    SourceHealth,
    build_snapshot,
    finite_number,
    homekit_temperature_agrees,
    mapping_unique_ids,
)
from .silent_source_reload import SilentSourceReload
from .source_contracts import (
    SOURCE_ROLES,
    PhysicalIdentityStatus,
    SensorContract,
    physical_identity_status,
)
from .source_watch import NOT_MINE, SourceWatch
from .temperature_quality import (
    PreciseTemperatureGuard,
    SourceIdentity,
    TemperatureObservation,
    TemperatureVerdict,
)


@dataclass(frozen=True, slots=True)
class _PendingDeadline[Payload]:
    cancel: Callable[[], None]
    payload: Payload


type SettlePayload = dict[str, datetime] | TemperatureObservation


class MappingManager:
    """Own all state interpretation for one Ecobee Unified config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        mappings: tuple[MappingConfig, ...],
        options: Mapping[str, Any],
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.mappings = mappings
        self._mapping_by_id = {item.mapping_id: item for item in mappings}
        self._snapshots: dict[str, NormalizedSnapshot] = {}
        self.sources = SourceReader(hass)
        self.commands = CommandService(self, self.sources, options)
        self.reload = SilentSourceReload(self, options)
        self._options = options
        self._unsub_stale_refreshes: dict[str, Callable[[], None]] = {}
        self._settles: dict[str, _PendingDeadline[SettlePayload]] = {}
        self._guards = {
            mapping.mapping_id: PreciseTemperatureGuard() for mapping in mappings
        }
        unique_ids = {
            unique_id: mapping
            for mapping in mappings
            for _domain, unique_id in mapping_unique_ids(mapping)
        }
        self._unsub_state_report: Callable[[], None] | None = None
        self._watch = SourceWatch(
            hass,
            entry_id,
            references={
                reference
                for mapping in mappings
                for reference in _source_references(mapping)
                if reference
            },
            resolve=self.resolve_entity_id,
            active=lambda: not self.commands.stopped,
            on_state=self._handle_state_event,
            refresh=self.refresh_all,
            relink=lambda unique_id: (
                self.sources.source_device_id(unique_ids[unique_id].homekit_entity)
                if unique_id in unique_ids
                else NOT_MINE
            ),
            resubscribed=self.resubscribe_reports,
        )

    async def async_start(self) -> None:
        """Start subscriptions and build initial snapshots."""

        self.commands.require_admission()
        self._watch.start()
        self.refresh_all()

    async def async_stop(self) -> None:
        """Close admission and stop callbacks without retrying dispatched effects."""

        self.commands.stop()
        self._watch.stop()
        if self._unsub_state_report:
            self._unsub_state_report()
            self._unsub_state_report = None
        for unsubscribe in self._unsub_stale_refreshes.values():
            unsubscribe()
        self._unsub_stale_refreshes.clear()
        for pending in self._settles.values():
            pending.cancel()
        self._settles.clear()
        self._guards.clear()
        for mapping in self.mappings:
            ir.async_delete_issue(
                self.hass, DOMAIN, mapping_issue_id(mapping.mapping_id)
            )
        await self.reload.async_stop()

    @staticmethod
    def signal(mapping_id: str) -> str:
        """Return the dispatcher signal for one mapping's snapshot."""

        return f"{SIGNAL_SNAPSHOT_UPDATED}_{mapping_id}"

    def snapshot(self, mapping_id: str) -> NormalizedSnapshot:
        """Return the current immutable snapshot."""

        return self._snapshots[mapping_id]

    def diagnostic_source_ages(self, mapping_id: str) -> dict[str, int | None]:
        """Return request-time ages for sources present in the cached snapshot."""

        snapshot = self.snapshot(mapping_id)
        mapping = self._mapping_by_id[mapping_id]
        references = {
            role.health_key: getattr(mapping, key)
            for key, role in SOURCE_ROLES.items()
            if role.health_key is not None
        }
        now = dt_util.utcnow()
        ages: dict[str, int | None] = {}
        for source_name in snapshot.source_health:
            reference = references[source_name]
            entity_id = self.resolve_entity_id(reference) if reference else None
            state = self.hass.states.get(entity_id) if entity_id else None
            ages[source_name] = (
                _state_age_seconds(state.last_reported, now)
                if source_name in snapshot.sources_with_age and state is not None
                else None
            )
        return ages

    def diagnostic_command_summary(self, mapping_id: str) -> CommandSummary:
        """Return request-time command age without republishing entity state."""

        return self.commands.summary(mapping_id)

    def resolve_entity_id(self, entity_reference: str) -> str | None:
        """Resolve a stable entity-registry ID without guessing by name."""

        return er.async_resolve_entity_id(er.async_get(self.hass), entity_reference)

    def refresh_all(self) -> None:
        """Rebuild one snapshot per mapping."""

        for mapping in self.mappings:
            self._cancel_pair_settle(mapping.mapping_id)
            self.refresh_mapping(mapping.mapping_id)

    def refresh_mapping(
        self,
        mapping_id: str,
        *,
        observation_revision: int | None = None,
        report_times: Mapping[str, datetime] | None = None,
    ) -> None:
        """Synchronously normalize and publish one mapping."""

        self._refresh_mapping(mapping_id, observation_revision, report_times)

    def _refresh_mapping(
        self,
        mapping_id: str,
        observation_revision: int | None = None,
        report_times: Mapping[str, datetime] | None = None,
        *,
        settled: bool | TemperatureObservation = False,
    ) -> None:
        """Normalize mapped states once and publish every projection from it."""

        if self.commands.stopped:
            return
        mapping = self._mapping_by_id[mapping_id]
        now = dt_util.utcnow()
        ecobee_stale_seconds = int(
            self._options.get(CONF_ECOBEE_STALE_SECONDS, DEFAULT_ECOBEE_STALE_SECONDS)
        )
        homekit_device_id = self.sources.source_device_id(mapping.homekit_entity)
        ecobee_device_id = self.sources.source_device_id(mapping.ecobee_entity)
        identity_status = physical_identity_status(
            self.hass, mapping.homekit_entity, mapping.ecobee_entity
        )
        physical_identity_proven = identity_status is PhysicalIdentityStatus.MATCH
        homekit = self.sources.climate_raw_source(
            mapping.homekit_entity,
            None,
            now=now,
            report_times=report_times,
            required_device_id=homekit_device_id,
        )
        ecobee_observed = self.sources.climate_raw_source(
            mapping.ecobee_entity,
            ecobee_stale_seconds,
            now=now,
            report_times=report_times,
        )
        ecobee = (
            ecobee_observed
            if physical_identity_proven
            else self.sources.invalid_source(ecobee_observed)
        )
        homekit_preset = None
        homekit_preset_writable = False
        if preset_reference := mapping.homekit_preset_entity:
            homekit_preset = self.sources.raw_source(
                preset_reference,
                None,
                now=now,
                report_times=report_times,
                required_device_id=homekit_device_id,
            )
            if homekit_preset.health in {SourceHealth.HEALTHY, SourceHealth.UNKNOWN}:
                validator = SOURCE_ROLES[CONF_HOMEKIT_PRESET_ENTITY].validator
                assert validator is not None
                homekit_preset_writable = validator(self.hass, preset_reference)
                if not homekit_preset_writable:
                    homekit_preset = self.sources.invalid_source(homekit_preset)
        homekit_temperature = self.sources.temperature_raw_source(
            mapping.homekit_temperature_entity,
            homekit,
            now=now,
            report_times=report_times,
            required_device_id=homekit_device_id,
        )
        temperature = self._observe_temperature(
            mapping, homekit, homekit_temperature, now, settled
        )
        if temperature.silent:
            assert homekit_temperature is not None
            homekit_temperature = replace(
                homekit_temperature, health=SourceHealth.STALE
            )
        cloud_sensors = {
            role.health_key: self.sources.air_quality_raw_source(
                getattr(mapping, key),
                role.validator,
                ecobee_stale_seconds,
                now=now,
                report_times=report_times,
                required_device_id=ecobee_device_id,
                physical_identity_proven=physical_identity_proven,
            )
            for key, role in SOURCE_ROLES.items()
            if role.health_key is not None
            and isinstance(role.validator, SensorContract)
        }
        homekit_clear_hold_writable = (
            self.sources.homekit_action_writer(mapping, "clear_hold") is not None
        )
        snapshot = build_snapshot(
            homekit,
            ecobee,
            homekit_preset=homekit_preset,
            homekit_temperature=homekit_temperature,
            homekit_temperature_recovery_pending=temperature.recovery_pending,
            read_policies=self._options.get(CONF_READ_POLICIES, {}).get(mapping_id, {}),
            cloud_sensors=cloud_sensors,
            command=self.commands.summary(mapping_id),
            homekit_preset_writable=homekit_preset_writable,
            homekit_clear_hold_writable=homekit_clear_hold_writable,
            temperature_step_fusion_proven=physical_identity_proven,
            physical_identity_proven=physical_identity_proven,
            physical_identity_mismatch=(
                identity_status is PhysicalIdentityStatus.MISMATCH
            ),
            ecobee_notify_writable=(
                physical_identity_proven
                and self.sources.writer_entity_id(
                    mapping.ecobee_notify_entity,
                    required_device_id=ecobee_device_id,
                )
                is not None
            ),
        )
        if observation_revision is not None and self.commands.observe(
            mapping_id, observation_revision, snapshot
        ):
            snapshot = replace(snapshot, command=self.commands.summary(mapping_id))
        self._snapshots[mapping_id] = snapshot
        self._schedule_stale_refresh(
            mapping_id,
            (ecobee, *cloud_sensors.values()),
            ecobee_stale_seconds,
            temperature.silence_at,
            now,
        )
        self.sources.refresh_mapping_issue(mapping)
        self.reload.update_issue(mapping, temperature.silent)
        self.reload.retry()
        async_dispatcher_send(self.hass, self.signal(mapping_id))

    @callback
    def _handle_state_event(self, event: Event[EventStateChangedData]) -> None:
        if self.commands.stopped:
            return
        entity_id = event.data["entity_id"]
        for mapping in self.mappings:
            if not any(
                reference and entity_id == self.resolve_entity_id(reference)
                for reference in _source_references(mapping)
            ):
                continue
            self._record_climate_temperature_change(mapping, entity_id, event)
            observation_revision = self._observation_revision(mapping, entity_id)
            new_state = event.data["new_state"]
            report_times = (
                {entity_id: new_state.last_updated} if new_state is not None else None
            )
            if observation_revision is None and self._is_routine_paired_homekit_event(
                mapping, entity_id, event
            ):
                self._schedule_homekit_settle(mapping.mapping_id, report_times)
                continue
            merged_report_times = self._cancel_pair_settle(mapping.mapping_id)
            if report_times is not None:
                merged_report_times.update(report_times)
            self.refresh_mapping(
                mapping.mapping_id,
                observation_revision=observation_revision,
                report_times=merged_report_times or None,
            )

    def _is_routine_paired_homekit_event(
        self,
        mapping: MappingConfig,
        entity_id: str,
        event: Event[EventStateChangedData],
    ) -> bool:
        """Return whether a healthy paired HomeKit update may briefly settle."""

        if mapping.homekit_temperature_entity is None:
            return False
        precise_entity_id = self.resolve_entity_id(mapping.homekit_temperature_entity)
        if entity_id not in (
            self.resolve_entity_id(mapping.homekit_entity),
            precise_entity_id,
        ):
            return False
        old_state = event.data.get("old_state")
        new_state = event.data["new_state"]
        if (
            old_state is None
            or new_state is None
            or old_state.state in UNAVAILABLE_STATES
            or new_state.state in UNAVAILABLE_STATES
        ):
            return False
        if entity_id == precise_entity_id:
            return True
        return old_state.attributes.get(
            "current_temperature"
        ) != new_state.attributes.get("current_temperature")

    def _schedule_homekit_settle(
        self,
        mapping_id: str,
        report_times: Mapping[str, datetime] | None,
    ) -> None:
        """Coalesce sequential climate/temperature reports for one mapping."""

        self._guards[mapping_id].cancel_candidate()
        merged_report_times = self._cancel_pair_settle(mapping_id)
        if report_times is not None:
            merged_report_times.update(report_times)
        self._schedule_settle(mapping_id, merged_report_times)

    def _schedule_settle(self, mapping_id: str, payload: SettlePayload) -> None:
        if pending := self._settles.pop(mapping_id, None):
            pending.cancel()
        cancel = async_call_later(
            self.hass,
            HOMEKIT_PAIR_SETTLE_SECONDS,
            partial(self._handle_settle, mapping_id, payload),
        )
        self._settles[mapping_id] = _PendingDeadline(cancel, payload)

    @callback
    def _handle_settle(
        self, mapping_id: str, payload: SettlePayload, _now: datetime
    ) -> None:
        pending = self._settles.get(mapping_id)
        if pending is None or pending.payload is not payload:
            return
        del self._settles[mapping_id]
        if isinstance(payload, TemperatureObservation):
            self._guards[mapping_id].cancel_candidate()
            self._refresh_mapping(mapping_id, settled=payload)
        else:
            self._refresh_mapping(mapping_id, report_times=payload, settled=True)

    def _cancel_pair_settle(self, mapping_id: str) -> dict[str, datetime]:
        pending = self._settles.get(mapping_id)
        if pending is not None and isinstance(pending.payload, dict):
            del self._settles[mapping_id]
            pending.cancel()
            return pending.payload
        return {}

    def _temperature_source_identity(
        self, mapping: MappingConfig
    ) -> SourceIdentity | None:
        """Identify actual registry associations independently of entity names."""

        if not mapping.homekit_temperature_entity:
            return None
        registry = er.async_get(self.hass)
        climate = registry.async_get(mapping.homekit_entity)
        precise = registry.async_get(mapping.homekit_temperature_entity)
        if (
            climate is None
            or precise is None
            or climate.device_id is None
            or precise.device_id != climate.device_id
            or dr.async_get(self.hass).async_get(climate.device_id) is None
        ):
            return None
        return climate.id, climate.device_id, precise.id, precise.device_id

    def _observe_temperature(
        self,
        mapping: MappingConfig,
        homekit: RawSource,
        precise: RawSource | None,
        now: datetime,
        settled: bool | TemperatureObservation,
    ) -> TemperatureVerdict:
        mapping_id = mapping.mapping_id
        guard = self._guards[mapping_id]
        identity = self._temperature_source_identity(mapping)
        agrees = homekit_temperature_agrees(precise, homekit)
        observation = None
        if identity is not None and agrees is not None and precise is not None:
            assert precise.state is not None
            observation = TemperatureObservation(
                identity,
                TemperatureConverter.convert(
                    float(precise.state),
                    UnitOfTemperature(homekit.attributes[ATTR_UNIT_OF_MEASUREMENT]),
                    UnitOfTemperature.CELSIUS,
                ),
            )
        pending = self._settles.get(mapping_id)
        verdict = guard.observe(
            identity,
            observation,
            agrees,
            precise_changed_at=self._precise_changed_at(mapping, precise),
            precise_usable=precise is not None and precise.usable,
            now=now,
            pair_pending=pending is not None and isinstance(pending.payload, dict),
            settled=settled,
        )
        self._sync_mismatch_settle(mapping_id, guard.candidate, pending)
        return verdict

    def _sync_mismatch_settle(
        self,
        mapping_id: str,
        candidate: TemperatureObservation | None,
        pending: _PendingDeadline[SettlePayload] | None,
    ) -> None:
        if candidate is not None:
            if pending is None or pending.payload is not candidate:
                self._schedule_settle(mapping_id, candidate)
        elif pending is not None and isinstance(
            pending.payload, TemperatureObservation
        ):
            del self._settles[mapping_id]
            pending.cancel()

    def _record_climate_temperature_change(
        self,
        mapping: MappingConfig,
        entity_id: str,
        event: Event[EventStateChangedData],
    ) -> None:
        """Remember a rounded climate change that the precise sensor must answer."""

        if (
            mapping.homekit_temperature_entity is None
            or entity_id != self.resolve_entity_id(mapping.homekit_entity)
        ):
            return
        old_state = event.data.get("old_state")
        new_state = event.data["new_state"]
        if old_state is None or new_state is None:
            return
        before = finite_number(old_state.attributes.get("current_temperature"))
        after = finite_number(new_state.attributes.get("current_temperature"))
        if before is None or after is None or before == after:
            return
        # A precise answer and further climate changes can share a settle window.
        # Prune answered evidence before bounding the retained climate changes,
        # using the same validity contract as snapshot construction.
        now = dt_util.utcnow()
        homekit_device_id = self.sources.source_device_id(mapping.homekit_entity)
        homekit = self.sources.climate_raw_source(
            mapping.homekit_entity,
            None,
            now=now,
            report_times=None,
            required_device_id=homekit_device_id,
        )
        precise = self.sources.temperature_raw_source(
            mapping.homekit_temperature_entity,
            homekit,
            now=now,
            report_times=None,
            required_device_id=homekit_device_id,
        )
        self._guards[mapping.mapping_id].climate_changed(
            self._temperature_source_identity(mapping),
            new_state.last_updated,
            self._precise_changed_at(mapping, precise),
        )

    def _precise_changed_at(
        self, mapping: MappingConfig, precise: RawSource | None
    ) -> datetime | None:
        if (
            precise is None
            or not precise.usable
            or mapping.homekit_temperature_entity is None
        ):
            return None
        entity_id = self.resolve_entity_id(mapping.homekit_temperature_entity)
        state = self.hass.states.get(entity_id) if entity_id else None
        return state.last_changed if state is not None else None

    def temperature_source_is_silent(self, mapping_id: str) -> bool:
        """Use source health regardless of the selected temperature projection."""

        snapshot = self._snapshots.get(mapping_id)
        return (
            snapshot is not None
            and snapshot.source_health.get("homekit_temperature") is SourceHealth.STALE
        )

    def reset_temperature_silence(self, mapping_id: str) -> None:
        self._guards[mapping_id].reset_silence()

    @callback
    def _handle_state_report_event(self, event: Event[EventStateReportedData]) -> None:
        """Observe command confirmation or recovery from cadence-backed staleness."""

        entity_id = event.data["entity_id"]
        for mapping in self.mappings:
            revision = self._observation_revision(mapping, entity_id)
            stale_recovery = any(
                entity_id == self.resolve_entity_id(reference)
                and self.snapshot(mapping.mapping_id).source_health.get(health_key)
                is SourceHealth.STALE
                for health_key, reference in _ecobee_report_sources(mapping)
                if reference is not None
            )
            if revision is None and not stale_recovery:
                continue
            self.refresh_mapping(
                mapping.mapping_id,
                observation_revision=revision,
            )

    def _observation_revision(
        self, mapping: MappingConfig, entity_id: str
    ) -> int | None:
        operation = self.commands.pending_operation(mapping.mapping_id)
        reference = self.sources.confirmation_reference(mapping, operation)
        if reference and entity_id == self.resolve_entity_id(reference):
            return self.commands.pending_revision(mapping.mapping_id)
        return None

    @callback
    def _handle_stale_refresh(
        self, mapping_id: str, _now: datetime | None = None
    ) -> None:
        self._unsub_stale_refreshes.pop(mapping_id, None)
        self.refresh_mapping(mapping_id)

    def _schedule_stale_refresh(
        self,
        mapping_id: str,
        sources: tuple[RawSource | None, ...],
        stale_seconds: int,
        silence_deadline: datetime | None,
        now: datetime,
    ) -> None:
        if unsubscribe := self._unsub_stale_refreshes.pop(mapping_id, None):
            unsubscribe()
        delays = [
            max(1.0, stale_seconds - source.age_seconds + 1)
            for source in sources
            if source is not None
            and source.health is SourceHealth.HEALTHY
            and source.age_seconds is not None
        ]
        if silence_deadline is not None:
            delays.append((silence_deadline - now).total_seconds())
        if delays:
            self._unsub_stale_refreshes[mapping_id] = async_call_later(
                self.hass,
                min(delays),
                partial(self._handle_stale_refresh, mapping_id),
            )

    def resubscribe_reports(self) -> None:
        if self._unsub_state_report:
            self._unsub_state_report()
            self._unsub_state_report = None
        observed_entity_ids: set[str] = set()
        for mapping in self.mappings:
            observed_entity_ids.update(
                resolved
                for _, reference in _ecobee_report_sources(mapping)
                if reference and (resolved := self.resolve_entity_id(reference))
            )
            operation = self.commands.pending_operation(mapping.mapping_id)
            if operation is None:
                continue
            reference = self.sources.confirmation_reference(mapping, operation)
            if (
                reference
                and reference != mapping.ecobee_entity
                and (resolved := self.resolve_entity_id(reference))
            ):
                observed_entity_ids.add(resolved)
        self._unsub_state_report = async_track_state_report_event(
            self.hass, observed_entity_ids, self._handle_state_report_event
        )


def _ecobee_report_sources(
    mapping: MappingConfig,
) -> tuple[tuple[str, str | None], ...]:
    """Return the cadence-backed Ecobee sources by health key."""

    return tuple(
        (role.health_key, getattr(mapping, key))
        for key, role in SOURCE_ROLES.items()
        if role.cadence_backed and role.health_key is not None
    )


def _source_references(mapping: MappingConfig) -> tuple[str | None, ...]:
    """Return references for all mapped source roles."""

    return tuple(getattr(mapping, key) for key in SOURCE_ROLES)
