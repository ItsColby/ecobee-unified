"""Allow-listed diagnostics for Ecobee Unified."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .models import degradation_advisories, degradation_problem_reasons
from .runtime import EcobeeUnifiedConfigEntry
from .source_contracts import SOURCE_ROLES, SensorContract


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: EcobeeUnifiedConfigEntry
) -> dict[str, Any]:
    """Return useful diagnostics without source or household identifiers."""

    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        return {
            "entry": {"version": entry.version, "minor_version": entry.minor_version},
            "runtime": "unavailable",
        }
    manager = runtime.manager
    mappings: list[dict[str, Any]] = []
    for index, mapping in enumerate(manager.mappings, start=1):
        snapshot = manager.snapshot(mapping.mapping_id)
        command = manager.diagnostic_command_summary(mapping.mapping_id)
        mappings.append(
            {
                "mapping": f"mapping_{index}",
                "available": snapshot.available,
                "homekit_writable": snapshot.homekit_writable,
                "source_health": {
                    key: value.value for key, value in snapshot.source_health.items()
                },
                "source_age_seconds": manager.diagnostic_source_ages(
                    mapping.mapping_id
                ),
                "field_sources": dict(snapshot.provenance),
                "problem_reasons": list(degradation_problem_reasons(snapshot)),
                "advisories": list(degradation_advisories(snapshot)),
                "capabilities": {
                    "hvac_mode": snapshot.hvac_mode is not None,
                    "target_temperature": snapshot.target_temperature is not None,
                    "target_range": snapshot.target_temperature_low is not None
                    and snapshot.target_temperature_high is not None,
                    "target_humidity": snapshot.min_humidity is not None
                    and snapshot.max_humidity is not None,
                    "temperature_step": snapshot.target_temperature_step is not None,
                    "fan_mode": snapshot.fan_mode is not None,
                    **{
                        role.writer_capability: getattr(snapshot, role.writer_flag)
                        for role in SOURCE_ROLES.values()
                        if role.writer_capability is not None
                        and role.writer_flag is not None
                    },
                    "precise_current_temperature": snapshot.provenance.get(
                        "current_temperature"
                    )
                    == "homekit_temperature",
                    "vendor_context": snapshot.ecobee_preset_mode is not None
                    or snapshot.climate_mode is not None,
                    "equipment_stage": snapshot.equipment_stage is not None,
                    **{
                        role.health_key: getattr(snapshot, role.health_key) is not None
                        for role in SOURCE_ROLES.values()
                        if role.health_key is not None
                        and isinstance(role.validator, SensorContract)
                    },
                },
                "command": {
                    "revision": command.revision,
                    "operation": command.operation,
                    "status": command.status.value,
                    "age_seconds": command.age_seconds,
                },
            }
        )
    datapoints: list[dict[str, Any]] = []
    if runtime.datapoints is not None:
        for index, config in enumerate(runtime.datapoints.configs, start=1):
            point = runtime.datapoints.snapshot(config.datapoint_id)
            datapoints.append(
                {
                    "datapoint": f"datapoint_{index}",
                    "kind": config.kind,
                    "time_basis": config.time_basis,
                    "source_count": len(config.sources),
                    "available": point.available,
                    "quality": point.status,
                    "fallback_used": point.fallback_used,
                    "source_statuses": [item.status for item in point.source_statuses],
                }
            )
    return {
        "entry": {
            "version": entry.version,
            "minor_version": entry.minor_version,
            "mapping_count": len(mappings),
            "datapoint_count": len(datapoints),
        },
        "mappings": mappings,
        "datapoints": datapoints,
    }
