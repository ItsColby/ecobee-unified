"""Multi-source datapoint forms and edit-meaning validation."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from typing import Any, Literal, cast, get_args
from uuid import uuid4

import probatio
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
)
from homeassistant.util.unit_conversion import TemperatureConverter

from .datapoints import (
    DatapointConfig,
    DatapointKind,
    SourceBinding,
    _finite_number,
    validate_datapoint,
    validate_datapoint_edit_sources,
)
from .flow_common import BOOLEAN_SELECTOR, SOURCE_SLOTS, _resolved_or_reference
from .models import ABSOLUTE_ZERO

DATAPOINT_DOMAINS = [
    "sensor",
    "binary_sensor",
    "climate",
    "select",
    "number",
]
DATAPOINT_SOURCE_SELECTOR = EntitySelector(
    EntitySelectorConfig(domain=DATAPOINT_DOMAINS)
)
DATAPOINT_KINDS = get_args(DatapointKind.__value__)


class _TemperatureBoundSelector(NumberSelector):
    """Keep HA's native number box without coercing booleans into bounds."""

    def __call__(self, data: Any) -> float:
        if isinstance(data, bool):
            raise probatio.Invalid("invalid_accepted_range")
        return super().__call__(data)


def _datapoint_schema(defaults: dict[str, Any]) -> probatio.Schema:
    """Describe quantities and each ordered source without guessing names."""
    schema: dict[probatio.Marker, Any] = {}
    for field, selector, default in (
        ("name", TextSelector(), ""),
        (
            "kind",
            SelectSelector(
                SelectSelectorConfig(
                    options=list(DATAPOINT_KINDS), translation_key="datapoint_kind"
                )
            ),
            "temperature",
        ),
        (
            "semantic",
            SelectSelector(
                SelectSelectorConfig(
                    options=[
                        "physical_temperature",
                        "control_temperature",
                        "elapsed_duration",
                        "minimum_fan_runtime_per_hour",
                    ],
                    translation_key="datapoint_semantic",
                )
            ),
            "physical_temperature",
        ),
        (
            "time_basis",
            SelectSelector(
                SelectSelectorConfig(
                    options=["current", "interval"], translation_key="time_basis"
                )
            ),
            "current",
        ),
        (
            "max_age_seconds",
            NumberSelector(
                NumberSelectorConfig(min=0, step=1, mode=NumberSelectorMode.BOX)
            ),
            0,
        ),
        ("fallback", BOOLEAN_SELECTOR, True),
    ):
        schema[probatio.Required(field, default=defaults.get(field, default))] = (
            selector
        )
    for field, selector in (
        ("unit", TextSelector()),
        (
            "minimum_value",
            _TemperatureBoundSelector(
                NumberSelectorConfig(step="any", mode=NumberSelectorMode.BOX)
            ),
        ),
        (
            "maximum_value",
            _TemperatureBoundSelector(
                NumberSelectorConfig(step="any", mode=NumberSelectorMode.BOX)
            ),
        ),
        (
            "interval_seconds",
            NumberSelector(
                NumberSelectorConfig(min=1, step=1, mode=NumberSelectorMode.BOX)
            ),
        ),
    ):
        schema[
            probatio.Optional(
                field, description={"suggested_value": defaults.get(field)}
            )
        ] = selector
    for slot in SOURCE_SLOTS:
        entity_field = f"{slot}_entity"
        marker = probatio.Optional if slot == "tertiary" else probatio.Required
        schema[
            marker(
                entity_field,
                description={"suggested_value": defaults.get(entity_field)},
            )
        ] = DATAPOINT_SOURCE_SELECTOR
        for suffix in ("attribute", "timestamp_attribute", "unit"):
            field = f"{slot}_{suffix}"
            schema[
                probatio.Optional(
                    field, description={"suggested_value": defaults.get(field)}
                )
            ] = TextSelector()
        age_field = f"{slot}_max_age_seconds"
        schema[
            probatio.Optional(
                age_field, description={"suggested_value": defaults.get(age_field)}
            )
        ] = NumberSelector(
            NumberSelectorConfig(min=0, step=1, mode=NumberSelectorMode.BOX)
        )
    schema[probatio.Required("confirm_equivalence", default=False)] = BOOLEAN_SELECTOR
    return probatio.Schema(schema)


def _datapoint_from_input(
    hass: Any, user_input: dict[str, Any], current: dict[str, Any] | None = None
) -> dict[str, Any]:
    registry = er.async_get(hass)
    name = str(user_input.get("name", "")).strip()
    if not name or len(name) > 64:
        raise probatio.Invalid("invalid_datapoint_name")
    sources = []
    for slot in SOURCE_SLOTS:
        selected = user_input.get(f"{slot}_entity")
        if not selected:
            if slot != "tertiary":
                raise probatio.Invalid("datapoint_source_missing")
            continue
        entry = registry.async_get(str(selected))
        if entry is None or entry.domain not in DATAPOINT_DOMAINS:
            raise probatio.Invalid("datapoint_source_missing")
        sources.append(
            SourceBinding(
                entry.id,
                max_age_seconds=_optional_datapoint_seconds(
                    user_input.get(f"{slot}_max_age_seconds")
                ),
                **{
                    suffix: str(user_input.get(f"{slot}_{suffix}", "")).strip() or None
                    for suffix in ("attribute", "timestamp_attribute", "unit")
                },
            )
        )
    kind = str(user_input.get("kind", ""))
    config = DatapointConfig(
        datapoint_id=str(current["datapoint_id"]) if current else uuid4().hex,
        name=name,
        kind=cast(DatapointKind, kind),
        sources=tuple(sources),
        unit=str(user_input.get("unit", "")).strip() or None,
        semantic=(
            str(user_input.get("semantic", ""))
            if kind in {"temperature", "duration"}
            else (current or {}).get("semantic")
        ),
        time_basis=cast(
            Literal["current", "interval"], str(user_input.get("time_basis", "current"))
        ),
        interval_seconds=_optional_datapoint_seconds(
            user_input.get("interval_seconds"), minimum=1
        ),
        max_age_seconds=_datapoint_seconds(user_input.get("max_age_seconds", 0)),
        fallback=user_input.get("fallback", True),
    )
    previous = DatapointConfig.from_dict(current) if current is not None else None
    if previous is not None:
        _validate_datapoint_edit_meaning(hass, previous, config)
    config = _datapoint_with_range(config, user_input, previous)
    validate_datapoint(hass, config)
    if not user_input.get("confirm_equivalence", False) and (
        previous is None or _datapoint_contract_changed(previous, config)
    ):
        raise probatio.Invalid("datapoint_equivalence_required")
    result = deepcopy(current or {})
    canonical = config.as_dict()
    result.update(canonical)
    old_sources = {
        (source["entity"], source.get("attribute")): source
        for source in (current or {}).get("sources", [])
    }
    result["sources"] = [
        {
            **{
                key: value
                for key, value in old_sources.get(
                    (source["entity"], source.get("attribute")), {}
                ).items()
                if key not in source
            },
            **source,
        }
        for source in canonical["sources"]
    ]
    return result


def _datapoint_with_range(
    config: DatapointConfig,
    user_input: dict[str, Any],
    previous: DatapointConfig | None,
) -> DatapointConfig:
    """Apply bounds in output units without reinterpreting an existing range."""
    bounds = {
        field: _datapoint_bound(user_input.get(field))
        for field in ("minimum_value", "maximum_value")
    }
    if (
        previous is not None
        and previous.unit != config.unit
        and any(getattr(previous, field) is not None for field in bounds)
    ):
        if any(bounds[field] != getattr(previous, field) for field in bounds):
            raise probatio.Invalid("datapoint_range_unit_change")
        assert previous.unit is not None and config.unit is not None
        bounds = {
            field: None
            if value is None
            else ABSOLUTE_ZERO[config.unit]
            if value == ABSOLUTE_ZERO[previous.unit]
            else TemperatureConverter.convert(value, previous.unit, config.unit)
            for field, value in bounds.items()
        }
    if bounds["minimum_value"] is None and bounds["maximum_value"] is None:
        return config
    return replace(
        config,
        minimum_value=bounds["minimum_value"],
        maximum_value=bounds["maximum_value"],
    )


def _datapoint_bound(value: Any) -> float | None:
    if value in (None, ""):
        return None
    return _finite_number(value, "invalid_accepted_range", error_type=probatio.Invalid)


def _validate_datapoint_edit_meaning(
    hass: HomeAssistant, previous: DatapointConfig, current: DatapointConfig
) -> None:
    """Keep one subject, quantity, role and time meaning behind a Recorder identity."""
    if (
        previous.kind != current.kind
        or (previous.semantic or previous.kind) != (current.semantic or current.kind)
        or previous.time_basis != current.time_basis
        or previous.interval_seconds != current.interval_seconds
        or (
            previous.unit != current.unit
            and current.kind not in {"temperature", "duration"}
        )
    ):
        raise probatio.Invalid("datapoint_meaning_change")
    # Generic numbers/text have no narrower native quantity contract. A different
    # binding may carry a different meaning even when its unit or value matches.
    if current.kind in {"number", "text"} and {
        (source.entity, source.attribute) for source in previous.sources
    } != {(source.entity, source.attribute) for source in current.sources}:
        raise probatio.Invalid("datapoint_meaning_change")
    validate_datapoint_edit_sources(hass, previous, current)


def _datapoint_seconds(value: Any, *, minimum: int = 0) -> int:
    number = _finite_number(
        value, "datapoint_invalid_timing", error_type=probatio.Invalid
    )
    if number != int(number) or number < minimum:
        raise probatio.Invalid("datapoint_invalid_timing")
    return int(number)


def _optional_datapoint_seconds(value: Any, *, minimum: int = 0) -> int | None:
    return None if value in (None, "") else _datapoint_seconds(value, minimum=minimum)


def _datapoint_contract_changed(
    previous: DatapointConfig, config: DatapointConfig
) -> bool:
    source_changes = [
        tuple(
            (source.entity, source.attribute, source.timestamp_attribute, source.unit)
            for source in item.sources
        )
        for item in (previous, config)
    ]
    return (
        source_changes[0] != source_changes[1]
        or previous.semantic != config.semantic
        or previous.unit != config.unit
    )


def _validate_datapoint_collection(
    rows: list[dict[str, Any]], candidate: dict[str, Any]
) -> None:
    if any(row.get("datapoint_id") == candidate["datapoint_id"] for row in rows):
        raise probatio.Invalid("invalid_datapoint_identity")
    for row in rows:
        if str(row.get("name", "")).strip().casefold() == candidate["name"].casefold():
            raise probatio.Invalid("duplicate_datapoint_name")


def _datapoint_form_defaults(hass: Any, row: dict[str, Any]) -> dict[str, Any]:
    config = DatapointConfig.from_dict(row)
    defaults = {
        field: getattr(config, field)
        for field in (
            "name",
            "kind",
            "semantic",
            "unit",
            "time_basis",
            "interval_seconds",
            "max_age_seconds",
            "fallback",
            "minimum_value",
            "maximum_value",
        )
        if getattr(config, field) is not None
    }
    if config.kind not in {"temperature", "duration"}:
        defaults["semantic"] = "physical_temperature"
    registry = er.async_get(hass)
    for slot, source in zip(SOURCE_SLOTS, config.sources, strict=False):
        values = source.as_dict()
        reference = values["entity"]
        defaults[f"{slot}_entity"] = _resolved_or_reference(registry, reference)
        for field in ("attribute", "timestamp_attribute", "unit", "max_age_seconds"):
            if values.get(field) is not None:
                defaults[f"{slot}_{field}"] = values[field]
    return defaults
