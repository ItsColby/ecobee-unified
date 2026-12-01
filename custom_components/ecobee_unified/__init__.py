"""Ecobee Unified integration lifecycle."""

from __future__ import annotations

import logging
from asyncio import CancelledError

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import __version__ as ha_version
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

_LOGGER = logging.getLogger(__name__)
_PENDING_REPAIR_DISMISSALS = "_pending_repair_dismissals"

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's actions."""

    _remove_legacy_issues(hass)
    async_setup_services(hass)
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: EcobeeUnifiedConfigEntry
) -> None:
    """Set up one typed runtime and its climate entities."""

    _remove_legacy_issues(hass)
    dismissed = _pending_dismissals(entry)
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
    entry.runtime_data = EcobeeUnifiedRuntime(manager, datapoints)
    _remove_orphaned_entities(hass, entry, mappings, datapoint_configs)
    platforms = _platforms_for_mappings(mappings)
    try:
        await manager.async_start()
        if datapoints is not None:
            await datapoints.async_start()
        await hass.config_entries.async_forward_entry_setups(entry, platforms)
        registry = ir.async_get(hass)
        for issue_id in dismissed:
            if registry.async_get_issue(DOMAIN, issue_id):
                registry.async_ignore(DOMAIN, issue_id, True)
        if _PENDING_REPAIR_DISMISSALS in entry.data:
            data = dict(entry.data)
            data.pop(_PENDING_REPAIR_DISMISSALS)
            hass.config_entries.async_update_entry(entry, data=data)
    except Exception, CancelledError:
        try:
            await hass.config_entries.async_unload_platforms(entry, platforms)
        except Exception, CancelledError:
            _LOGGER.exception("Error unloading platforms after setup failure")
        finally:
            try:
                if datapoints is not None:
                    await datapoints.async_stop()
            finally:
                await manager.async_stop()
        raise


def _remove_legacy_issues(hass: HomeAssistant) -> None:
    """Remove legacy identifiers before parsing can fail; retain current dismissals."""
    # Removal condition: every release through v2026.11.2 created raw mapping ids.
    # Delete this migration and the pending-dismissal carry-over in the first
    # release after the one that ships hashed ids, so upgrades run it once.
    registry = ir.async_get(hass)
    dismissed: set[str] = set()
    legacy_ids: list[str] = []
    for (domain, issue_id), issue in list(registry.issues.items()):
        if domain != DOMAIN:
            continue
        if issue_id.startswith("mapping_"):
            replacement = mapping_issue_id(issue_id.removeprefix("mapping_"))
        elif issue_id.startswith("homekit_temperature_silent_"):
            replacement = silent_temperature_issue_id(
                issue_id.removeprefix("homekit_temperature_silent_")
            )
        else:
            continue
        legacy_ids.append(issue_id)
        if issue.dismissed_version == ha_version:
            dismissed.add(replacement)
    if dismissed:
        for entry in hass.config_entries.async_entries(DOMAIN):
            _save_legacy_dismissals(hass, entry, dismissed)
    for issue_id in legacy_ids:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


def _save_legacy_dismissals(
    hass: HomeAssistant, entry: ConfigEntry, dismissed: set[str]
) -> None:
    mappings = entry.data.get(CONF_MAPPINGS, [])
    valid_ids: set[str] = set()
    if isinstance(mappings, list):
        for mapping in mappings:
            if isinstance(mapping, dict) and isinstance(mapping.get("mapping_id"), str):
                mapping_id = mapping["mapping_id"]
                valid_ids.update(
                    (
                        mapping_issue_id(mapping_id),
                        silent_temperature_issue_id(mapping_id),
                    )
                )
    matched = dismissed & valid_ids
    if not matched:
        return
    matched.update(_pending_dismissals(entry) & valid_ids)
    data = dict(entry.data)
    data[_PENDING_REPAIR_DISMISSALS] = {"version": ha_version, "ids": sorted(matched)}
    hass.config_entries.async_update_entry(entry, data=data)


def _pending_dismissals(entry: ConfigEntry) -> set[str]:
    pending = entry.data.get(_PENDING_REPAIR_DISMISSALS, {})
    if not isinstance(pending, dict) or pending.get("version") != ha_version:
        return set()
    ids = pending.get("ids")
    if not isinstance(ids, list):
        return set()
    return {value for value in ids if isinstance(value, str)}


async def async_unload_entry(
    hass: HomeAssistant, entry: EcobeeUnifiedConfigEntry
) -> None:
    """Unload entities before releasing manager subscriptions."""

    await hass.config_entries.async_unload_platforms_or_raise(
        entry,
        _platforms_for_mappings(entry.runtime_data.manager.mappings),
    )
    try:
        if entry.runtime_data.datapoints is not None:
            await entry.runtime_data.datapoints.async_stop()
    finally:
        await entry.runtime_data.manager.async_stop()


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
            ir.async_delete_issue(hass, DOMAIN, f"mapping_{mapping_id}")
            ir.async_delete_issue(
                hass, DOMAIN, f"homekit_temperature_silent_{mapping_id}"
            )
            ir.async_delete_issue(hass, DOMAIN, mapping_issue_id(mapping_id))
            ir.async_delete_issue(hass, DOMAIN, silent_temperature_issue_id(mapping_id))


def _platforms_for_mappings(mappings: tuple[MappingConfig, ...]) -> list[str]:
    """Load optional platforms only when a mapping exposes their capability."""

    enabled_optional_platforms = {
        "button": any(mapping.homekit_clear_hold_entity for mapping in mappings),
        "notify": any(mapping.ecobee_notify_entity for mapping in mappings),
    }
    return [
        platform
        for platform in PLATFORMS
        if enabled_optional_platforms.get(platform, True)
    ]


def _remove_orphaned_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    mappings: tuple[MappingConfig, ...],
    datapoints: tuple[DatapointConfig, ...] = (),
) -> None:
    """Remove only entities this entry no longer declares after reconfigure."""

    expected: set[tuple[str, str]] = set()
    expected.update(
        (
            "binary_sensor" if item.kind in BINARY_KINDS else "sensor",
            f"{entry.entry_id}_datapoint_{item.datapoint_id}",
        )
        for item in datapoints
    )
    for mapping in mappings:
        expected.update(mapping_unique_ids(mapping))

    registry = er.async_get(hass)
    for registry_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            registry_entry.platform == DOMAIN
            and (registry_entry.domain, registry_entry.unique_id) not in expected
        ):
            registry.async_remove(registry_entry.entity_id)
