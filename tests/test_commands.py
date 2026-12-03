"""Revision-guarded confirmation tests."""

from __future__ import annotations

import unittest

from custom_components.ecobee_unified.commands import CommandTracker
from custom_components.ecobee_unified.models import (
    CommandStatus,
    RawSource,
    SourceHealth,
    build_snapshot,
)


class CommandTrackerTests(unittest.TestCase):
    def test_writer_acceptance_requires_latest_matching_observation(self) -> None:
        for reports, status_after_acceptance in (
            ((), CommandStatus.PENDING),
            ((21.0,), CommandStatus.CONFIRMED),
            ((21.0, 20.0), CommandStatus.PENDING),
        ):
            with self.subTest(reports=reports):
                tracker = CommandTracker(lambda: 10.0)
                revision = tracker.begin(
                    "mapping_a", "set_temperature", {"target_temperature": 21.0}
                )
                for reported in reports:
                    self.assertFalse(
                        tracker.observe("mapping_a", revision, _snapshot(reported))
                    )
                    self.assertEqual(
                        CommandStatus.PENDING, tracker.summary("mapping_a").status
                    )
                self.assertTrue(tracker.accept_write("mapping_a", revision))
                self.assertEqual(
                    status_after_acceptance, tracker.summary("mapping_a").status
                )
                if status_after_acceptance is CommandStatus.PENDING:
                    self.assertTrue(
                        tracker.observe("mapping_a", revision, _snapshot(21.0))
                    )
                    self.assertEqual(
                        CommandStatus.CONFIRMED, tracker.summary("mapping_a").status
                    )

    def test_late_observation_cannot_mutate_newer_revision(self) -> None:
        now = [100.0]
        tracker = CommandTracker(lambda: now[0])
        old_revision = tracker.begin(
            "mapping_a", "set_temperature", {"target_temperature": 21.0}
        )
        new_revision = tracker.begin(
            "mapping_a", "set_temperature", {"target_temperature": 23.0}
        )
        old_snapshot = _snapshot(21.0)
        new_snapshot = _snapshot(23.0)

        self.assertFalse(tracker.observe("mapping_a", old_revision, old_snapshot))
        self.assertEqual(CommandStatus.PENDING, tracker.summary("mapping_a").status)
        self.assertFalse(tracker.accept_write("mapping_a", old_revision))
        self.assertTrue(tracker.accept_write("mapping_a", new_revision))
        self.assertFalse(tracker.observe("mapping_a", old_revision, new_snapshot))
        self.assertEqual(CommandStatus.PENDING, tracker.summary("mapping_a").status)
        self.assertTrue(tracker.observe("mapping_a", new_revision, new_snapshot))
        self.assertEqual(CommandStatus.CONFIRMED, tracker.summary("mapping_a").status)

    def test_settled_command_ignores_later_observation_and_acceptance(self) -> None:
        for settle in ("fail", "unconfirm"):
            with self.subTest(settle=settle):
                tracker = CommandTracker(lambda: 10.0)
                revision = tracker.begin(
                    "mapping_a", "set_temperature", {"target_temperature": 21.0}
                )
                self.assertTrue(tracker.accept_write("mapping_a", revision))
                self.assertTrue(getattr(tracker, settle)("mapping_a", revision))
                settled = tracker.summary("mapping_a").status

                self.assertFalse(tracker.accept_write("mapping_a", revision))
                self.assertFalse(
                    tracker.observe("mapping_a", revision, _snapshot(21.0))
                )
                self.assertEqual(settled, tracker.summary("mapping_a").status)

    def test_stale_status_updates_are_revision_guarded(self) -> None:
        tracker = CommandTracker(lambda: 10.0)
        old_revision = tracker.begin("mapping_a", "delete_vacation", {})
        new_revision = tracker.begin(
            "mapping_a", "set_temperature", {"target_temperature": 23.0}
        )
        self.assertFalse(tracker.unconfirm("mapping_a", old_revision))
        self.assertFalse(tracker.fail("mapping_a", old_revision))
        self.assertFalse(tracker.submit("mapping_a", old_revision))
        self.assertEqual(new_revision, tracker.pending_revision("mapping_a"))
        self.assertEqual(CommandStatus.PENDING, tracker.summary("mapping_a").status)
        self.assertTrue(tracker.unconfirm("mapping_a", new_revision))
        self.assertIsNone(tracker.pending_revision("mapping_a"))
        self.assertEqual(CommandStatus.UNCONFIRMED, tracker.summary("mapping_a").status)

    def test_unobservable_action_is_submitted_without_false_confirmation(self) -> None:
        tracker = CommandTracker(lambda: 10.0)
        revision = tracker.begin("mapping_a", "create_vacation", {})

        self.assertTrue(tracker.submit("mapping_a", revision))
        self.assertIsNone(tracker.pending_revision("mapping_a"))
        self.assertEqual(CommandStatus.SUBMITTED, tracker.summary("mapping_a").status)
        self.assertFalse(tracker.observe("mapping_a", revision, _snapshot(21.0)))
        self.assertFalse(tracker.unconfirm("mapping_a", revision))

    def test_confirmation_uses_ecobee_observation_not_homekit_projection(self) -> None:
        tracker = CommandTracker(lambda: 10.0)
        revision = tracker.begin(
            "mapping_a", "set_temperature", {"target_temperature": 23.0}
        )
        snapshot = build_snapshot(
            RawSource(
                "heat",
                {"current_temperature": 20.0, "temperature": 23.0},
                health=SourceHealth.HEALTHY,
            ),
            RawSource(
                "heat",
                {"current_temperature": 20.0, "temperature": 21.0},
                health=SourceHealth.HEALTHY,
            ),
        )
        self.assertEqual(23.0, snapshot.target_temperature)
        self.assertTrue(tracker.accept_write("mapping_a", revision))
        self.assertFalse(tracker.observe("mapping_a", revision, snapshot))
        self.assertEqual(CommandStatus.PENDING, tracker.summary("mapping_a").status)


def _snapshot(target: float):
    return build_snapshot(
        RawSource(
            "heat",
            {"current_temperature": 20.0, "temperature": target},
            health=SourceHealth.HEALTHY,
        ),
        RawSource(
            "heat",
            {"current_temperature": 20.0, "temperature": target},
            health=SourceHealth.HEALTHY,
        ),
    )


if __name__ == "__main__":
    unittest.main()
