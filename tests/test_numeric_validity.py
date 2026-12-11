"""Fault inputs must preserve honest field availability and source ownership."""

from __future__ import annotations

import unittest
from dataclasses import replace
from math import inf, nan
from types import MappingProxyType

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import UnitOfDensity
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.ecobee_unified.manager import MappingManager
from custom_components.ecobee_unified.models import (
    RawSource,
    SourceHealth,
    build_snapshot,
    command_matches,
    finite_number,
    finite_temperature,
    homekit_temperature_agrees,
)
from custom_components.ecobee_unified.source_contracts import (
    SOURCE_ROLES,
    SensorContract,
)

from .runtime_fixture import CoreRuntimeTestCase


def climate(
    current_temperature: object = 74.0, *, unit: str = "°F", **attributes: object
) -> RawSource:
    return RawSource(
        "heat",
        {
            "current_temperature": current_temperature,
            "unit_of_measurement": unit,
            **attributes,
        },
        health=SourceHealth.HEALTHY,
    )


class NumericValidityTests(unittest.TestCase):
    def test_numeric_shapes_fail_closed_without_conversion_errors(self) -> None:
        for name, value in (
            ("boolean", True),
            ("nan", nan),
            ("negative infinity", -inf),
            ("overflow", 10**400),
            ("absent", None),
        ):
            with self.subTest(name):
                self.assertIsNone(finite_number(value))
        self.assertEqual(12.5, finite_number(12.5))
        self.assertIsNone(finite_number("12.5"))
        self.assertEqual(12.5, finite_number("12.5", allow_text=True))
        for value in ("invalid", "1e400"):
            with self.subTest(state=value):
                self.assertIsNone(finite_number(value, allow_text=True))

    def test_absolute_zero_is_unit_specific_and_not_a_comfort_filter(self) -> None:
        for unit, absolute_zero in (("°C", -273.15), ("°F", -459.67), ("K", 0.0)):
            with self.subTest(unit=unit):
                self.assertEqual(absolute_zero, finite_temperature(absolute_zero, unit))
                self.assertIsNone(finite_temperature(absolute_zero - 0.001, unit))
        converted_zero = (-459.67 - 32) * 5 / 9
        self.assertEqual(converted_zero, finite_temperature(converted_zero, "°C"))
        for value, unit in ((-460.0, "°F"), (-273.2, "°C")):
            with self.subTest(serialized=value):
                self.assertEqual(
                    value, finite_temperature(value, unit, climate_source="homekit")
                )
                self.assertIsNone(finite_temperature(value, unit))
        self.assertEqual(
            -459.7, finite_temperature(-459.7, "°F", climate_source="ecobee")
        )
        self.assertIsNone(finite_temperature(-460, "°F", climate_source="ecobee"))
        self.assertEqual(1000.0, finite_temperature(1000.0, "°C"))

    def test_impossible_primary_falls_back_without_voting_or_health_rewrite(
        self,
    ) -> None:
        for unit, invalid, fallback in (
            ("°C", -273.21, 20.0),
            ("°F", -460.2, 74.0),
        ):
            with self.subTest(unit=unit):
                snapshot = build_snapshot(
                    climate(invalid, unit=unit), climate(fallback, unit=unit)
                )
                self.assertEqual(fallback, snapshot.current_temperature)
                self.assertEqual("ecobee", snapshot.provenance["current_temperature"])
                self.assertEqual(
                    SourceHealth.HEALTHY, snapshot.source_health["homekit"]
                )
                self.assertIn(
                    "homekit_current_temperature_invalid", snapshot.degradation
                )
                self.assertIn("homekit_read_fallback", snapshot.degradation)

    def test_agreeing_impossible_sources_do_not_manufacture_precision(self) -> None:
        homekit = climate(-1000)
        precise = RawSource("-1000", health=SourceHealth.HEALTHY)
        self.assertIsNone(homekit_temperature_agrees(precise, homekit))
        snapshot = build_snapshot(homekit, climate(-1000), homekit_temperature=precise)
        self.assertIsNone(snapshot.current_temperature)
        self.assertIn("homekit_temperature_invalid", snapshot.degradation)
        self.assertIn("current_temperature_unavailable", snapshot.degradation)

    def test_real_extremes_and_disagreement_preserve_existing_ownership(self) -> None:
        precise = RawSource("74", health=SourceHealth.HEALTHY)
        snapshot = build_snapshot(
            climate(212), climate(74), homekit_temperature=precise
        )
        self.assertEqual(212, snapshot.current_temperature)
        self.assertEqual("homekit", snapshot.provenance["current_temperature"])
        self.assertNotIn("homekit_current_temperature_invalid", snapshot.degradation)
        self.assertIn("homekit_temperature_diverged", snapshot.degradation)

    def test_normalization_failure_keeps_transport_health_and_reports_invalidity(
        self,
    ) -> None:
        for state in (None, "invalid"):
            with self.subTest(state=state):
                snapshot = build_snapshot(
                    climate(),
                    climate(),
                    homekit_temperature=RawSource(state, health=SourceHealth.HEALTHY),
                )
                self.assertEqual(74, snapshot.current_temperature)
                self.assertEqual("homekit", snapshot.provenance["current_temperature"])
                self.assertIs(
                    SourceHealth.HEALTHY, snapshot.source_health["homekit_temperature"]
                )
                self.assertIn("homekit_temperature_invalid", snapshot.degradation)
                self.assertNotIn(
                    "homekit_temperature_unavailable", snapshot.degradation
                )

    def test_invalid_optional_humidity_is_distinct_from_absence_and_recovers(
        self,
    ) -> None:
        invalid = build_snapshot(
            climate(current_humidity=-1), climate(current_humidity=nan)
        )
        self.assertIsNone(invalid.current_humidity)
        self.assertIn("homekit_current_humidity_invalid", invalid.degradation)
        self.assertIn("ecobee_current_humidity_invalid", invalid.degradation)
        self.assertTrue(
            all(
                health is SourceHealth.HEALTHY
                for health in invalid.source_health.values()
            )
        )
        for humidity in (None, 42):
            with self.subTest(humidity=humidity):
                recovered = build_snapshot(
                    climate(current_humidity=humidity), climate()
                )
                self.assertFalse(
                    any(reason.endswith("_invalid") for reason in recovered.degradation)
                )

    def test_overflowing_attributes_fail_per_field_and_leave_other_values_usable(
        self,
    ) -> None:
        for attribute, field in (
            ("current_temperature", "current_temperature"),
            ("current_humidity", "current_humidity"),
            ("temperature", "target_temperature"),
            ("target_temp_low", "target_temperature_low"),
            ("target_temp_high", "target_temperature_high"),
        ):
            with self.subTest(attribute=attribute):
                snapshot = build_snapshot(
                    climate(**{attribute: 10**400}), climate(**{attribute: 42})
                )
                self.assertEqual(42, getattr(snapshot, field))
                self.assertIn(f"homekit_{field}_invalid", snapshot.degradation)
                self.assertTrue(snapshot.available)
        vendor_invalid = build_snapshot(climate(), climate(fan_min_on_time=10**400))
        self.assertIsNone(vendor_invalid.minimum_fan_runtime)
        self.assertIn("ecobee_minimum_fan_runtime_invalid", vendor_invalid.degradation)

    def test_invalid_bound_metadata_disables_only_affected_control_metadata(
        self,
    ) -> None:
        snapshot = build_snapshot(
            climate(supported_features=1, min_temp=10**400, max_temp=90),
            climate(),
        )
        self.assertEqual(74, snapshot.current_temperature)
        self.assertTrue(snapshot.available)
        self.assertEqual(0, snapshot.supported_features)
        self.assertIn("homekit_temperature_metadata_unavailable", snapshot.degradation)

    def test_nonfinite_and_overflowing_confirmation_never_confirm(self) -> None:
        # Confirmation values come from the Ecobee source's target only.
        snapshot = build_snapshot(climate(), climate(temperature=74))
        self.assertTrue(command_matches(snapshot, {"target_temperature": 74}))
        for name, value in (
            ("overflow", 10**400),
            ("nan", nan),
            ("infinity", inf),
            ("boolean", True),
        ):
            with self.subTest(name):
                self.assertFalse(
                    command_matches(snapshot, {"target_temperature": value})
                )
                corrupt = replace(
                    snapshot,
                    confirmation_values=MappingProxyType({"target_temperature": value}),
                )
                self.assertFalse(command_matches(corrupt, {"target_temperature": 74}))
                self.assertFalse(
                    command_matches(corrupt, {"target_temperature": value})
                )

    def test_invalid_native_step_cannot_expand_confirmation_or_use_cloud_fusion(
        self,
    ) -> None:
        for name, step in (
            ("over span", 40.01),
            ("zero", 0),
            ("nan", nan),
            ("text", "0.5"),
        ):
            with self.subTest(name):
                homekit = climate(
                    supported_features=1,
                    min_temp=50,
                    max_temp=90,
                    target_temp_step=step,
                )
                snapshot = build_snapshot(
                    homekit,
                    climate(target_temp_step=0.5, temperature=85),
                    temperature_step_fusion_proven=True,
                )
                self.assertEqual(1, snapshot.supported_features)
                self.assertEqual((50, 90), (snapshot.min_temp, snapshot.max_temp))
                self.assertIsNone(snapshot.target_temperature_step)
                self.assertNotIn("target_temperature_step", snapshot.provenance)
                self.assertIn(
                    "homekit_target_temperature_step_invalid", snapshot.degradation
                )
                self.assertTrue(command_matches(snapshot, {"target_temperature": 85}))
                self.assertFalse(command_matches(snapshot, {"target_temperature": 70}))

    def test_native_step_span_and_omitted_step_fusion_boundaries(self) -> None:
        for step, expected_step, expected_owner in (
            (40, 40, "homekit"),
            (None, 0.5, "ecobee_same_device_fusion"),
        ):
            with self.subTest(step=step):
                snapshot = build_snapshot(
                    climate(min_temp=50, max_temp=90, target_temp_step=step),
                    climate(target_temp_step=0.5),
                    temperature_step_fusion_proven=True,
                )
                self.assertEqual(expected_step, snapshot.target_temperature_step)
                self.assertEqual(
                    expected_owner, snapshot.provenance["target_temperature_step"]
                )
                self.assertNotIn(
                    "homekit_target_temperature_step_invalid", snapshot.degradation
                )


class NumericBoundaryTests(CoreRuntimeTestCase):
    """Exercise conversion against real Core registry/state objects."""

    async def test_precise_conversion_preserves_transport_health(
        self,
    ) -> None:
        self.hass.config.units = US_CUSTOMARY_SYSTEM
        mapping = replace(
            self.mapping, homekit_temperature_entity=self.homekit_temperature.id
        )
        manager = MappingManager(self.hass, "entry_numeric", (mapping,), {})
        self.addAsyncCleanup(manager.async_stop)
        await manager.async_start()
        for state, unit, homekit_temperature, expected in (
            ("0", "K", -460.0, -459.67),
            ("-0.01", "K", 74.0, None),
            ("1e308", "°C", 74.0, None),
            ("NaN", "°F", 74.0, None),
        ):
            with self.subTest(state=state, unit=unit):
                self.hass.states.async_set(
                    self.homekit_temperature.entity_id,
                    state,
                    {"device_class": "temperature", "unit_of_measurement": unit},
                )
                self.hass.states.async_set(
                    self.homekit.entity_id,
                    "heat",
                    self._attributes(homekit_temperature)
                    | {"unit_of_measurement": "°F"},
                )
                await self.hass.async_block_till_done()
                await self._settle_temperature()
                snapshot = manager.snapshot(mapping.mapping_id)
                self.assertIs(
                    SourceHealth.HEALTHY, snapshot.source_health["homekit_temperature"]
                )
                if expected is None:
                    self.assertEqual(74.0, snapshot.current_temperature)
                    self.assertEqual(
                        "homekit", snapshot.provenance["current_temperature"]
                    )
                    self.assertIn("homekit_temperature_invalid", snapshot.degradation)
                else:
                    assert snapshot.current_temperature is not None
                    self.assertAlmostEqual(expected, snapshot.current_temperature)
                    self.assertEqual(
                        "homekit_temperature",
                        snapshot.provenance["current_temperature"],
                    )

    async def test_malformed_air_quality_contract_fails_without_conversion_error(
        self,
    ) -> None:
        self.hass.states.async_set(
            self.ecobee_aqi.entity_id,
            "42",
            {"device_class": "aqi", "unit_of_measurement": []},
        )
        validate = SOURCE_ROLES["ecobee_aqi_entity"].validator
        assert validate is not None
        self.assertFalse(validate(self.hass, self.ecobee_aqi.id))

    async def test_air_quality_admission_and_projection_share_numeric_bounds(
        self,
    ) -> None:
        for name, states in (
            ("ecobee_aqi_entity", ("0", "42.5", "-1", "inf", "unknown", "unavailable")),
            ("ecobee_co2_entity", ("42.5", "-1", "inf")),
            ("ecobee_voc_entity", ("0", "-1", "inf", "NaN", "unknown", "unavailable")),
        ):
            role = SOURCE_ROLES[name]
            contract = role.validator
            field = role.health_key
            assert isinstance(contract, SensorContract)
            assert field is not None
            outcomes = {
                "0": (True, 0.0),
                "42.5": (True, 42.5),
                "-1": (False, None),
                "inf": (False, None),
                "NaN": (False, None),
                "unknown": (True, None),
                "unavailable": (True, None),
            }
            for state in states:
                with self.subTest(field=field, state=state):
                    admitted, projected = outcomes[state]
                    self.hass.states.async_set(
                        self.ecobee_aqi.entity_id,
                        state,
                        {
                            "device_class": contract.device_class,
                            "unit_of_measurement": contract.unit,
                        },
                    )
                    self.assertEqual(
                        admitted,
                        contract(self.hass, self.ecobee_aqi.id),
                    )
                    source = RawSource(state, health=SourceHealth.HEALTHY)
                    snapshot = build_snapshot(
                        climate(), climate(), cloud_sensors={field: source}
                    )
                    self.assertEqual(projected, getattr(snapshot, field))

    async def test_voc_live_unit_and_quantity_override_native_registry_metadata(
        self,
    ) -> None:
        ecobee_entry = self.hass.config_entries.async_get_entry(
            self.ecobee.config_entry_id
        )
        assert ecobee_entry is not None
        voc = er.async_get(self.hass).async_get_or_create(
            "sensor",
            "ecobee",
            "numeric_validity_voc",
            config_entry=ecobee_entry,
            device_id=self.ecobee.device_id,
            original_device_class=SensorDeviceClass.VOLATILE_ORGANIC_COMPOUNDS,
            unit_of_measurement=UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
        )
        mapping = replace(self.mapping, ecobee_voc_entity=voc.id)
        manager = MappingManager(self.hass, "entry_numeric", (mapping,), {})
        self.addAsyncCleanup(manager.async_stop)
        for state, attributes, expected in (
            ("0.125", {"unit_of_measurement": "mg/m³"}, None),
            ("125", {"unit_of_measurement": None}, None),
            ("125", {"device_class": "humidity"}, None),
            (
                "125",
                {"unit_of_measurement": UnitOfDensity.MICROGRAMS_PER_CUBIC_METER},
                125,
            ),
            ("125", {}, 125),
        ):
            with self.subTest(attributes=attributes):
                self.hass.states.async_set(voc.entity_id, state, attributes)
                manager.refresh_mapping(mapping.mapping_id)
                snapshot = manager.snapshot(mapping.mapping_id)
                self.assertEqual(expected, snapshot.voc)
                self.assertEqual(
                    expected is None, "voc_unavailable" in snapshot.degradation
                )
                if expected is None:
                    self.assertIs(
                        SourceHealth.UNAVAILABLE, snapshot.source_health["voc"]
                    )
                else:
                    self.assertIs(SourceHealth.HEALTHY, snapshot.source_health["voc"])
