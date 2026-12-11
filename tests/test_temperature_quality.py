"""Source identity and numeric evidence required for precise-source recovery."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from custom_components.ecobee_unified.temperature_quality import (
    PreciseTemperatureGuard,
    SourceIdentity,
    TemperatureObservation,
)

IDENTITY = ("climate_registry_id", "device_id", "sensor_registry_id", "device_id")
START = datetime(2026, 9, 28, 23, 49, tzinfo=UTC)


def observe(
    guard: PreciseTemperatureGuard,
    identity: SourceIdentity | None,
    observation: TemperatureObservation | None,
    agrees: bool | None,
    *,
    settled: bool | TemperatureObservation = False,
) -> bool:
    return guard.observe(
        identity,
        observation,
        agrees,
        precise_changed_at=None,
        precise_usable=observation is not None,
        now=START,
        settled=settled,
    ).recovery_pending


def eligibility(
    guard: PreciseTemperatureGuard,
    identity: SourceIdentity | None,
    changed_at: datetime | None,
) -> datetime | None:
    return guard.observe(
        identity,
        None,
        None,
        precise_changed_at=changed_at,
        precise_usable=True,
        now=START,
    ).silence_at


class TemperatureRecoveryTests(unittest.TestCase):
    def test_refresh_time_cannot_confirm_a_pending_mismatch(self) -> None:
        guard = PreciseTemperatureGuard()
        observation = TemperatureObservation(IDENTITY, 23.7)
        self.assertFalse(observe(guard, IDENTITY, observation, False))
        verdict = guard.observe(
            IDENTITY,
            observation,
            False,
            precise_changed_at=None,
            precise_usable=True,
            now=START + timedelta(hours=1),
        )
        self.assertFalse(verdict.recovery_pending)
        self.assertIs(observation, guard.candidate)
        self.assertTrue(
            observe(guard, IDENTITY, observation, False, settled=observation)
        )

    def test_confirmed_frozen_value_requires_changed_agreeing_reading(self) -> None:
        recovery = PreciseTemperatureGuard()
        original = TemperatureObservation(IDENTITY, 23.7)
        self.assertFalse(observe(recovery, IDENTITY, original, False))
        self.assertTrue(observe(recovery, IDENTITY, original, False, settled=True))
        self.assertTrue(observe(recovery, IDENTITY, original, True))
        changed = TemperatureObservation(IDENTITY, 23.6)
        self.assertFalse(observe(recovery, IDENTITY, changed, True))

    def test_availability_or_unknown_comparison_does_not_erase_evidence(self) -> None:
        recovery = PreciseTemperatureGuard()
        original = TemperatureObservation(IDENTITY, 23.7)
        observe(recovery, IDENTITY, original, False, settled=True)
        self.assertTrue(observe(recovery, IDENTITY, None, None))
        self.assertTrue(observe(recovery, None, None, None))
        self.assertTrue(observe(recovery, IDENTITY, original, True))

    def test_conversion_noise_does_not_manufacture_recovery(self) -> None:
        recovery = PreciseTemperatureGuard()
        original = TemperatureObservation(IDENTITY, 23.7)
        observe(recovery, IDENTITY, original, False, settled=True)
        converted = TemperatureObservation(IDENTITY, (74.66 - 32) * 5 / 9)
        self.assertTrue(observe(recovery, IDENTITY, converted, True))

    def test_new_confirmed_divergent_value_replaces_rejected_evidence(self) -> None:
        recovery = PreciseTemperatureGuard()
        observe(
            recovery,
            IDENTITY,
            TemperatureObservation(IDENTITY, 23.7),
            False,
            settled=True,
        )
        changed = TemperatureObservation(IDENTITY, 23.6)
        self.assertTrue(observe(recovery, IDENTITY, changed, False, settled=True))
        self.assertTrue(observe(recovery, IDENTITY, changed, True))

    def test_real_source_replacement_discards_previous_source_evidence(self) -> None:
        recovery = PreciseTemperatureGuard()
        original = TemperatureObservation(IDENTITY, 23.7)
        observe(recovery, IDENTITY, original, False, settled=True)
        self.assertTrue(observe(recovery, IDENTITY, original, True))
        replacement_identity = (*IDENTITY[:2], "replacement_registry_id", "device_id")
        replacement = TemperatureObservation(replacement_identity, 23.7)
        self.assertFalse(observe(recovery, replacement_identity, replacement, True))


class TemperatureSilenceTests(unittest.TestCase):
    def test_two_unanswered_climate_changes_establish_silence_eligibility(self) -> None:
        silence = PreciseTemperatureGuard()
        first = START + timedelta(minutes=5)
        # The precise report of this pair arrives just before the climate write.
        precise = first - timedelta(milliseconds=5)
        silence.climate_changed(IDENTITY, first, None)
        self.assertIsNone(eligibility(silence, IDENTITY, precise))
        silence.climate_changed(IDENTITY, START + timedelta(minutes=20), None)
        self.assertEqual(
            first + timedelta(seconds=60), eligibility(silence, IDENTITY, precise)
        )

    def test_precise_answer_preserves_only_unanswered_pending_evidence(self) -> None:
        silence = PreciseTemperatureGuard()
        first = START + timedelta(minutes=5)
        for seconds in (0, 30, 45):
            silence.climate_changed(IDENTITY, first + timedelta(seconds=seconds), None)
        answer = first + timedelta(seconds=15)
        self.assertIsNone(eligibility(silence, IDENTITY, answer))
        for seconds in (50, 59, 70):
            silence.climate_changed(IDENTITY, first + timedelta(seconds=seconds), None)
        self.assertEqual(
            first + timedelta(seconds=90),
            eligibility(silence, IDENTITY, answer),
        )
        answered = first + timedelta(seconds=91)
        self.assertIsNone(eligibility(silence, IDENTITY, answered))
        silence.climate_changed(IDENTITY, first + timedelta(minutes=2), None)
        self.assertIsNone(eligibility(silence, IDENTITY, answered))

    def test_source_replacement_and_reset_require_fresh_evidence(self) -> None:
        silence = PreciseTemperatureGuard()
        silence.climate_changed(IDENTITY, START + timedelta(minutes=5), None)
        silence.climate_changed(IDENTITY, START + timedelta(minutes=20), None)
        replacement = (*IDENTITY[:2], "replacement_registry_id", "device_id")
        self.assertIsNone(eligibility(silence, replacement, START))
        first = START + timedelta(minutes=25)
        silence.climate_changed(replacement, first, None)
        self.assertIsNone(eligibility(silence, replacement, START))
        silence.climate_changed(replacement, START + timedelta(minutes=30), None)
        self.assertEqual(
            first + timedelta(seconds=60), eligibility(silence, replacement, START)
        )
        silence.reset_silence()
        self.assertIsNone(eligibility(silence, replacement, START))

    def test_unresolved_association_records_nothing(self) -> None:
        silence = PreciseTemperatureGuard()
        silence.climate_changed(None, START + timedelta(minutes=5), None)
        silence.climate_changed(None, START + timedelta(minutes=20), None)
        self.assertIsNone(eligibility(silence, None, START))
        self.assertIsNone(eligibility(silence, IDENTITY, START))
