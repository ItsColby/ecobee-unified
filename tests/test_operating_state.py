"""Coherent equipment detail and configurable reads without writer changes."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from custom_components.ecobee_unified.models import (
    READ_POLICY_FIELDS,
    RawSource,
    SourceHealth,
    build_snapshot,
    degradation_advisories,
    degradation_problem_reasons,
)
from custom_components.ecobee_unified.sensor import EQUIPMENT_STAGE_OPTIONS


def report(
    action: str, equipment: str | None = "", temperature: float = 21.0
) -> RawSource:
    return RawSource(
        "heat_cool",
        {
            "hvac_action": action,
            "equipment_running": equipment,
            "current_temperature": temperature,
            "current_humidity": 42.0,
            "temperature": 22.0,
            "target_temp_low": 19.0,
            "target_temp_high": 24.0,
            "fan_mode": "auto",
            "unit_of_measurement": "°C",
            "supported_features": 3,
            "hvac_modes": ["off", "heat", "cool", "heat_cool"],
        },
        health=SourceHealth.HEALTHY,
        reported_at="2026-01-01T12:00:00+00:00",
    )


@pytest.mark.parametrize(
    ("local", "cloud", "equipment", "reported", "status"),
    [
        ("idle", "cooling", "compCool1,fan", "cool_stage_1", "disagreement"),
        ("cooling", "idle", "", "idle", "disagreement"),
        ("cooling", "cooling", "compCool1,fan", "cool_stage_1", "matched"),
        ("cooling", "cooling", "compCool2,fan", "cool_stage_2", "matched"),
        ("idle", "idle", "", "idle", "matched"),
        ("heating", "heating", "heatPump,fan", "heat_pump_stage_1", "matched"),
        ("heating", "heating", "heatPump2,fan", "heat_pump_stage_2", "matched"),
        ("heating", "cooling", "compCool1,fan", "cool_stage_1", "disagreement"),
        ("idle", "fan", "fan", "fan", "disagreement"),
        ("fan", "fan", "fan", "fan", "matched"),
        ("cooling", "cooling", "compCool1,auxHeat1", "multiple", "ambiguous"),
        ("cooling", "cooling", "compCool1,privateToken", "multiple", "ambiguous"),
        ("cooling", "cooling", "privateToken", "unknown", "ambiguous"),
        ("cooling", "cooling", None, None, "unavailable"),
    ],
)
def test_detail_never_contradicts_selected_action(
    local: str, cloud: str, equipment: str | None, reported: str | None, status: str
) -> None:
    snapshot = build_snapshot(report(local), report(cloud, equipment))
    assert snapshot.hvac_action == local
    assert snapshot.equipment_stage == (reported if status == "matched" else local)
    assert snapshot.equipment_detail_status == status
    assert snapshot.reported_equipment_stage == reported
    assert snapshot.equipment_reported_at == (
        "2026-01-01T12:00:00+00:00" if equipment is not None else None
    )
    if status == "disagreement":
        assert "equipment_action_disagreement" in degradation_advisories(snapshot)


def test_every_enum_option_has_a_translation() -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "custom_components/ecobee_unified/translations/en.json"
    )
    translations = json.loads(path.read_text(encoding="utf-8"))
    states = translations["entity"]["sensor"]["equipment_stage"]["state"]
    assert set(EQUIPMENT_STAGE_OPTIONS) == set(states)
    assert all(states.values())


def test_cloud_preference_changes_reads_and_keeps_writer_envelope() -> None:
    local, cloud = report("idle"), report("cooling", "compCool1,fan", 23.0)
    baseline = build_snapshot(local, cloud)
    selected = build_snapshot(
        local,
        cloud,
        read_policies={
            "hvac_action": "ecobee_first",
            "current_temperature": "ecobee_first",
        },
    )
    assert selected.hvac_action == "cooling"
    assert selected.equipment_stage == "cool_stage_1"
    assert selected.current_temperature == 23.0
    assert selected.provenance["hvac_action"] == "ecobee"
    assert selected.homekit_writable == baseline.homekit_writable
    assert selected.supported_features == baseline.supported_features
    assert selected.confirmation_values == baseline.confirmation_values


@pytest.mark.parametrize(
    "health",
    [
        SourceHealth.STALE,
        SourceHealth.UNKNOWN,
        SourceHealth.UNAVAILABLE,
        SourceHealth.MISSING,
    ],
)
def test_missing_cloud_detail_is_coarse_and_policy_controls_fallback(
    health: SourceHealth,
) -> None:
    local = report("cooling")
    cloud = replace(report("cooling", "compCool2"), health=health)
    fallback = build_snapshot(
        local, cloud, read_policies={"hvac_action": "ecobee_first"}
    )
    assert fallback.hvac_action == fallback.equipment_stage == "cooling"
    assert fallback.reported_equipment_stage is None
    assert fallback.equipment_detail_status == "unavailable"
    strict = build_snapshot(local, cloud, read_policies={"hvac_action": "ecobee_only"})
    assert strict.hvac_action is None
    assert strict.equipment_stage is None
    assert strict.homekit_writable


@pytest.mark.parametrize("field", READ_POLICY_FIELDS)
@pytest.mark.parametrize(
    "policy", ["homekit_first", "ecobee_first", "ecobee_only", "homekit_only"]
)
def test_each_read_policy_reports_only_homekit_first_fallback(
    field: str, policy: str
) -> None:
    missing = RawSource(None)
    cloud = report("cooling", "compCool1")
    policies = dict.fromkeys(READ_POLICY_FIELDS, "homekit_only")
    policies[field] = policy
    snapshot = build_snapshot(missing, cloud, read_policies=policies)
    if policy == "homekit_only":
        assert getattr(snapshot, field) is None
        assert field not in snapshot.provenance
    else:
        assert getattr(snapshot, field) is not None
        assert snapshot.provenance[field] == "ecobee"
    assert ("homekit_read_fallback" in snapshot.degradation) == (
        policy == "homekit_first"
    )
    assert not snapshot.homekit_writable
    assert snapshot.ecobee_writable


@pytest.mark.parametrize("selection", ["explicit_split", "partial_fallback"])
def test_conflicting_target_range_preserves_owners_and_recovers(
    selection: str,
) -> None:
    local = report("idle")
    cloud = report("idle")
    local_attributes = dict(local.attributes) | {
        "target_temp_low": 24.0,
        "target_temp_high": 26.0,
    }
    cloud = replace(
        cloud,
        attributes=dict(cloud.attributes)
        | {"target_temp_low": 18.0, "target_temp_high": 20.0},
    )
    policies = {}
    if selection == "explicit_split":
        policies["target_temperature_high"] = "ecobee_only"
    else:
        local_attributes.pop("target_temp_high")
    local = replace(local, attributes=local_attributes)
    baseline = build_snapshot(local, cloud)
    conflict = build_snapshot(local, cloud, read_policies=policies)

    assert conflict.target_temperature_low is None
    assert conflict.target_temperature_high is None
    assert "target_temperature_range_conflict" in degradation_problem_reasons(conflict)
    assert conflict.provenance["target_temperature_low"] == "homekit"
    assert conflict.provenance["target_temperature_high"] == "ecobee"
    assert ("homekit_read_fallback" in conflict.degradation) == (
        selection == "partial_fallback"
    )
    assert conflict.available
    assert conflict.current_temperature == baseline.current_temperature
    assert conflict.target_temperature == baseline.target_temperature
    assert conflict.homekit_writable == baseline.homekit_writable
    assert conflict.supported_features == baseline.supported_features
    assert conflict.confirmation_values == baseline.confirmation_values
    assert conflict.confirmation_values["target_temperature_low"] == 18.0
    assert conflict.confirmation_values["target_temperature_high"] == 20.0

    cloud = replace(
        cloud, attributes=dict(cloud.attributes) | {"target_temp_high": 27.0}
    )
    recovered = build_snapshot(local, cloud, read_policies=policies)
    assert recovered.target_temperature_low == 24.0
    assert recovered.target_temperature_high == 27.0
    assert "target_temperature_range_conflict" not in recovered.degradation
    assert recovered.provenance["target_temperature_low"] == "homekit"
    assert recovered.provenance["target_temperature_high"] == "ecobee"
