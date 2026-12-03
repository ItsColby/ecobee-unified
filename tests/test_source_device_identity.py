"""Physical source identity comes from the HomeKit parent device's serial."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ecobee_unified.source_contracts import _device_for_reference


async def test_only_physical_source_device_supplies_identity(
    hass: HomeAssistant,
) -> None:
    config = MockConfigEntry(domain="homekit_controller")
    config.add_to_hass(hass)
    registry = dr.async_get(hass)
    parent = registry.async_get_or_create(
        config_entry_id=config.entry_id,
        identifiers={("homekit_controller", "physical_thermostat_a")},
        serial_number="THERMOSTAT-A",
    )
    child = registry.async_get_or_create_child(
        config_entry_id=config.entry_id,
        parent_device_id=parent.id,
        identifiers={("homekit_controller", "child_source_a")},
    )
    for unique_id, device, expected in (
        ("physical_source_a", parent, parent),
        ("child_climate_a", child, None),
    ):
        entity = er.async_get(hass).async_get_or_create(
            "climate",
            "homekit_controller",
            unique_id,
            config_entry=config,
            device_id=device.id,
        )
        assert _device_for_reference(hass, entity.id) is expected, unique_id
