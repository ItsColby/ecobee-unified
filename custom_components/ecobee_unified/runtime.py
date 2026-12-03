"""Typed runtime for Ecobee Unified."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry

from .datapoints import DatapointManager
from .manager import MappingManager


@dataclass(slots=True)
class EcobeeUnifiedRuntime:
    """Runtime objects owned by one config entry."""

    manager: MappingManager
    datapoints: DatapointManager | None = None

    async def async_stop(self) -> None:
        """Fence datapoints before the mapping manager drains any source reload."""
        try:
            if self.datapoints is not None:
                await self.datapoints.async_stop()
        finally:
            await self.manager.async_stop()


type EcobeeUnifiedConfigEntry = ConfigEntry[EcobeeUnifiedRuntime]
