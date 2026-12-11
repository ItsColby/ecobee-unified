"""Thermostat mapping forms and source-reference validation."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Any
from uuid import uuid4

import probatio
from homeassistant.const import CONF_NAME
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    TextSelector,
)

from .const import (
    CONF_ADD_ANOTHER,
    CONF_CONFIRM_CHANGE,
    CONF_ECOBEE_AQI_ENTITY,
    CONF_ECOBEE_CO2_ENTITY,
    CONF_ECOBEE_ENTITY,
    CONF_ECOBEE_NOTIFY_ENTITY,
    CONF_ECOBEE_VOC_ENTITY,
    CONF_HOMEKIT_CLEAR_HOLD_ENTITY,
    CONF_HOMEKIT_ENTITY,
    CONF_HOMEKIT_PRESET_ENTITY,
    CONF_HOMEKIT_TEMPERATURE_ENTITY,
)
from .flow_common import (
    BOOLEAN_SELECTOR,
    _resolved_or_reference,
)
from .models import MappingConfig
from .source_contracts import (
    AIR_QUALITY_SENSOR_CONTRACTS,
    PhysicalIdentityStatus,
    homekit_action_contract_valid,
    physical_identity_status,
    sensor_contract_valid,
    temperature_source_unit,
)

HOMEKIT_CLIMATE_SELECTOR = EntitySelector(
    EntitySelectorConfig(domain="climate", integration="homekit_controller")
)
ECOBEE_CLIMATE_SELECTOR = EntitySelector(
    EntitySelectorConfig(domain="climate", integration="ecobee")
)
HOMEKIT_SENSOR_SELECTOR = EntitySelector(
    EntitySelectorConfig(domain="sensor", integration="homekit_controller")
)
ECOBEE_SENSOR_SELECTOR = EntitySelector(
    EntitySelectorConfig(domain="sensor", integration="ecobee")
)
HOMEKIT_SELECT_SELECTOR = EntitySelector(
    EntitySelectorConfig(domain="select", integration="homekit_controller")
)
HOMEKIT_BUTTON_SELECTOR = EntitySelector(
    EntitySelectorConfig(domain="button", integration="homekit_controller")
)
ECOBEE_NOTIFY_SELECTOR = EntitySelector(
    EntitySelectorConfig(domain="notify", integration="ecobee")
)
_AIR_QUALITY_FIELDS = {
    CONF_ECOBEE_AQI_ENTITY: "aqi",
    CONF_ECOBEE_CO2_ENTITY: "co2",
    CONF_ECOBEE_VOC_ENTITY: "voc",
}
_OPTIONAL_SOURCE_SELECTORS = {
    CONF_HOMEKIT_PRESET_ENTITY: HOMEKIT_SELECT_SELECTOR,
    CONF_HOMEKIT_CLEAR_HOLD_ENTITY: HOMEKIT_BUTTON_SELECTOR,
    CONF_HOMEKIT_TEMPERATURE_ENTITY: HOMEKIT_SENSOR_SELECTOR,
    CONF_ECOBEE_NOTIFY_ENTITY: ECOBEE_NOTIFY_SELECTOR,
    **dict.fromkeys(_AIR_QUALITY_FIELDS, ECOBEE_SENSOR_SELECTOR),
}
OPTIONAL_SOURCE_KEYS = tuple(_OPTIONAL_SOURCE_SELECTORS)


def _mapping_schema(
    defaults: dict[str, Any],
    *,
    include_add: bool = False,
    include_confirmation: bool = False,
) -> probatio.Schema:
    schema: dict[probatio.Marker, Any] = {
        probatio.Required(
            CONF_NAME,
            description={"suggested_value": defaults.get(CONF_NAME, "")},
        ): TextSelector(),
        probatio.Required(
            CONF_HOMEKIT_ENTITY,
            description={"suggested_value": defaults.get(CONF_HOMEKIT_ENTITY, "")},
        ): HOMEKIT_CLIMATE_SELECTOR,
        probatio.Required(
            CONF_ECOBEE_ENTITY,
            description={"suggested_value": defaults.get(CONF_ECOBEE_ENTITY, "")},
        ): ECOBEE_CLIMATE_SELECTOR,
    }
    for key, selector in _OPTIONAL_SOURCE_SELECTORS.items():
        schema[
            probatio.Optional(
                key,
                description={"suggested_value": defaults.get(key)},
            )
        ] = selector
    if include_add:
        schema[
            probatio.Required(
                CONF_ADD_ANOTHER, default=defaults.get(CONF_ADD_ANOTHER, False)
            )
        ] = BOOLEAN_SELECTOR
    if include_confirmation:
        schema[probatio.Required(CONF_CONFIRM_CHANGE, default=False)] = BOOLEAN_SELECTOR
    return probatio.Schema(schema)


def _mapping_from_input(
    hass: Any,
    user_input: dict[str, Any],
    *,
    preserved: MappingConfig | None = None,
) -> dict[str, str]:
    name = str(user_input[CONF_NAME]).strip()
    if not name or len(name) > 64:
        raise probatio.Invalid("invalid_name")
    _validate_candidate_optional_sources(user_input)
    homekit_entity, homekit_entry = _entity_reference(
        hass,
        str(user_input[CONF_HOMEKIT_ENTITY]),
        "homekit_controller",
        "climate",
        preserved.homekit_entity if preserved else None,
    )
    ecobee_entity, ecobee_entry = _entity_reference(
        hass,
        str(user_input[CONF_ECOBEE_ENTITY]),
        "ecobee",
        "climate",
        preserved.ecobee_entity if preserved else None,
    )
    homekit_device_id = homekit_entry.device_id if homekit_entry is not None else None
    ecobee_device_id = ecobee_entry.device_id if ecobee_entry is not None else None
    identity_status = physical_identity_status(hass, homekit_entity, ecobee_entity)
    if identity_status is PhysicalIdentityStatus.MISMATCH:
        raise probatio.Invalid("physical_device_mismatch")
    if identity_status is PhysicalIdentityStatus.UNPROVEN and not (
        preserved is not None
        and homekit_entity == preserved.homekit_entity
        and ecobee_entity == preserved.ecobee_entity
    ):
        raise probatio.Invalid("physical_device_identity_unproven")
    mapping = MappingConfig(
        mapping_id=(preserved.mapping_id if preserved else None) or uuid4().hex,
        name=name,
        homekit_entity=homekit_entity,
        ecobee_entity=ecobee_entity,
        homekit_preset_entity=_optional_entity_reference(
            hass,
            user_input.get(CONF_HOMEKIT_PRESET_ENTITY),
            "homekit_controller",
            "select",
            preserved.homekit_preset_entity if preserved else None,
            required_device_id=homekit_device_id,
            contract=(
                partial(homekit_action_contract_valid, hass, role="preset"),
                "invalid_homekit_preset_source",
            ),
        ),
        homekit_clear_hold_entity=_optional_entity_reference(
            hass,
            user_input.get(CONF_HOMEKIT_CLEAR_HOLD_ENTITY),
            "homekit_controller",
            "button",
            preserved.homekit_clear_hold_entity if preserved else None,
            required_device_id=homekit_device_id,
            contract=(
                partial(homekit_action_contract_valid, hass, role="clear_hold"),
                "invalid_homekit_clear_hold_source",
            ),
        ),
        homekit_temperature_entity=_optional_entity_reference(
            hass,
            user_input.get(CONF_HOMEKIT_TEMPERATURE_ENTITY),
            "homekit_controller",
            "sensor",
            preserved.homekit_temperature_entity if preserved else None,
            required_device_id=homekit_device_id,
            contract=(
                lambda reference: temperature_source_unit(hass, reference) is not None,
                "invalid_homekit_temperature_source",
            ),
        ),
        ecobee_notify_entity=_optional_entity_reference(
            hass,
            user_input.get(CONF_ECOBEE_NOTIFY_ENTITY),
            "ecobee",
            "notify",
            preserved.ecobee_notify_entity if preserved else None,
            required_device_id=ecobee_device_id,
        ),
        **{
            config_key: _optional_entity_reference(
                hass,
                user_input.get(config_key),
                "ecobee",
                "sensor",
                getattr(preserved, config_key) if preserved else None,
                required_device_id=ecobee_device_id,
                contract=(
                    partial(
                        sensor_contract_valid,
                        hass,
                        contract=AIR_QUALITY_SENSOR_CONTRACTS[contract_name],
                    ),
                    f"invalid_ecobee_{contract_name}_source",
                ),
            )
            for config_key, contract_name in _AIR_QUALITY_FIELDS.items()
        },
    )
    return mapping.as_dict()


def _entity_reference(
    hass: Any,
    entity_id: str,
    platform: str,
    domain: str,
    preserve_reference: str | None = None,
) -> tuple[str, er.RegistryEntry | None]:
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None and preserve_reference and entity_id == preserve_reference:
        return preserve_reference, None
    if entry is None or entry.platform != platform or entry.domain != domain:
        raise probatio.Invalid(f"invalid_{platform}_source")
    if platform == "homekit_controller" and (
        entry.device_id is None or dr.async_get(hass).async_get(entry.device_id) is None
    ):
        if entry.id == preserve_reference:
            return entry.id, None
        raise probatio.Invalid("homekit_device_required")
    return entry.id, entry


def _optional_entity_reference(
    hass: Any,
    entity_id: Any,
    platform: str,
    domain: str,
    preserve_reference: str | None,
    *,
    required_device_id: str | None,
    contract: tuple[Callable[[str], bool], str] | None = None,
) -> str | None:
    if not entity_id:
        return None
    reference, entry = _entity_reference(
        hass, str(entity_id), platform, domain, preserve_reference
    )
    if (
        entry is None
        and er.async_resolve_entity_id(er.async_get(hass), reference) is None
    ):
        return reference
    if required_device_id is None:
        # An absent parent can preserve saved intent, but cannot establish the
        # physical association of a newly selected optional source.
        if reference != preserve_reference:
            raise probatio.Invalid(f"invalid_{platform}_source")
    elif entry is None or entry.device_id != required_device_id:
        raise probatio.Invalid(f"invalid_{platform}_source")
    if contract is not None:
        is_valid, error = contract
        if not is_valid(reference):
            raise probatio.Invalid(error)
    return reference


def _validate_candidate_optional_sources(candidate: dict[str, Any]) -> set[str]:
    references = [
        str(reference)
        for key in OPTIONAL_SOURCE_KEYS
        if (reference := candidate.get(key))
    ]
    unique_references = set(references)
    if len(references) != len(unique_references):
        raise probatio.Invalid("duplicate_optional_source")
    return unique_references


def _validate_no_duplicate_sources(
    existing: list[dict[str, str]], candidate: dict[str, str]
) -> None:
    candidate_optional = _validate_candidate_optional_sources(candidate)
    candidate_name = candidate[CONF_NAME].casefold()
    for mapping in existing:
        if mapping[CONF_NAME].strip().casefold() == candidate_name:
            raise probatio.Invalid("duplicate_mapping_name")
        if mapping[CONF_HOMEKIT_ENTITY] == candidate[CONF_HOMEKIT_ENTITY]:
            raise probatio.Invalid("duplicate_homekit_source")
        if mapping[CONF_ECOBEE_ENTITY] == candidate[CONF_ECOBEE_ENTITY]:
            raise probatio.Invalid("duplicate_ecobee_source")
        existing_optional = {
            reference for key in OPTIONAL_SOURCE_KEYS if (reference := mapping.get(key))
        }
        if candidate_optional & existing_optional:
            raise probatio.Invalid("duplicate_optional_source")


def _mapping_form_defaults(hass: Any, mapping: dict[str, str]) -> dict[str, Any]:
    registry = er.async_get(hass)
    return {
        CONF_NAME: mapping[CONF_NAME],
        CONF_HOMEKIT_ENTITY: _resolved_or_reference(
            registry, mapping[CONF_HOMEKIT_ENTITY]
        ),
        CONF_ECOBEE_ENTITY: _resolved_or_reference(
            registry, mapping[CONF_ECOBEE_ENTITY]
        ),
        **{
            key: _resolved_or_reference(registry, mapping.get(key))
            for key in OPTIONAL_SOURCE_KEYS
        },
    }
