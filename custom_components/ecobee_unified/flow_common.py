"""Selectors and row helpers shared by the Ecobee Unified flows."""

from __future__ import annotations

from typing import Any

import probatio
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    BooleanSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
)

BOOLEAN_SELECTOR = BooleanSelector()
SOURCE_SLOTS = ("primary", "secondary", "tertiary")


def _single_row(
    rows: list[dict[str, Any]], key: str, value: Any
) -> dict[str, Any] | None:
    """Return the only row whose key matches, or None when absent or ambiguous."""
    matches = [row for row in rows if row.get(key) == value]
    return matches[0] if len(matches) == 1 else None


def _row_selection_schema(rows: list[dict[str, Any]], key: str) -> probatio.Schema:
    return probatio.Schema(
        {
            probatio.Required(key): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=str(row[key]), label=str(row["name"]))
                        for row in rows
                    ]
                )
            )
        }
    )


def _resolved_or_reference(
    registry: er.EntityRegistry, reference: str | None
) -> str | None:
    if reference is None:
        return None
    return er.async_resolve_entity_id(registry, reference) or reference
