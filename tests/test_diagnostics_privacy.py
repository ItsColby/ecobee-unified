"""Privacy of the complete Home Assistant diagnostics download."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.components import diagnostics, http
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import issue_registry as ir

from custom_components.ecobee_unified import (
    _PENDING_REPAIR_DISMISSALS,
    _remove_legacy_issues,
    async_setup_entry,
)
from custom_components.ecobee_unified.const import CONF_MAPPINGS, DOMAIN
from custom_components.ecobee_unified.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.ecobee_unified.issue_ids import (
    mapping_issue_id,
    silent_temperature_issue_id,
)
from custom_components.ecobee_unified.runtime import EcobeeUnifiedRuntime

from .runtime_fixture import CoreRuntimeTestCase, unified_entry


class DiagnosticsPrivacyTests(CoreRuntimeTestCase):
    async def test_download_omits_mapping_ids_in_both_active_repairs(self) -> None:
        marker = self.mapping.mapping_id
        entry = unified_entry(unique_id=DOMAIN)
        entry.add_to_hass(self.hass)
        entry.runtime_data = EcobeeUnifiedRuntime(self.manager)
        with patch.object(
            self.manager,
            "_required_source_issues",
            return_value=(["missing"], None, None),
        ):
            self.manager._refresh_mapping_issue(self.mapping)
        self.manager._handle_temperature_silence(self.mapping, True)
        registry = ir.async_get(self.hass)
        source_issue = registry.async_get_issue(DOMAIN, mapping_issue_id(marker))
        silent_issue = registry.async_get_issue(
            DOMAIN, silent_temperature_issue_id(marker)
        )
        assert source_issue is not None and silent_issue is not None
        self.assertNotEqual(source_issue.issue_id, silent_issue.issue_id)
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

    async def test_failed_setup_removes_legacy_and_orphan_repairs(self) -> None:
        registry = ir.async_get(self.hass)
        legacy = f"mapping_{self.mapping.mapping_id}"
        orphan = "homekit_temperature_silent_synthetic_orphan"
        for issue_id in (legacy, orphan):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="mapping_source_missing",
            )
        registry.async_ignore(DOMAIN, legacy, True)
        entry = unified_entry(
            data={CONF_MAPPINGS: [self.mapping.as_dict(), self.mapping.as_dict()]}
        )
        entry.add_to_hass(self.hass)
        with self.assertRaises(ConfigEntryError):
            await async_setup_entry(self.hass, entry)
        self.assertIsNone(registry.async_get_issue(DOMAIN, legacy))
        self.assertIsNone(registry.async_get_issue(DOMAIN, orphan))

    async def test_legacy_dismissal_is_mapped_to_new_identifier(self) -> None:
        registry = ir.async_get(self.hass)
        legacy = f"mapping_{self.mapping.mapping_id}"
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            legacy,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="mapping_source_missing",
        )
        registry.async_ignore(DOMAIN, legacy, True)
        self.assertEqual(
            {mapping_issue_id(self.mapping.mapping_id)},
            _remove_legacy_issues(self.hass),
        )
        self.assertIsNone(registry.async_get_issue(DOMAIN, legacy))

    async def test_setup_preserves_dismissal_when_issue_reappears(self) -> None:
        await self.manager.async_stop()
        registry = ir.async_get(self.hass)
        legacy = f"mapping_{self.mapping.mapping_id}"
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            legacy,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="mapping_source_missing",
        )
        registry.async_ignore(DOMAIN, legacy, True)
        failed = unified_entry(
            data={CONF_MAPPINGS: [self.mapping.as_dict(), self.mapping.as_dict()]}
        )
        failed.add_to_hass(self.hass)
        with self.assertRaises(ConfigEntryError):
            await async_setup_entry(self.hass, failed)
        self.assertIsNone(registry.async_get_issue(DOMAIN, legacy))
        stored = dict(failed.data)
        self.assertIn(_PENDING_REPAIR_DISMISSALS, stored)
        stored[CONF_MAPPINGS] = [self.mapping.as_dict()]
        entry = unified_entry(data=stored)
        entry.add_to_hass(self.hass)
        with (
            patch("custom_components.ecobee_unified._remove_orphaned_entities"),
            patch.object(
                self.hass.config_entries,
                "async_forward_entry_setups",
                new_callable=AsyncMock,
            ),
            patch(
                "custom_components.ecobee_unified.manager_sources.SourceReader._required_source_issues",
                return_value=(["missing"], None, None),
            ),
        ):
            await async_setup_entry(self.hass, entry)
        current = registry.async_get_issue(
            DOMAIN, mapping_issue_id(self.mapping.mapping_id)
        )
        assert current is not None
        self.assertIsNotNone(current.dismissed_version)
        self.assertNotIn(_PENDING_REPAIR_DISMISSALS, entry.data)
        self.assertEqual(set(), _remove_legacy_issues(self.hass))
        self.assertEqual(current, registry.async_get_issue(DOMAIN, current.issue_id))
        self.assertIsNone(registry.async_get_issue(DOMAIN, legacy))
        manager = entry.runtime_data.manager
        manager._refresh_mapping_issue(self.mapping)
        self.assertIsNone(registry.async_get_issue(DOMAIN, current.issue_id))
        with patch.object(
            manager, "_required_source_issues", return_value=(["missing"], None, None)
        ):
            manager._refresh_mapping_issue(self.mapping)
        recurring = registry.async_get_issue(DOMAIN, current.issue_id)
        assert recurring is not None
        self.assertIsNone(recurring.dismissed_version)
        await manager.async_stop()

    async def test_old_version_pending_dismissal_does_not_hide_current_issue(
        self,
    ) -> None:
        await self.manager.async_stop()
        entry = unified_entry(
            data={
                CONF_MAPPINGS: [self.mapping.as_dict()],
                _PENDING_REPAIR_DISMISSALS: {
                    "version": "2000.1.1",
                    "ids": [mapping_issue_id(self.mapping.mapping_id)],
                },
            }
        )
        entry.add_to_hass(self.hass)
        with (
            patch("custom_components.ecobee_unified._remove_orphaned_entities"),
            patch.object(
                self.hass.config_entries,
                "async_forward_entry_setups",
                new_callable=AsyncMock,
            ),
            patch(
                "custom_components.ecobee_unified.manager_sources.SourceReader._required_source_issues",
                return_value=(["missing"], None, None),
            ),
        ):
            await async_setup_entry(self.hass, entry)
        issue = ir.async_get(self.hass).async_get_issue(
            DOMAIN, mapping_issue_id(self.mapping.mapping_id)
        )
        assert issue is not None
        self.assertIsNone(issue.dismissed_version)
        self.assertNotIn(_PENDING_REPAIR_DISMISSALS, entry.data)
        await entry.runtime_data.manager.async_stop()
