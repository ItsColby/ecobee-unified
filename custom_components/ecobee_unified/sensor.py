"""Ecobee cloud-only read projections."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from operator import attrgetter
from typing import override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SUFFIX_EQUIPMENT_STAGE
from .datapoint_entity import UnifiedDatapointSensor
from .datapoints import BINARY_KINDS
from .entity import EcobeeUnifiedEntity
from .manager import MappingManager
from .models import (
    EQUIPMENT_STAGES,
    HVAC_ACTIONS,
    MappingConfig,
    NormalizedSnapshot,
    mapping_sensor_suffixes,
)
from .runtime import EcobeeUnifiedConfigEntry
from .source_contracts import SOURCE_ROLES, SensorContract


@dataclass(frozen=True, slots=True)
class Projection:
    """One bounded cloud-only sensor projection."""

    suffix: str
    value: Callable[[NormalizedSnapshot], str | float | None]
    device_class: SensorDeviceClass | None = None
    unit: str | None = None
    state_class: SensorStateClass | None = None
    options: tuple[str, ...] | None = None
    enabled_default: bool = True


EQUIPMENT_STAGE_OPTIONS = tuple(
    dict.fromkeys(
        (
            "idle",
            *EQUIPMENT_STAGES.values(),
            "multiple",
            "unknown",
            *sorted(HVAC_ACTIONS - {"off"}),
        )
    )
)


PROJECTIONS = {
    SUFFIX_EQUIPMENT_STAGE: Projection(
        suffix=SUFFIX_EQUIPMENT_STAGE,
        value=lambda snapshot: snapshot.equipment_stage,
        device_class=SensorDeviceClass.ENUM,
        options=EQUIPMENT_STAGE_OPTIONS,
    ),
    **{
        role.owned_suffix: Projection(
            role.owned_suffix,
            attrgetter(role.health_key),
            role.validator.device_class,
            role.validator.unit,
            SensorStateClass.MEASUREMENT,
            enabled_default=False,
        )
        for role in SOURCE_ROLES.values()
        if role.domain == "sensor"
        and role.owned_suffix is not None
        and role.health_key is not None
        and isinstance(role.validator, SensorContract)
    },
}


PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EcobeeUnifiedConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up only justified, non-duplicate cloud projections."""

    manager = entry.runtime_data.manager
    entities: list[SensorEntity] = [
        EcobeeCloudSensor(manager, mapping, PROJECTIONS[suffix])
        for mapping in manager.mappings
        for suffix in mapping_sensor_suffixes(mapping)
    ]
    datapoints = entry.runtime_data.datapoints
    if datapoints is not None:
        entities.extend(
            UnifiedDatapointSensor(datapoints, config)
            for config in datapoints.configs
            if config.kind not in BINARY_KINDS
        )
    async_add_entities(entities)


class EcobeeCloudSensor(EcobeeUnifiedEntity, SensorEntity):
    """One no-I/O projection from the mapping snapshot."""

    _unrecorded_attributes = frozenset({"action_reported_at", "equipment_reported_at"})

    def __init__(
        self, manager: MappingManager, mapping: MappingConfig, projection: Projection
    ) -> None:
        super().__init__(manager, mapping, projection.suffix)
        self._projection = projection
        self._attr_device_class = projection.device_class
        self._attr_native_unit_of_measurement = projection.unit
        self._attr_state_class = projection.state_class
        self._attr_options = list(projection.options) if projection.options else None
        self._attr_entity_registry_enabled_default = projection.enabled_default

    @property
    @override
    def available(self) -> bool:
        return self.native_value is not None

    @property
    @override
    def native_value(self) -> str | float | None:
        return self._projection.value(self._snapshot)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        if self._projection.suffix != SUFFIX_EQUIPMENT_STAGE:
            return None
        snapshot = self._snapshot
        return {
            "selected_source": snapshot.provenance.get("equipment_stage"),
            "action_source": snapshot.provenance.get("hvac_action"),
            "detail_status": snapshot.equipment_detail_status,
            "reported_equipment_stage": snapshot.reported_equipment_stage,
            "action_reported_at": snapshot.action_reported_at,
            "equipment_reported_at": snapshot.equipment_reported_at,
            "time_basis": "current_action_with_qualified_reported_detail",
        }
