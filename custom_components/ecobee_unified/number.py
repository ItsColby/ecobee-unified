"""Ecobee cloud-only writable projections."""

from __future__ import annotations

from typing import override

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberMode,
)
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    MAX_FAN_RUNTIME_MINUTES,
    MIN_FAN_RUNTIME_MINUTES,
    SUFFIX_MINIMUM_FAN_RUNTIME,
)
from .entity import EcobeeUnifiedEntity
from .runtime import EcobeeUnifiedConfigEntry

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EcobeeUnifiedConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one minimum-fan-runtime control per mapping."""

    manager = entry.runtime_data.manager
    async_add_entities(
        EcobeeMinimumFanRuntimeNumber(manager, mapping) for mapping in manager.mappings
    )


class EcobeeMinimumFanRuntimeNumber(EcobeeUnifiedEntity, NumberEntity):
    """Canonical Ecobee cloud writer for minimum fan runtime."""

    _unique_id_suffix = SUFFIX_MINIMUM_FAN_RUNTIME
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_min_value = MIN_FAN_RUNTIME_MINUTES
    _attr_native_max_value = MAX_FAN_RUNTIME_MINUTES
    _attr_native_step = 5
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_mode = NumberMode.BOX

    @property
    @override
    def available(self) -> bool:
        snapshot = self._snapshot
        return snapshot.ecobee_writable and snapshot.minimum_fan_runtime is not None

    @property
    @override
    def native_value(self) -> float | None:
        return self._snapshot.minimum_fan_runtime

    async def async_set_native_value(self, value: float) -> None:
        await self._manager.commands.async_set_minimum_fan_runtime(
            self._mapping.mapping_id, value, self._context
        )
