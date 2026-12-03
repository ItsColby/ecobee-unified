"""Canonical climate projection for Ecobee Unified."""

from __future__ import annotations

from typing import Any, override

import probatio
from homeassistant.components.climate import ClimateEntity
from homeassistant.components.climate.const import (
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, PRECISION_TENTHS
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    MAX_FAN_RUNTIME_MINUTES,
    MIN_FAN_RUNTIME_MINUTES,
    SERVICE_CREATE_VACATION,
    SERVICE_DELETE_VACATION,
    SERVICE_SET_OCCUPANCY_MODES,
    SERVICE_SET_SENSORS_USED_IN_CLIMATE,
)
from .entity import EcobeeUnifiedEntity
from .manager_commands import raise_validation
from .models import (
    degradation_advisories,
    degradation_problem_reasons,
)
from .runtime import EcobeeUnifiedConfigEntry
from .services import (
    ATTR_AUTO_AWAY,
    ATTR_COOL_TEMP,
    ATTR_DEVICE_IDS,
    ATTR_END_DATE,
    ATTR_END_TIME,
    ATTR_FAN_MIN_ON_TIME,
    ATTR_FAN_MODE,
    ATTR_FOLLOW_ME,
    ATTR_HEAT_TEMP,
    ATTR_PRESET_MODE,
    ATTR_START_DATE,
    ATTR_START_TIME,
    ATTR_VACATION_NAME,
    date_string,
    time_string,
)

SUPPORTED_CONTROL_FEATURES = (
    ClimateEntityFeature.TARGET_TEMPERATURE
    | ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
    | ClimateEntityFeature.TARGET_HUMIDITY
    | ClimateEntityFeature.FAN_MODE
    | ClimateEntityFeature.TURN_OFF
    | ClimateEntityFeature.TURN_ON
)

ECOBEE_BUILT_IN_PROFILE_NAMES = {
    "away": "Away",
    "home": "Home",
    "sleep": "Sleep",
}


PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EcobeeUnifiedConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one canonical climate entity per explicit mapping."""

    manager = entry.runtime_data.manager
    async_add_entities(
        EcobeeUnifiedClimate(manager, mapping) for mapping in manager.mappings
    )


class EcobeeUnifiedClimate(EcobeeUnifiedEntity, ClimateEntity):
    """One no-I/O projection of a normalized thermostat snapshot."""

    _attr_translation_key = "thermostat"
    _unrecorded_attributes = frozenset(
        {
            "active_comfort_sensors",
            "advisories",
            "command_confirmation",
            "problem_reasons",
            "action_reported_at",
            "equipment_reported_at",
        }
    )

    @property
    @override
    def available(self) -> bool:
        return self._snapshot.available

    @property
    @override
    def hvac_mode(self) -> HVACMode | None:
        value = self._snapshot.hvac_mode
        try:
            return HVACMode(value) if value else None
        except ValueError:
            return None

    @property
    @override
    def hvac_modes(self) -> list[HVACMode]:
        result: list[HVACMode] = []
        for item in self._snapshot.hvac_modes:
            try:
                result.append(HVACMode(item))
            except ValueError:
                continue
        return result

    @property
    @override
    def hvac_action(self) -> HVACAction | None:
        value = self._snapshot.hvac_action
        try:
            return HVACAction(value) if value else None
        except ValueError:
            return None

    @property
    @override
    def native_current_temperature(self) -> float | None:
        return self._snapshot.current_temperature

    @property
    @override
    def precision(self) -> float:
        """Preserve fractional precision from an explicitly selected source."""

        if self._snapshot.provenance.get("current_temperature") in {
            "homekit_temperature",
            "ecobee",
        }:
            return PRECISION_TENTHS
        return super().precision

    @property
    @override
    def current_humidity(self) -> float | None:
        return self._snapshot.current_humidity

    @property
    @override
    def target_humidity(self) -> float | None:
        return self._snapshot.target_humidity

    @property
    @override
    def min_humidity(self) -> float:
        minimum = self._snapshot.min_humidity
        return minimum if minimum is not None else super().min_humidity

    @property
    @override
    def max_humidity(self) -> float:
        maximum = self._snapshot.max_humidity
        return maximum if maximum is not None else super().max_humidity

    @property
    @override
    def native_target_temperature(self) -> float | None:
        return self._snapshot.target_temperature

    @property
    @override
    def native_target_temperature_low(self) -> float | None:
        return self._snapshot.target_temperature_low

    @property
    @override
    def native_target_temperature_high(self) -> float | None:
        return self._snapshot.target_temperature_high

    @property
    @override
    def fan_mode(self) -> str | None:
        return self._snapshot.fan_mode

    @property
    @override
    def fan_modes(self) -> list[str]:
        return list(self._snapshot.fan_modes)

    @property
    @override
    def supported_features(self) -> ClimateEntityFeature:
        snapshot = self._snapshot
        features = ClimateEntityFeature(0)
        if snapshot.homekit_writable:
            features = (
                ClimateEntityFeature(snapshot.supported_features)
                & SUPPORTED_CONTROL_FEATURES
            )
        if snapshot.homekit_preset_writable and snapshot.preset_modes:
            features |= ClimateEntityFeature.PRESET_MODE
        return features

    @property
    @override
    def preset_mode(self) -> str | None:
        return self._snapshot.preset_mode

    @property
    @override
    def preset_modes(self) -> list[str]:
        return list(self._snapshot.preset_modes)

    @property
    @override
    def min_temp(self) -> float:
        minimum = self._snapshot.min_temp
        return minimum if minimum is not None else super().min_temp

    @property
    @override
    def max_temp(self) -> float:
        maximum = self._snapshot.max_temp
        return maximum if maximum is not None else super().max_temp

    @property
    @override
    def target_temperature_step(self) -> float | None:
        return self._snapshot.target_temperature_step

    @property
    @override
    def native_temperature_unit(self) -> str:
        return (
            self._snapshot.temperature_unit or self.hass.config.units.temperature_unit
        )

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        snapshot = self._snapshot
        return {
            "source_health": {
                key: value.value for key, value in snapshot.source_health.items()
            },
            "selected_sources": dict(snapshot.provenance),
            "degradation": list(snapshot.degradation),
            "problem_reasons": list(degradation_problem_reasons(snapshot)),
            "advisories": list(degradation_advisories(snapshot)),
            "ecobee_preset_mode": snapshot.ecobee_preset_mode,
            "ecobee_climate_mode": snapshot.climate_mode,
            "equipment_stage": snapshot.equipment_stage,
            "equipment_detail_status": snapshot.equipment_detail_status,
            "reported_equipment_stage": snapshot.reported_equipment_stage,
            "action_reported_at": snapshot.action_reported_at,
            "equipment_reported_at": snapshot.equipment_reported_at,
            "active_comfort_sensors": list(snapshot.active_sensors),
            "command_confirmation": {
                "revision": snapshot.command.revision,
                "operation": snapshot.command.operation,
                "status": snapshot.command.status.value,
            },
        }

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode.value not in self._snapshot.hvac_modes:
            raise_validation("unsupported_hvac_mode")
        await self._manager.async_standard_command(
            self._mapping.mapping_id,
            "set_hvac_mode",
            {"hvac_mode": hvac_mode.value},
            {"hvac_mode": hvac_mode},
            self._context,
        )

    async def async_set_temperature(self, **kwargs: Any) -> None:
        mapping_id = self._mapping.mapping_id
        expected: dict[str, Any] = {}
        if ATTR_TEMPERATURE in kwargs:
            self._require_feature(ClimateEntityFeature.TARGET_TEMPERATURE)
            expected["target_temperature"] = self._manager.validated_temperature(
                mapping_id, kwargs[ATTR_TEMPERATURE]
            )
        for field, target in (
            ("target_temp_low", "target_temperature_low"),
            ("target_temp_high", "target_temperature_high"),
        ):
            if field in kwargs:
                self._require_feature(ClimateEntityFeature.TARGET_TEMPERATURE_RANGE)
                expected[target] = self._manager.validated_temperature(
                    mapping_id, kwargs[field]
                )
        low = expected.get("target_temperature_low")
        high = expected.get("target_temperature_high")
        if low is not None and high is not None and low > high:
            raise_validation("invalid_temperature_range")
        if "hvac_mode" in kwargs:
            mode = kwargs["hvac_mode"]
            mode_value = mode.value if isinstance(mode, HVACMode) else str(mode)
            if mode_value not in self._snapshot.hvac_modes:
                raise_validation("unsupported_hvac_mode")
            expected["hvac_mode"] = mode_value
        await self._manager.async_standard_command(
            mapping_id,
            "set_temperature",
            kwargs,
            expected,
            self._context,
        )

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        self._require_feature(ClimateEntityFeature.FAN_MODE)
        if fan_mode not in self._snapshot.fan_modes:
            raise_validation("unsupported_fan_mode")
        await self._manager.async_standard_command(
            self._mapping.mapping_id,
            "set_fan_mode",
            {"fan_mode": fan_mode},
            {"fan_mode": fan_mode},
            self._context,
        )

    async def async_set_humidity(self, humidity: int) -> None:
        self._require_feature(ClimateEntityFeature.TARGET_HUMIDITY)
        mapping_id = self._mapping.mapping_id
        target_humidity = self._manager.validated_humidity(mapping_id, humidity)
        await self._manager.async_standard_command(
            mapping_id,
            "set_humidity",
            {"humidity": target_humidity},
            {"target_humidity": target_humidity},
            self._context,
        )

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        self._require_feature(ClimateEntityFeature.PRESET_MODE)
        if preset_mode not in self._snapshot.preset_modes:
            raise_validation("unsupported_preset_mode")
        await self._manager.async_set_preset_mode(
            self._mapping.mapping_id, preset_mode, self._context
        )

    async def async_turn_off(self) -> None:
        self._require_feature(ClimateEntityFeature.TURN_OFF)
        await self._manager.async_standard_command(
            self._mapping.mapping_id,
            "turn_off",
            {},
            {"hvac_mode": HVACMode.OFF.value},
            self._context,
        )

    async def async_turn_on(self) -> None:
        self._require_feature(ClimateEntityFeature.TURN_ON)
        await self._manager.async_standard_command(
            self._mapping.mapping_id,
            "turn_on",
            {},
            {"hvac_mode": "__not_off__"},
            self._context,
        )

    async def async_resume_program(self) -> None:
        await self._manager.async_resume_program(
            self._mapping.mapping_id, self._context
        )

    async def async_create_vacation(
        self,
        vacation_name: str,
        cool_temp: float,
        heat_temp: float,
        start_date: str | None = None,
        start_time: str | None = None,
        end_date: str | None = None,
        end_time: str | None = None,
        fan_mode: str = "auto",
        fan_min_on_time: int = 0,
    ) -> None:
        """Create one mapped Ecobee vacation without claiming confirmation."""

        name = vacation_name.strip()
        if not name or len(name) > 12:
            raise_validation("invalid_vacation_name")
        mapping_id = self._mapping.mapping_id
        cool = self._manager.validated_vacation_temperature(mapping_id, cool_temp)
        heat = self._manager.validated_vacation_temperature(mapping_id, heat_temp)
        if heat > cool:
            raise_validation("invalid_vacation_temperature_range")
        if fan_mode not in {"auto", "on"} or isinstance(fan_min_on_time, bool):
            raise_validation("invalid_vacation_options")
        if not isinstance(fan_min_on_time, int) or not (
            MIN_FAN_RUNTIME_MINUTES <= fan_min_on_time <= MAX_FAN_RUNTIME_MINUTES
        ):
            raise_validation("invalid_vacation_options")
        if (start_date is None) != (start_time is None) or (end_date is None) != (
            end_time is None
        ):
            raise_validation("invalid_vacation_period")
        try:
            if start_date is not None and start_time is not None:
                date_string(start_date)
                time_string(start_time)
            if end_date is not None and end_time is not None:
                date_string(end_date)
                time_string(end_time)
        except probatio.Invalid:
            raise_validation("invalid_vacation_period")
        # The validated fixed-width ISO strings sort in chronological order.
        if (
            start_date is not None
            and start_time is not None
            and end_date is not None
            and end_time is not None
            and (end_date, end_time) <= (start_date, start_time)
        ):
            raise_validation("invalid_vacation_period")
        service_data: dict[str, Any] = {
            ATTR_VACATION_NAME: name,
            ATTR_COOL_TEMP: cool,
            ATTR_HEAT_TEMP: heat,
            ATTR_FAN_MODE: fan_mode,
            ATTR_FAN_MIN_ON_TIME: fan_min_on_time,
        }
        service_data.update(
            {
                key: value
                for key, value in (
                    (ATTR_START_DATE, start_date),
                    (ATTR_START_TIME, start_time),
                    (ATTR_END_DATE, end_date),
                    (ATTR_END_TIME, end_time),
                )
                if value is not None
            }
        )
        await self._manager.async_vendor_action(
            mapping_id,
            SERVICE_CREATE_VACATION,
            service_data,
            self._context,
        )

    async def async_delete_vacation(self, vacation_name: str) -> None:
        """Delete one named mapped Ecobee vacation exactly once."""

        name = vacation_name.strip()
        if not name or len(name) > 12:
            raise_validation("invalid_vacation_name")
        await self._manager.async_vendor_action(
            self._mapping.mapping_id,
            SERVICE_DELETE_VACATION,
            {ATTR_VACATION_NAME: name},
            self._context,
        )

    async def async_set_occupancy_modes(
        self,
        auto_away: bool | None = None,
        follow_me: bool | None = None,
    ) -> None:
        """Set at least one mapped Ecobee occupancy policy exactly once."""

        if auto_away is None and follow_me is None:
            raise_validation("invalid_occupancy_modes")
        if any(
            value is not None and not isinstance(value, bool)
            for value in (auto_away, follow_me)
        ):
            raise_validation("invalid_occupancy_modes")
        service_data = {
            key: value
            for key, value in (
                (ATTR_AUTO_AWAY, auto_away),
                (ATTR_FOLLOW_ME, follow_me),
            )
            if value is not None
        }
        await self._manager.async_vendor_action(
            self._mapping.mapping_id,
            SERVICE_SET_OCCUPANCY_MODES,
            service_data,
            self._context,
        )

    async def async_set_sensors_used_in_climate(
        self,
        device_ids: list[str],
        preset_mode: str | None = None,
    ) -> None:
        """Set explicit Ecobee sensor participation exactly once."""

        if (
            not 1 <= len(device_ids) <= 32
            or len(device_ids) != len(set(device_ids))
            or any(not item for item in device_ids)
        ):
            raise_validation("invalid_sensor_selection")
        if not self._manager.ecobee_sensor_devices_valid(
            self._mapping.mapping_id, device_ids
        ):
            raise_validation("invalid_sensor_selection")
        service_data: dict[str, Any] = {ATTR_DEVICE_IDS: list(device_ids)}
        requested_preset = (
            preset_mode.strip()
            if preset_mode is not None
            else self._snapshot.climate_mode
        )
        if not requested_preset or len(requested_preset) > 64:
            raise_validation("invalid_sensor_selection")
        service_data[ATTR_PRESET_MODE] = ECOBEE_BUILT_IN_PROFILE_NAMES.get(
            requested_preset.casefold(), requested_preset
        )
        await self._manager.async_vendor_action(
            self._mapping.mapping_id,
            SERVICE_SET_SENSORS_USED_IN_CLIMATE,
            service_data,
            self._context,
        )

    def _require_feature(self, feature: ClimateEntityFeature) -> None:
        if not self.supported_features & feature:
            raise_validation("unsupported_command")
