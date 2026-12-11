"""Ecobee Unified integration lifecycle."""

from __future__ import annotations

import logging
from asyncio import CancelledError

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_DATAPOINTS,
    CONF_MAPPINGS,
    DOMAIN,
    PLATFORMS,
)
from .datapoints import BINARY_KINDS, DatapointConfig, DatapointManager
from .issue_ids import mapping_issue_id, silent_temperature_issue_id
from .manager import MappingManager
from .models import MappingConfig, mapping_unique_ids
from .runtime import EcobeeUnifiedConfigEntry, EcobeeUnifiedRuntime
from .services import async_setup_services
from .source_contracts import SOURCE_ROLES

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's actions."""

    async_setup_services(hass)
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: EcobeeUnifiedConfigEntry
) -> None:
    """Set up one entry's runtime and mapped entities."""

    mappings = tuple(
        MappingConfig.from_dict(item) for item in entry.data[CONF_MAPPINGS]
    )
    if len({mapping.mapping_id for mapping in mappings}) != len(mappings):
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="duplicate_mapping_identity",
        )
    manager = MappingManager(hass, entry.entry_id, mappings, entry.options)
    datapoint_configs = tuple(
        DatapointConfig.from_dict(item) for item in entry.data.get(CONF_DATAPOINTS, [])
    )
    datapoints = (
        DatapointManager(hass, entry.entry_id, datapoint_configs)
        if datapoint_configs
        else None
    )
    runtime = EcobeeUnifiedRuntime(manager, datapoints)
    entry.runtime_data = runtime
    _remove_orphaned_entities(hass, entry)
    platforms = _platforms_for_mappings(mappings)
    try:
        await manager.async_start()
        if datapoints is not None:
            await datapoints.async_start()
        await hass.config_entries.async_forward_entry_setups(entry, platforms)
    except Exception, CancelledError:
        try:
            await hass.config_entries.async_unload_platforms(entry, platforms)
        except Exception, CancelledError:
            _LOGGER.exception("Error unloading platforms after setup failure")
        finally:
            await runtime.async_stop()
        raise


async def async_unload_entry(
    hass: HomeAssistant, entry: EcobeeUnifiedConfigEntry
) -> None:
    """Unload entities before releasing manager subscriptions."""

    await hass.config_entries.async_unload_platforms_or_raise(
        entry,
        _platforms_for_mappings(entry.runtime_data.manager.mappings),
    )
    await entry.runtime_data.async_stop()


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reject entries outside the supported schema; Core skips this at the current one."""

    raise ConfigEntryError(
        translation_domain=DOMAIN,
        translation_key="unsupported_entry_version",
        translation_placeholders={
            "version": f"{entry.version}.{entry.minor_version}",
        },
    )


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove any Repair still owned by a deleted config entry."""

    for item in entry.data.get(CONF_MAPPINGS, []):
        mapping_id = item.get("mapping_id")
        if mapping_id:
            ir.async_delete_issue(hass, DOMAIN, mapping_issue_id(mapping_id))
            ir.async_delete_issue(hass, DOMAIN, silent_temperature_issue_id(mapping_id))


def _platforms_for_mappings(mappings: tuple[MappingConfig, ...]) -> list[str]:
    """Load optional platforms only when a mapping exposes their capability."""

    enabled_optional_platforms = {
        role.domain: any(getattr(mapping, key) for mapping in mappings)
        for key, role in SOURCE_ROLES.items()
        if role.platform_gate
    }
    return [
        platform
        for platform in PLATFORMS
        if enabled_optional_platforms.get(platform, True)
    ]


def _remove_orphaned_entities(
    hass: HomeAssistant,
    entry: EcobeeUnifiedConfigEntry,
) -> None:
    """Remove only entities this entry no longer declares."""

    runtime = entry.runtime_data
    expected = {
        entity
        for mapping in runtime.manager.mappings
        for entity in mapping_unique_ids(mapping)
    }
    if datapoints := runtime.datapoints:
        expected.update(
            (
                "binary_sensor" if item.kind in BINARY_KINDS else "sensor",
                datapoints.unique_id(item.datapoint_id),
            )
            for item in datapoints.configs
        )

    registry = er.async_get(hass)
    for registry_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            registry_entry.platform == DOMAIN
            and (registry_entry.domain, registry_entry.unique_id) not in expected
        ):
            registry.async_remove(registry_entry.entity_id)
