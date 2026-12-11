"""Source-entity watching shared by the mapping and datapoint managers."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from enum import Enum
from typing import Literal

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    EventStateChangedData,
    async_track_state_change_event,
)

from .const import DOMAIN


class _NotMine(Enum):
    NOT_MINE = "not_mine"


NOT_MINE: Literal[_NotMine.NOT_MINE] = _NotMine.NOT_MINE
"""Relink answer for a helper entity the owner does not manage."""

type RelinkTarget = str | Literal[_NotMine.NOT_MINE] | None


class SourceWatch:
    """Track resolved source entities and keep helper entities on their device.

    A source rename, enablement or device change resubscribes, asks the owner to
    refresh and relinks helpers. Registry events for the integration's own
    entities only relink: a refresh there would publish an unsettled pair.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        *,
        references: Iterable[str],
        resolve: Callable[[str], str | None],
        active: Callable[[], bool],
        on_state: Callable[[Event[EventStateChangedData]], None],
        refresh: Callable[[], None],
        relink: Callable[[str], RelinkTarget],
        resubscribed: Callable[[], None] = lambda: None,
    ) -> None:
        """Bind the owner's reference resolution, stop fence and callbacks."""
        self._hass = hass
        self._entry_id = entry_id
        self._references = frozenset(references)
        self._resolve = resolve
        self._active = active
        self._on_state = on_state
        self._refresh = refresh
        self._relink = relink
        self._resubscribed = resubscribed
        self._state_unsub: Callable[[], None] | None = None
        self._listeners: list[Callable[[], None]] = []
        self.entity_ids: frozenset[str] = frozenset()
        self._device_ids: frozenset[str] = frozenset()

    def start(self) -> None:
        """Listen to registry changes and subscribe to the resolved sources."""
        self._listeners = [
            self._hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._entity_registry_event
            ),
            self._hass.bus.async_listen(
                dr.EVENT_DEVICE_REGISTRY_UPDATED, self._device_registry_event
            ),
        ]
        self.subscribe()

    def stop(self) -> None:
        """Release every listener and forget the watched sources."""
        for unsubscribe in (*self._listeners, self._state_unsub):
            if unsubscribe:
                unsubscribe()
        self._listeners = []
        self._state_unsub = None
        self.entity_ids = self._device_ids = frozenset()

    def subscribe(self) -> None:
        """Resolve the references again and replace the state subscription."""
        if self._state_unsub:
            self._state_unsub()
        self.entity_ids = frozenset(
            entity_id
            for reference in self._references
            if (entity_id := self._resolve(reference))
        )
        registry = er.async_get(self._hass)
        self._device_ids = frozenset(
            entry.device_id
            for entity_id in self.entity_ids
            if (entry := registry.async_get(entity_id)) is not None
            and entry.device_id is not None
        )
        self._state_unsub = async_track_state_change_event(
            self._hass, self.entity_ids, self._on_state
        )
        self._resubscribed()

    def relink(self) -> None:
        """Move each helper entity to the device its owner assigns."""
        registry = er.async_get(self._hass)
        for entity in er.async_entries_for_config_entry(registry, self._entry_id):
            device_id = self._relink(entity.unique_id)
            if device_id is not NOT_MINE and entity.device_id != device_id:
                registry.async_update_entity(entity.entity_id, device_id=device_id)

    @callback
    def _entity_registry_event(
        self, event: Event[er.EventEntityRegistryUpdatedData]
    ) -> None:
        if not self._active():
            return
        affected = {event.data["entity_id"]}
        old_entity_id = event.data.get("old_entity_id")
        if isinstance(old_entity_id, str):
            affected.add(old_entity_id)
        registry = er.async_get(self._hass)
        entries = [
            entry
            for entity_id in affected
            if (entry := registry.async_get(entity_id)) is not None
        ]
        if affected & self.entity_ids or any(
            entry.id in self._references for entry in entries
        ):
            self._source_changed()
        elif any(
            entry.platform == DOMAIN and entry.config_entry_id == self._entry_id
            for entry in entries
        ):
            self.relink()

    @callback
    def _device_registry_event(
        self, event: Event[dr.EventDeviceRegistryUpdatedData]
    ) -> None:
        if self._active() and event.data["device_id"] in self._device_ids:
            self._source_changed()

    def _source_changed(self) -> None:
        self.subscribe()
        self._refresh()
        self.relink()
