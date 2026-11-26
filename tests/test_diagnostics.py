"""Config-entry diagnostics when setup has not produced a runtime."""

from homeassistant.core import HomeAssistant

from custom_components.ecobee_unified.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .runtime_fixture import unified_entry


async def test_diagnostics_without_runtime(hass: HomeAssistant) -> None:
    entry = unified_entry()
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result == {
        "entry": {"version": entry.version, "minor_version": entry.minor_version},
        "runtime": "unavailable",
    }
