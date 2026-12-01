"""Legacy Repairs-id migration for setup.

Delete this file together with `_remove_legacy_issues` and
`_PENDING_REPAIR_DISMISSALS` in `custom_components/ecobee_unified/__init__.py`
once the removal condition stated beside `_remove_legacy_issues` holds.
"""

from unittest.mock import AsyncMock, patch

from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import issue_registry as ir

from custom_components.ecobee_unified import (
    _PENDING_REPAIR_DISMISSALS,
    _remove_legacy_issues,
    async_setup_entry,
)
from custom_components.ecobee_unified.const import CONF_MAPPINGS, DOMAIN
from custom_components.ecobee_unified.issue_ids import mapping_issue_id

from .runtime_fixture import CoreRuntimeTestCase, unified_entry


class LegacyRepairsMigrationTests(CoreRuntimeTestCase):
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
        _remove_legacy_issues(self.hass)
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
