"""Arbitrate silent temperature source reloads and their Repair."""

from __future__ import annotations

from asyncio import Task, gather, shield
from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import (
    CONF_RELOAD_SILENT_TEMPERATURE_SOURCE,
    DEFAULT_RELOAD_SILENT_TEMPERATURE_SOURCE,
    DOMAIN,
    HOMEKIT_SOURCE_DOMAIN,
    SILENT_TEMPERATURE_RELOAD_COOLDOWN_SECONDS,
)
from .issue_ids import silent_temperature_issue_id
from .models import MappingConfig

if TYPE_CHECKING:
    from .manager import MappingManager


class SilentSourceReload:
    """Share reload admission and task ownership between automation and Repairs."""

    def __init__(self, manager: MappingManager, options: Mapping[str, Any]) -> None:
        self._manager = manager
        self.hass = manager.hass
        self._options = options
        self._last_reload: dict[str, datetime] = {}
        self._tasks: dict[str, Task[str]] = {}
        self._reloading: set[str] = set()

    def has_undispatched_tasks(self) -> bool:
        return any(entry_id not in self._reloading for entry_id in self._tasks)

    def is_reloading(self, source_entry_id: str | None) -> bool:
        return source_entry_id in self._reloading

    def _temperature_source_entry_id(self, mapping: MappingConfig) -> str | None:
        """Return the HomeKit entry that owns both paired temperature entities."""

        if mapping.homekit_temperature_entity is None:
            return None
        registry = er.async_get(self.hass)
        climate = registry.async_get(mapping.homekit_entity)
        precise = registry.async_get(mapping.homekit_temperature_entity)
        if (
            climate is None
            or precise is None
            or climate.platform != HOMEKIT_SOURCE_DOMAIN
            or precise.platform != HOMEKIT_SOURCE_DOMAIN
            or climate.config_entry_id is None
            or climate.config_entry_id != precise.config_entry_id
        ):
            return None
        source_entry = self.hass.config_entries.async_get_entry(climate.config_entry_id)
        if source_entry is None or source_entry.domain != HOMEKIT_SOURCE_DOMAIN:
            return None
        return source_entry.entry_id

    def update_issue(self, mapping: MappingConfig, silent: bool) -> None:
        """Raise a silence Repair even when automatic recovery is queued."""

        issue_id = silent_temperature_issue_id(mapping.mapping_id)
        if not silent:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        source_entry_id = self._temperature_source_entry_id(mapping)
        if (
            source_entry_id is not None
            and self._options.get(
                CONF_RELOAD_SILENT_TEMPERATURE_SOURCE,
                DEFAULT_RELOAD_SILENT_TEMPERATURE_SOURCE,
            )
            is True
            and not self._manager.commands.has_commands(source_entry_id)
            and source_entry_id not in self._tasks
        ):
            now = dt_util.utcnow()
            last_reload = self._last_reload.get(source_entry_id)
            if (
                last_reload is None
                or (now - last_reload).total_seconds()
                >= SILENT_TEMPERATURE_RELOAD_COOLDOWN_SECONDS
            ):
                self._start_temperature_reload(mapping, source_entry_id)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=source_entry_id is not None,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=(
                "homekit_temperature_silent"
                if source_entry_id is not None
                else "homekit_temperature_silent_manual"
            ),
            translation_placeholders={"mapping": mapping.name},
            data=(
                {
                    "source_entry_id": source_entry_id,
                    "entry_id": self._manager.entry_id,
                    "mapping_id": mapping.mapping_id,
                }
                if source_entry_id is not None
                else None
            ),
        )

    def retry(self) -> None:
        """Reconsider blocked recovery after any mapping's command changes."""

        if self._manager.commands.stopped:
            return
        for mapping in self._manager.mappings:
            if self._manager.temperature_source_is_silent(mapping.mapping_id):
                self.update_issue(mapping, True)

    def _is_silent_temperature_source(
        self, mapping: MappingConfig, source_entry_id: str
    ) -> bool:
        owns_pair = self._temperature_source_entry_id(mapping) == source_entry_id
        return owns_pair and self._manager.temperature_source_is_silent(
            mapping.mapping_id
        )

    async def async_repair(self, mapping_id: str, source_entry_id: str) -> str:
        """Reload the still-current silent source through the recovery owner."""

        mapping = next(
            (
                mapping
                for mapping in self._manager.mappings
                if mapping.mapping_id == mapping_id
            ),
            None,
        )
        if self._manager.commands.stopped or mapping is None:
            return "source_entry_missing"
        if not self._is_silent_temperature_source(mapping, source_entry_id):
            return "source_entry_missing"
        task = self._tasks.get(source_entry_id)
        if task is None:
            if self._manager.commands.has_commands(source_entry_id):
                return "source_busy"
            task = self._start_temperature_reload(mapping, source_entry_id)
        return await shield(task)

    def _start_temperature_reload(
        self, mapping: MappingConfig, source_entry_id: str
    ) -> Task[str]:
        task = self.hass.async_create_task(
            self._async_reload_temperature_source(mapping, source_entry_id),
            eager_start=False,
        )
        self._tasks[source_entry_id] = task
        return task

    async def _async_reload_temperature_source(
        self, mapping: MappingConfig, source_entry_id: str
    ) -> str:
        """Arbitrate at dispatch and retain ownership until Core finishes reload."""

        try:
            if self._manager.commands.stopped:
                return "source_entry_missing"
            self._manager.refresh_mapping(mapping.mapping_id)
            if not self._is_silent_temperature_source(mapping, source_entry_id):
                return "source_entry_missing"
            if self._manager.commands.has_commands(source_entry_id):
                return "source_busy"
            self._reloading.add(source_entry_id)
            self._last_reload[source_entry_id] = dt_util.utcnow()
            reloaded = await self.hass.config_entries.async_reload(source_entry_id)
            if reloaded and not self._manager.commands.stopped:
                recovered = tuple(
                    other
                    for other in self._manager.mappings
                    if self._temperature_source_entry_id(other) == source_entry_id
                )
                for other in recovered:
                    self._manager.reset_temperature_silence(other.mapping_id)
                for other in recovered:
                    self._manager.refresh_mapping(other.mapping_id)
            return "success" if reloaded else "source_reload_failed"
        finally:
            self._reloading.discard(source_entry_id)
            self._tasks.pop(source_entry_id, None)

    async def async_stop(self) -> None:
        for mapping in self._manager.mappings:
            ir.async_delete_issue(
                self.hass, DOMAIN, silent_temperature_issue_id(mapping.mapping_id)
            )
        tasks = tuple(self._tasks.items())
        for source_entry_id, task in tasks:
            if source_entry_id not in self._reloading:
                task.cancel()
                # A deferred task cancelled before its first step has no finally.
                self._tasks.pop(source_entry_id, None)
        # Cancellation during Core unload/setup can strand the source entry in
        # a nonrecoverable transition. Let dispatched reloads reach a terminal
        # state, even if this drain's caller is cancelled.
        await gather(*(shield(task) for _, task in tasks), return_exceptions=True)
