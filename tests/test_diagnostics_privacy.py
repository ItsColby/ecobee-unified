"""Config-entry diagnostics and privacy of the full Home Assistant download."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.components import diagnostics, http
from homeassistant.core import HomeAssistant

from custom_components.ecobee_unified.const import DOMAIN
from custom_components.ecobee_unified.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.ecobee_unified.manager import MappingManager
from custom_components.ecobee_unified.runtime import EcobeeUnifiedRuntime

from .runtime_fixture import CoreRuntimeTestCase, unified_entry


async def test_diagnostics_without_runtime(hass: HomeAssistant) -> None:
    entry = unified_entry()
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result == {
        "entry": {"version": entry.version, "minor_version": entry.minor_version},
        "runtime": "unavailable",
    }


class DiagnosticsPrivacyTests(CoreRuntimeTestCase):
    async def test_populated_mapping_exports_only_allow_listed_diagnostics(
        self,
    ) -> None:
        await self.manager.async_stop()
        mapping = replace(self.mapping, name="Private mapping marker")
        entry = unified_entry(unique_id=DOMAIN)
        entry.add_to_hass(self.hass)
        self.hass.states.async_set(
            self.ecobee.entity_id,
            "heat",
            self._attributes(23.4567)
            | {
                "preset_mode": "Private preset marker",
                "active_sensors": ["Private comfort sensor marker"],
                "message": "Private notification marker",
            },
        )
        self.manager = MappingManager(self.hass, entry.entry_id, (mapping,), {})
        await self.manager.async_start()
        entry.runtime_data = EcobeeUnifiedRuntime(self.manager)

        bundle = await async_get_config_entry_diagnostics(self.hass, entry)

        self.assertEqual({"entry", "mappings", "datapoints"}, bundle.keys())
        (exported,) = bundle["mappings"]
        self.assertEqual(
            {
                "mapping",
                "available",
                "homekit_writable",
                "source_health",
                "source_age_seconds",
                "field_sources",
                "problem_reasons",
                "advisories",
                "capabilities",
                "command",
            },
            exported.keys(),
        )
        self.assertEqual(
            {"revision", "operation", "status", "age_seconds"},
            exported["command"].keys(),
        )
        self.assertEqual("mapping_1", exported["mapping"])
        self.assertTrue(exported["available"])
        rendered = json.dumps(bundle)
        for private in (
            mapping.name,
            mapping.mapping_id,
            self.homekit.entity_id,
            self.ecobee.entity_id,
            self.homekit.id,
            self.ecobee.id,
            "23.4567",
            "Private preset marker",
            "Private comfort sensor marker",
            "Private notification marker",
        ):
            with self.subTest(private=private):
                self.assertNotIn(private, rendered)

    async def test_download_omits_mapping_ids_in_both_active_repairs(self) -> None:
        marker = self.mapping.mapping_id
        entry = unified_entry(unique_id=DOMAIN)
        entry.add_to_hass(self.hass)
        entry.runtime_data = EcobeeUnifiedRuntime(self.manager)
        self.manager.sources.refresh_mapping_issue(
            replace(self.mapping, ecobee_entity="missing")
        )
        self.manager.reload.update_issue(self.mapping, True)
        self.hass.data[diagnostics._DIAGNOSTICS_DATA] = SimpleNamespace(
            platforms={
                DOMAIN: SimpleNamespace(
                    config_entry_diagnostics=async_get_config_entry_diagnostics
                )
            }
        )
        request = SimpleNamespace(app={http.KEY_HASS: self.hass})
        with (
            patch.object(
                diagnostics,
                "async_get_system_info",
                new_callable=AsyncMock,
                return_value={"user": "fixture"},
            ),
            patch.object(
                diagnostics,
                "async_get_custom_components",
                new_callable=AsyncMock,
                return_value={},
            ),
        ):
            response = await diagnostics.DownloadDiagnosticsView.get.__wrapped__(
                diagnostics.DownloadDiagnosticsView(),
                request,
                "config_entry",
                entry.entry_id,
            )
        bundle = json.loads(response.text)
        issues = bundle["issues"]
        self.assertEqual(2, len(issues))
        self.assertNotIn(marker, response.text)
        self.assertTrue(all("data" not in issue for issue in issues))
