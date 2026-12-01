"""Privacy of the complete Home Assistant diagnostics download."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.components import diagnostics, http
from homeassistant.helpers import issue_registry as ir

from custom_components.ecobee_unified.const import DOMAIN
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
