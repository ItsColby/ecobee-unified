"""Thermostat mapping forms and source-reference validation."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import probatio
from homeassistant.const import CONF_NAME
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import TextSelector

from .const import (
    CONF_ADD_ANOTHER,
    CONF_CONFIRM_CHANGE,
    CONF_ECOBEE_ENTITY,
    CONF_HOMEKIT_ENTITY,
)
from .flow_common import (
    BOOLEAN_SELECTOR,
    _resolved_or_reference,
)
from .models import MappingConfig
from .source_contracts import (
    SOURCE_ROLES,
    PhysicalIdentityStatus,
    SourceRole,
    physical_identity_status,
)

FLOW_SOURCE_ROLES = dict(
    sorted(
        SOURCE_ROLES.items(),
        key=lambda item: item[1].cadence_backed and not item[1].required,
    )
)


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
    }
    for key, role in FLOW_SOURCE_ROLES.items():
        marker = probatio.Required if role.required else probatio.Optional
        schema[
            marker(
                key,
                description={
                    "suggested_value": defaults.get(key, "" if role.required else None)
                },
            )
        ] = role.selector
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
    required = {
        key: _entity_reference(
            hass,
            str(user_input[key]),
            role.platform,
            role.domain,
            getattr(preserved, key) if preserved else None,
        )
        for key, role in SOURCE_ROLES.items()
        if role.required
    }
    homekit_entity, homekit_entry = required[CONF_HOMEKIT_ENTITY]
    ecobee_entity, ecobee_entry = required[CONF_ECOBEE_ENTITY]
    devices = {
        "homekit": homekit_entry.device_id if homekit_entry is not None else None,
        "ecobee": ecobee_entry.device_id if ecobee_entry is not None else None,
    }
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
        **{
            key: _optional_entity_reference(
                hass,
                user_input.get(key),
                role,
                getattr(preserved, key) if preserved else None,
                required_device_id=devices[role.side],
            )
            for key, role in FLOW_SOURCE_ROLES.items()
            if not role.required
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
    role: SourceRole,
    preserve_reference: str | None,
    *,
    required_device_id: str | None,
) -> str | None:
    if not entity_id:
        return None
    reference, entry = _entity_reference(
        hass, str(entity_id), role.platform, role.domain, preserve_reference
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
            raise probatio.Invalid(f"invalid_{role.platform}_source")
    elif entry is None or entry.device_id != required_device_id:
        raise probatio.Invalid(f"invalid_{role.platform}_source")
    if role.validator is not None and not role.validator(hass, reference):
        raise probatio.Invalid(role.flow_error or f"invalid_{role.platform}_source")
    return reference


def _validate_candidate_optional_sources(candidate: dict[str, Any]) -> set[str]:
    references = [
        str(reference)
        for key, role in SOURCE_ROLES.items()
        if not role.required and (reference := candidate.get(key))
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
            reference
            for key, role in SOURCE_ROLES.items()
            if not role.required and (reference := mapping.get(key))
        }
        if candidate_optional & existing_optional:
            raise probatio.Invalid("duplicate_optional_source")


def _mapping_form_defaults(hass: Any, mapping: dict[str, str]) -> dict[str, Any]:
    registry = er.async_get(hass)
    return {
        CONF_NAME: mapping[CONF_NAME],
        **{
            key: _resolved_or_reference(
                registry, mapping[key] if role.required else mapping.get(key)
            )
            for key, role in FLOW_SOURCE_ROLES.items()
        },
    }
