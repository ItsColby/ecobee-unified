"""Validated, tracked command routing for mapped writers."""

from __future__ import annotations

from asyncio import FIRST_COMPLETED, CancelledError, Lock, create_task, gather, wait
from asyncio import Event as AsyncEvent
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any, NoReturn

from homeassistant.components.climate.const import ClimateEntityFeature, HVACMode
from homeassistant.core import (
    Context,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later

from .commands import CommandTracker
from .const import (
    CONF_CONFIRMATION_SECONDS,
    CONF_ECOBEE_STALE_SECONDS,
    DEFAULT_CONFIRMATION_SECONDS,
    DEFAULT_ECOBEE_STALE_SECONDS,
    DOMAIN,
    MAX_FAN_RUNTIME_MINUTES,
    MIN_FAN_RUNTIME_MINUTES,
    SERVICE_CREATE_VACATION,
    SERVICE_SET_SENSORS_USED_IN_CLIMATE,
)
from .manager_sources import SourceReader
from .models import (
    CommandSummary,
    MappingConfig,
    NormalizedSnapshot,
    NotEqual,
    finite_number,
)
from .source_contracts import (
    PhysicalIdentityStatus,
    physical_identity_status,
)

if TYPE_CHECKING:
    from .manager import MappingManager


def raise_validation(translation_key: str) -> NoReturn:
    """Raise one translated action validation error."""

    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=translation_key,
    )


class CommandService:
    """Own command admission, serialization, tracking and confirmation."""

    def __init__(
        self, manager: MappingManager, sources: SourceReader, options: Mapping[str, Any]
    ) -> None:
        self._manager = manager
        self._sources = sources
        self.hass = manager.hass
        self._options = options
        self._mapping_by_id = {
            mapping.mapping_id: mapping for mapping in manager.mappings
        }
        self._command_locks = {mapping_id: Lock() for mapping_id in self._mapping_by_id}
        self._admitted_commands = dict.fromkeys(self._mapping_by_id, 0)
        self._stopped = AsyncEvent()
        self._tracker = CommandTracker()
        self._unsub_timeouts: dict[str, Callable[[], None]] = {}

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    async def async_wait_stopped(self) -> None:
        """Wait for admission to close."""

        await self._stopped.wait()

    def stop(self) -> None:
        """Close admission while letting dispatched calls return to their callers."""

        self._stopped.set()
        for mapping_id in self._mapping_by_id:
            if (revision := self._tracker.pending_revision(mapping_id)) is not None:
                self._tracker.unconfirm(mapping_id, revision)
        for unsubscribe in self._unsub_timeouts.values():
            unsubscribe()
        self._unsub_timeouts.clear()

    def summary(self, mapping_id: str) -> CommandSummary:
        return self._tracker.summary(mapping_id)

    def pending_operation(self, mapping_id: str) -> str | None:
        return self._tracker.pending_operation(mapping_id)

    def pending_revision(self, mapping_id: str) -> int | None:
        return self._tracker.pending_revision(mapping_id)

    def observe(
        self, mapping_id: str, revision: int, snapshot: NormalizedSnapshot
    ) -> bool:
        if not self._tracker.observe(mapping_id, revision, snapshot):
            return False
        self._cancel_timeout(mapping_id)
        self._manager.resubscribe_reports()
        return True

    def _homekit_entry_id(self, mapping: MappingConfig) -> str | None:
        """Resolve the shared lifecycle owner, even without a precise selection."""

        entry = er.async_get(self.hass).async_get(mapping.homekit_entity)
        return entry.config_entry_id if entry else None

    def has_commands(self, source_entry_id: str) -> bool:
        return any(
            self._homekit_entry_id(mapping) == source_entry_id
            and (
                self._admitted_commands[mapping.mapping_id] > 0
                or self._tracker.pending_operation(mapping.mapping_id) is not None
            )
            for mapping in self._manager.mappings
        )

    def _require_source_available(self, mapping_id: str) -> None:
        """Require an active manager and a source outside recovery."""

        self.require_admission()
        if self._manager.reload.is_reloading(
            self._homekit_entry_id(self._mapping_by_id[mapping_id])
        ):
            raise_validation("source_recovery_in_progress")

    async def async_standard_command(
        self,
        mapping_id: str,
        service: str,
        service_data: Mapping[str, Any],
        context: Context | None,
    ) -> None:
        """Call exactly one HomeKit writer without retry."""

        async with self._command_slot(mapping_id):
            mapping = self._mapping_by_id[mapping_id]
            snapshot = self._manager.snapshot(mapping_id)
            entity_id = self._manager.resolve_entity_id(mapping.homekit_entity)
            if not snapshot.homekit_writable or entity_id is None:
                raise_validation("homekit_writer_unavailable")
            expected = validate_standard_command(snapshot, service, service_data)
            if service == "set_humidity":
                service_data = {"humidity": expected["target_humidity"]}
            await self._async_tracked_call(
                mapping_id,
                service,
                "climate",
                service,
                {**service_data, "entity_id": entity_id},
                expected,
                context,
                "homekit_command_failed",
            )

    async def async_vendor_action(
        self,
        mapping_id: str,
        service: str,
        service_data: Mapping[str, Any],
        context: Context | None,
    ) -> None:
        """Submit one Ecobee effect that has no honest state confirmation."""

        async with self._command_slot(mapping_id):
            entity_id = self._vendor_writer_entity(mapping_id, service)
            self._validate_vendor_action(mapping_id, service, service_data)
            await self._async_tracked_call(
                mapping_id,
                service,
                "ecobee",
                service,
                {**service_data, "entity_id": entity_id},
                None,
                context,
                "ecobee_command_failed",
            )

    async def async_resume_program(
        self, mapping_id: str, context: Context | None
    ) -> None:
        """Submit one mapped local clear-hold action without false confirmation."""

        async with self._command_slot(mapping_id):
            mapping = self._mapping_by_id[mapping_id]
            button_id = self._sources.homekit_action_writer(mapping, "clear_hold")
            if button_id is None:
                raise_validation("homekit_writer_unavailable")
            await self._async_tracked_call(
                mapping_id,
                "press",
                "button",
                "press",
                {"entity_id": button_id},
                None,
                context,
                "homekit_command_failed",
            )

    async def async_set_preset_mode(
        self, mapping_id: str, preset_mode: str, context: Context | None
    ) -> None:
        """Select one capability-advertised HomeKit preset exactly once."""

        async with self._command_slot(mapping_id):
            mapping = self._mapping_by_id[mapping_id]
            snapshot = self._manager.snapshot(mapping_id)
            entity_id = (
                self._sources.homekit_action_writer(mapping, "preset")
                if snapshot.homekit_preset_writable
                else None
            )
            if entity_id is None or preset_mode not in snapshot.preset_modes:
                raise_validation("unsupported_preset_mode")
            await self._async_tracked_call(
                mapping_id,
                "set_preset_mode",
                "select",
                "select_option",
                {"entity_id": entity_id, "option": preset_mode},
                {"preset_mode": preset_mode},
                context,
                "homekit_command_failed",
            )

    async def async_set_minimum_fan_runtime(
        self, mapping_id: str, minutes: float, context: Context | None
    ) -> None:
        """Route the documented Ecobee fan-minimum action."""

        numeric_minutes = finite_number(minutes)
        if (
            numeric_minutes is None
            or not numeric_minutes.is_integer()
            or not MIN_FAN_RUNTIME_MINUTES <= numeric_minutes <= MAX_FAN_RUNTIME_MINUTES
            or int(numeric_minutes) % 5 != 0
        ):
            raise_validation("invalid_fan_runtime")
        aligned_minutes = int(numeric_minutes)
        service = "set_fan_min_on_time"
        async with self._command_slot(mapping_id):
            entity_id = self._vendor_writer_entity(mapping_id, service)
            await self._async_tracked_call(
                mapping_id,
                service,
                "ecobee",
                service,
                {"fan_min_on_time": aligned_minutes, "entity_id": entity_id},
                {"minimum_fan_runtime": aligned_minutes},
                context,
                "ecobee_command_failed",
            )

    async def async_send_notification(
        self, mapping_id: str, message: str, context: Context | None
    ) -> None:
        """Forward one message to the explicitly mapped Ecobee notify entity."""

        async with self._command_slot(mapping_id):
            mapping = self._mapping_by_id[mapping_id]
            entity_id = (
                self._manager.resolve_entity_id(mapping.ecobee_notify_entity)
                if mapping.ecobee_notify_entity
                else None
            )
            if (
                not message.strip()
                or entity_id is None
                or not self._manager.snapshot(mapping_id).ecobee_notify_writable
                or not self.hass.services.has_service("notify", "send_message")
            ):
                raise_validation("ecobee_notification_unavailable")
            try:
                await self.hass.services.async_call(
                    "notify",
                    "send_message",
                    {"message": message},
                    blocking=True,
                    context=context,
                    target={"entity_id": entity_id},
                )
            except Exception:  # noqa: BLE001 - source services may raise arbitrary errors
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="ecobee_notification_failed",
                ) from None

    async def _async_tracked_call(
        self,
        mapping_id: str,
        operation: str,
        domain: str,
        service: str,
        service_data: dict[str, Any],
        expected: Mapping[str, Any] | None,
        context: Context | None,
        error_key: str,
    ) -> None:
        """Track one write, using None expectations for submitted-only effects."""

        revision = self._tracker.begin(
            mapping_id, operation, expected if expected is not None else {}
        )
        self._cancel_timeout(mapping_id)
        if expected is not None:
            self._manager.resubscribe_reports()
        self._manager.refresh_mapping(mapping_id)
        try:
            await self.hass.services.async_call(
                domain,
                service,
                service_data,
                blocking=True,
                context=context,
            )
        except (CancelledError, Exception) as error:
            cancelled = isinstance(error, CancelledError)
            transition = self._tracker.unconfirm if cancelled else self._tracker.fail
            if transition(mapping_id, revision) and not self._stopped.is_set():
                self._manager.resubscribe_reports()
                self._manager.refresh_mapping(mapping_id)
            if cancelled:
                raise
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=error_key,
            ) from None

        if self._stopped.is_set():
            return
        accepted = (
            self._tracker.accept_write(mapping_id, revision)
            if expected is not None
            else self._tracker.submit(mapping_id, revision)
        )
        if not accepted:
            return
        self._manager.resubscribe_reports()
        if (
            expected is not None
            and self._tracker.pending_revision(mapping_id) == revision
        ):
            self._replace_timeout(mapping_id, revision)
        self._manager.refresh_mapping(mapping_id)

    def require_admission(self) -> None:
        """A stopped manager can never become a command writer again."""

        if self._stopped.is_set():
            raise_validation("command_unavailable")

    @asynccontextmanager
    async def _command_slot(self, mapping_id: str) -> AsyncIterator[None]:
        """Keep FIFO dispatch while rejecting queued commands promptly on stop."""

        self._require_source_available(mapping_id)
        self._admitted_commands[mapping_id] += 1
        lock = self._command_locks[mapping_id]
        acquire = create_task(lock.acquire())
        stopped = create_task(self._stopped.wait())
        try:
            await wait((acquire, stopped), return_when=FIRST_COMPLETED)
            self._require_source_available(mapping_id)
            # Source events may still be queued. Read current registry/state
            # contracts after admission, before validating or tracking an effect.
            self._manager.refresh_mapping(mapping_id)
            yield
        finally:
            for task in (acquire, stopped):
                if not task.done():
                    task.cancel()
            try:
                await gather(acquire, stopped, return_exceptions=True)
            finally:
                if (
                    acquire.done()
                    and not acquire.cancelled()
                    and acquire.exception() is None
                    and acquire.result()
                ):
                    lock.release()
                self._admitted_commands[mapping_id] -= 1
                self._manager.reload.retry()

    def _validate_vendor_action(
        self, mapping_id: str, service: str, service_data: Mapping[str, Any]
    ) -> None:
        """Reject queued actions whose bounds or selected-device ownership changed."""

        if service == SERVICE_CREATE_VACATION:
            validated_vacation_temperature(
                self._manager.snapshot(mapping_id), service_data.get("cool_temp")
            )
            validated_vacation_temperature(
                self._manager.snapshot(mapping_id), service_data.get("heat_temp")
            )
        elif (
            service == SERVICE_SET_SENSORS_USED_IN_CLIMATE
            and not self.ecobee_sensor_devices_valid(
                mapping_id, service_data["device_ids"]
            )
        ):
            raise_validation("invalid_sensor_selection")

    def ecobee_sensor_devices_valid(
        self, mapping_id: str, device_ids: list[str]
    ) -> bool:
        return self._sources.ecobee_sensor_devices_valid(
            self._mapping_by_id[mapping_id], device_ids
        )

    def _vendor_writer_entity(self, mapping_id: str, service: str) -> str:
        """Resolve one healthy mapped Ecobee writer for a supported action."""

        mapping = self._mapping_by_id[mapping_id]
        entity_id = self._manager.resolve_entity_id(mapping.ecobee_entity)
        identity_proven = (
            physical_identity_status(
                self.hass, mapping.homekit_entity, mapping.ecobee_entity
            )
            is PhysicalIdentityStatus.MATCH
        )
        source = self._sources.raw_source(
            mapping.ecobee_entity,
            int(
                self._options.get(
                    CONF_ECOBEE_STALE_SECONDS, DEFAULT_ECOBEE_STALE_SECONDS
                )
            ),
        )
        if (
            entity_id is None
            or not identity_proven
            or not source.usable
            or not self.hass.services.has_service("ecobee", service)
        ):
            raise_validation("ecobee_writer_unavailable")
        return entity_id

    @callback
    def _handle_timeout(
        self, mapping_id: str, revision: int, _now: datetime | None = None
    ) -> None:
        self._unsub_timeouts.pop(mapping_id, None)
        if self._tracker.unconfirm(mapping_id, revision):
            self._manager.resubscribe_reports()
            self._manager.refresh_mapping(mapping_id)

    def _replace_timeout(self, mapping_id: str, revision: int) -> None:
        self._cancel_timeout(mapping_id)
        seconds = int(
            self._options.get(CONF_CONFIRMATION_SECONDS, DEFAULT_CONFIRMATION_SECONDS)
        )
        self._unsub_timeouts[mapping_id] = async_call_later(
            self.hass,
            seconds,
            partial(self._handle_timeout, mapping_id, revision),
        )

    def _cancel_timeout(self, mapping_id: str) -> None:
        if unsubscribe := self._unsub_timeouts.pop(mapping_id, None):
            unsubscribe()


def validate_standard_command(
    snapshot: NormalizedSnapshot, service: str, service_data: Mapping[str, Any]
) -> dict[str, Any]:
    """Check the current writer contract and return confirmation values."""

    feature = {
        "set_fan_mode": ClimateEntityFeature.FAN_MODE,
        "set_humidity": ClimateEntityFeature.TARGET_HUMIDITY,
        "turn_on": ClimateEntityFeature.TURN_ON,
        "turn_off": ClimateEntityFeature.TURN_OFF,
    }.get(service)
    if feature is not None and not snapshot.supported_features & feature:
        raise_validation("unsupported_command")
    expected: dict[str, Any] = (
        _validate_temperature_command(snapshot, service_data)
        if service == "set_temperature"
        else {}
    )
    if service in {"set_temperature", "set_hvac_mode"} and "hvac_mode" in service_data:
        hvac_mode = service_data["hvac_mode"]
        if hvac_mode not in snapshot.hvac_modes:
            raise_validation("unsupported_hvac_mode")
        expected["hvac_mode"] = str(hvac_mode)
    if service == "set_fan_mode":
        fan_mode = service_data.get("fan_mode")
        if fan_mode not in snapshot.fan_modes:
            raise_validation("unsupported_fan_mode")
        return {"fan_mode": fan_mode}
    if service == "set_humidity":
        return {
            "target_humidity": _validated_humidity(
                snapshot, service_data.get("humidity")
            )
        }
    if service == "turn_off":
        return {"hvac_mode": HVACMode.OFF.value}
    if service == "turn_on":
        return {"hvac_mode": NotEqual("off")}
    return expected


def _validate_temperature_command(
    snapshot: NormalizedSnapshot, service_data: Mapping[str, Any]
) -> dict[str, float]:
    """Validate every supplied target against the current HomeKit writer."""

    expected: dict[str, float] = {}
    for key, target, feature in (
        (
            "temperature",
            "target_temperature",
            ClimateEntityFeature.TARGET_TEMPERATURE,
        ),
        (
            "target_temp_low",
            "target_temperature_low",
            ClimateEntityFeature.TARGET_TEMPERATURE_RANGE,
        ),
        (
            "target_temp_high",
            "target_temperature_high",
            ClimateEntityFeature.TARGET_TEMPERATURE_RANGE,
        ),
    ):
        if key in service_data:
            if not snapshot.supported_features & feature:
                raise_validation("unsupported_command")
            expected[target] = _validated_temperature(snapshot, service_data[key])
    low = expected.get("target_temperature_low")
    high = expected.get("target_temperature_high")
    if low is not None and high is not None and low > high:
        raise_validation("invalid_temperature_range")
    return expected


def _validated_temperature(snapshot: NormalizedSnapshot, value: Any) -> float:
    """Validate a numeric target using current HomeKit bounds."""

    temperature = finite_number(value)
    if temperature is None:
        raise_validation("invalid_temperature")
    if (snapshot.min_temp is not None and temperature < snapshot.min_temp) or (
        snapshot.max_temp is not None and temperature > snapshot.max_temp
    ):
        raise_validation("invalid_temperature")
    return temperature


def _validated_humidity(snapshot: NormalizedSnapshot, value: Any) -> int:
    """Validate an integer target using current HomeKit humidity bounds."""

    humidity = finite_number(value)
    if humidity is None or not humidity.is_integer():
        raise_validation("invalid_humidity")
    if (
        snapshot.min_humidity is None
        or snapshot.max_humidity is None
        or humidity < snapshot.min_humidity
        or humidity > snapshot.max_humidity
    ):
        raise_validation("invalid_humidity")
    return int(humidity)


def validated_vacation_temperature(snapshot: NormalizedSnapshot, value: Any) -> float:
    """Validate a numeric vacation target using current Ecobee writer bounds."""

    temperature = finite_number(value)
    if temperature is None:
        raise_validation("invalid_vacation_temperature")
    minimum = snapshot.ecobee_min_temp
    maximum = snapshot.ecobee_max_temp
    unit = snapshot.ecobee_temperature_unit
    if minimum is None or maximum is None or unit is None:
        raise_validation("ecobee_writer_unavailable")
    if not minimum <= temperature <= maximum:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_vacation_temperature_bounds",
            translation_placeholders={
                "minimum": f"{minimum:g}",
                "maximum": f"{maximum:g}",
                "unit": unit,
            },
        )
    return temperature
