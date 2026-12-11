"""Supported registry contracts for explicitly mapped source entities."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from math import isfinite
from typing import Any, Literal

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfDensity,
    UnitOfRatio,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import EntitySelector, EntitySelectorConfig

from .const import (
    CONF_ECOBEE_AQI_ENTITY,
    CONF_ECOBEE_CO2_ENTITY,
    CONF_ECOBEE_ENTITY,
    CONF_ECOBEE_NOTIFY_ENTITY,
    CONF_ECOBEE_VOC_ENTITY,
    CONF_HOMEKIT_CLEAR_HOLD_ENTITY,
    CONF_HOMEKIT_ENTITY,
    CONF_HOMEKIT_PRESET_ENTITY,
    CONF_HOMEKIT_TEMPERATURE_ENTITY,
    SUFFIX_AIR_QUALITY_INDEX,
    SUFFIX_CO2,
    SUFFIX_NOTIFICATION,
    SUFFIX_RESUME_PROGRAM,
    SUFFIX_VOC,
)

UNAVAILABLE_STATES = frozenset({STATE_UNKNOWN, STATE_UNAVAILABLE})


class PhysicalIdentityStatus(StrEnum):
    """Proof state for one HomeKit and Ecobee thermostat pairing."""

    MATCH = "match"
    MISMATCH = "mismatch"
    UNPROVEN = "unproven"


@dataclass(frozen=True, slots=True)
class SensorContract:
    """One bounded sensor semantic accepted from the Ecobee integration."""

    device_class: SensorDeviceClass
    unit: str | None

    def __call__(self, hass: HomeAssistant, reference: str) -> bool:
        return sensor_contract_valid(hass, reference, self)


@dataclass(frozen=True, slots=True)
class SourceRole:
    """Contract and projections of one mapped source."""

    side: Literal["homekit", "ecobee"]
    platform: str
    domain: str
    review_label: str
    repair_label: str | None = None
    required: bool = False
    validator: Callable[[HomeAssistant, str], bool] | None = None
    flow_error: str | None = None
    writer_flag: str | None = None
    writer_capability: str | None = None
    health_key: str | None = None
    cadence_backed: bool = False
    owned_suffix: str | None = None
    platform_gate: bool = False

    @property
    def selector(self) -> EntitySelector:
        return EntitySelector(
            EntitySelectorConfig(domain=self.domain, integration=self.platform)
        )


HOMEKIT_PRESET_OPTIONS = frozenset({"home", "sleep", "away"})
HOMEKIT_CLEAR_HOLD_TRANSLATION_KEYS = frozenset({None, "clear_hold"})


def climate_temperature_unit(
    hass: HomeAssistant,
    attributes: Mapping[str, Any],
    *,
    use_unit_attribute: bool = False,
) -> Any:
    """Return the unit of a climate state's temperature attributes.

    Core serializes the unit its values were converted to as `temperature_unit`;
    a unit-system change leaves cached states in the old unit, so that attribute
    outranks `unit_of_measurement` (when requested) and the global unit.
    """

    serialized = attributes.get("temperature_unit")
    if isinstance(serialized, str) and serialized in UnitOfTemperature:
        return serialized
    if use_unit_attribute:
        return attributes.get(
            ATTR_UNIT_OF_MEASUREMENT, hass.config.units.temperature_unit
        )
    return hass.config.units.temperature_unit


def physical_identity_status(
    hass: HomeAssistant, homekit_reference: str, ecobee_reference: str
) -> PhysicalIdentityStatus:
    """Compare the stable identities exposed by installed Core integrations."""

    homekit_device = _device_for_reference(hass, homekit_reference)
    ecobee_device = _device_for_reference(hass, ecobee_reference)
    if homekit_device is None or ecobee_device is None:
        return PhysicalIdentityStatus.UNPROVEN
    homekit_serial = normalized_identity(homekit_device.serial_number)
    ecobee_identifiers = {
        normalized
        for domain, value in ecobee_device.identifiers
        if domain == "ecobee" and (normalized := normalized_identity(value))
    }
    if homekit_serial is None or len(ecobee_identifiers) != 1:
        return PhysicalIdentityStatus.UNPROVEN
    return (
        PhysicalIdentityStatus.MATCH
        if homekit_serial in ecobee_identifiers
        else PhysicalIdentityStatus.MISMATCH
    )


def sensor_contract_valid(
    hass: HomeAssistant, entity_reference: str, contract: SensorContract
) -> bool:
    """Validate one sensor's physical quantity, unit, and bounded state shape."""

    entry = er.async_get(hass).async_get(entity_reference)
    if entry is None:
        return False
    state = hass.states.get(entry.entity_id)
    # A sensor's live value may use a user-selected unit or device class. Native
    # registry metadata must never relabel an explicitly different live value.
    attributes = state.attributes if state else {}
    device_class = attributes.get(ATTR_DEVICE_CLASS, entry.original_device_class)
    unit = attributes.get(ATTR_UNIT_OF_MEASUREMENT, entry.unit_of_measurement)
    normalized_unit = str(unit) if unit is not None and unit != "" else None
    if device_class != contract.device_class or normalized_unit != contract.unit:
        return False
    if state is None or state.state in UNAVAILABLE_STATES:
        return True
    return nonnegative_number(state.state) is not None


def temperature_source_unit(
    hass: HomeAssistant, entity_reference: str
) -> UnitOfTemperature | None:
    """Validate temperature metadata and present numeric state consistently.

    Explicit live class/unit attributes belong to the current value, including
    invalid null or empty attributes.
    Missing, unknown, or unavailable state retains a valid metadata contract;
    availability, association, conversion, and physical limits have other owners.
    """

    entry = er.async_get(hass).async_get(entity_reference)
    if entry is None:
        return None
    state = hass.states.get(entry.entity_id)
    attributes = state.attributes if state else {}
    device_class = attributes.get(ATTR_DEVICE_CLASS, entry.original_device_class)
    if device_class != SensorDeviceClass.TEMPERATURE:
        return None
    unit = attributes.get(ATTR_UNIT_OF_MEASUREMENT, entry.unit_of_measurement)
    try:
        temperature_unit = UnitOfTemperature(str(unit))
    except ValueError:
        return None
    if (
        state is not None
        and state.state not in UNAVAILABLE_STATES
        and finite_number(state.state, allow_text=True) is None
    ):
        return None
    return temperature_unit


def homekit_action_contract_valid(
    hass: HomeAssistant,
    entity_reference: str,
    role: Literal["preset", "clear_hold"],
) -> bool:
    """Reject action roles contradicted by supported public entity metadata.

    Current Mode has a supported option contract. HomeKit marks Clear Hold with
    the ``clear_hold`` translation key; older entries lack it, so an
    uncategorized, classless button without a key is still accepted.
    Association and current writer availability are separate caller checks.
    """

    entry = er.async_get(hass).async_get(entity_reference)
    expected_domain = "select" if role == "preset" else "button"
    if (
        entry is None
        or entry.platform != "homekit_controller"
        or entry.domain != expected_domain
        or entry.entity_category is not None
    ):
        return False
    state = hass.states.get(entry.entity_id)
    attributes = state.attributes if state else {}
    if any(
        device_class is not None and device_class != ""
        for device_class in (
            entry.original_device_class,
            entry.device_class,
            attributes.get(ATTR_DEVICE_CLASS),
        )
    ):
        return False
    if role == "clear_hold":
        return entry.translation_key in HOMEKIT_CLEAR_HOLD_TRANSLATION_KEYS
    if entry.translation_key not in {None, "ecobee_mode"}:
        return False
    options = attributes.get("options", (entry.capabilities or {}).get("options"))
    if not isinstance(options, list | tuple) or not options:
        return False
    if not all(isinstance(option, str) for option in options):
        return False
    normalized = {option.casefold() for option in options}
    return len(normalized) == len(options) and normalized <= HOMEKIT_PRESET_OPTIONS


def device_for_entry(
    hass: HomeAssistant, entry: er.RegistryEntry
) -> dr.DeviceEntry | None:
    """Return the entry's physical device, or None for a missing or child device."""

    if entry.device_id is None:
        return None
    device = dr.async_get(hass).async_get(entry.device_id)
    # Child devices cannot prove the physical thermostat's serial identity.
    return device if isinstance(device, dr.DeviceEntry) else None


def _device_for_reference(
    hass: HomeAssistant, entity_reference: str
) -> dr.DeviceEntry | None:
    entry = er.async_get(hass).async_get(entity_reference)
    return None if entry is None else device_for_entry(hass, entry)


def normalized_identity(value: str | None) -> str | None:
    if value is None or not (normalized := value.strip().casefold()):
        return None
    return normalized


def finite_number(value: object, *, allow_text: bool = False) -> float | None:
    """Parse one bounded numeric shape without leaking conversion failures."""

    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    if isinstance(value, str) and not allow_text:
        return None
    try:
        number = float(value)
    except OverflowError, ValueError:
        return None
    return number if isfinite(number) else None


def nonnegative_number(value: object) -> float | None:
    """Parse a finite, nonnegative sensor reading, including state text."""

    number = finite_number(value, allow_text=True)
    return number if number is not None and number >= 0 else None


def _temperature_source_valid(hass: HomeAssistant, reference: str) -> bool:
    return temperature_source_unit(hass, reference) is not None


SOURCE_ROLES: dict[str, SourceRole] = {
    CONF_HOMEKIT_ENTITY: SourceRole(
        "homekit",
        "homekit_controller",
        "climate",
        "HomeKit thermostat",
        required=True,
        writer_flag="homekit_writable",
        health_key="homekit",
    ),
    CONF_ECOBEE_ENTITY: SourceRole(
        "ecobee",
        "ecobee",
        "climate",
        "Ecobee thermostat",
        required=True,
        writer_flag="ecobee_writable",
        health_key="ecobee",
        cadence_backed=True,
    ),
    CONF_HOMEKIT_PRESET_ENTITY: SourceRole(
        "homekit",
        "homekit_controller",
        "select",
        "Comfort profile action",
        "HomeKit preset",
        validator=partial(homekit_action_contract_valid, role="preset"),
        flow_error="invalid_homekit_preset_source",
        writer_flag="homekit_preset_writable",
        writer_capability="preset_control",
        health_key="homekit_preset",
    ),
    CONF_HOMEKIT_CLEAR_HOLD_ENTITY: SourceRole(
        "homekit",
        "homekit_controller",
        "button",
        "Clear hold action",
        "HomeKit clear hold",
        validator=partial(homekit_action_contract_valid, role="clear_hold"),
        flow_error="invalid_homekit_clear_hold_source",
        writer_flag="homekit_clear_hold_writable",
        writer_capability="clear_hold",
        owned_suffix=SUFFIX_RESUME_PROGRAM,
        platform_gate=True,
    ),
    CONF_HOMEKIT_TEMPERATURE_ENTITY: SourceRole(
        "homekit",
        "homekit_controller",
        "sensor",
        "Physical temperature",
        "HomeKit temperature",
        validator=_temperature_source_valid,
        flow_error="invalid_homekit_temperature_source",
        health_key="homekit_temperature",
    ),
    CONF_ECOBEE_AQI_ENTITY: SourceRole(
        "ecobee",
        "ecobee",
        "sensor",
        "Air quality index",
        "Ecobee air quality",
        validator=SensorContract(SensorDeviceClass.AQI, None),
        flow_error="invalid_ecobee_aqi_source",
        health_key="air_quality_index",
        cadence_backed=True,
        owned_suffix=SUFFIX_AIR_QUALITY_INDEX,
    ),
    CONF_ECOBEE_CO2_ENTITY: SourceRole(
        "ecobee",
        "ecobee",
        "sensor",
        "Carbon dioxide",
        "Ecobee carbon dioxide",
        validator=SensorContract(SensorDeviceClass.CO2, UnitOfRatio.PARTS_PER_MILLION),
        flow_error="invalid_ecobee_co2_source",
        health_key="co2",
        cadence_backed=True,
        owned_suffix=SUFFIX_CO2,
    ),
    CONF_ECOBEE_VOC_ENTITY: SourceRole(
        "ecobee",
        "ecobee",
        "sensor",
        "VOC",
        "Ecobee volatile organic compounds",
        validator=SensorContract(
            SensorDeviceClass.VOLATILE_ORGANIC_COMPOUNDS,
            UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
        ),
        flow_error="invalid_ecobee_voc_source",
        health_key="voc",
        cadence_backed=True,
        owned_suffix=SUFFIX_VOC,
    ),
    CONF_ECOBEE_NOTIFY_ENTITY: SourceRole(
        "ecobee",
        "ecobee",
        "notify",
        "Notification action",
        "Ecobee notification",
        writer_flag="ecobee_notify_writable",
        writer_capability="thermostat_notification",
        owned_suffix=SUFFIX_NOTIFICATION,
        platform_gate=True,
    ),
}
