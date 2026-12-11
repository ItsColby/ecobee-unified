"""Evidence-based recovery for an explicitly selected precise temperature."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isclose

from .models import FLOAT_COMPARISON_EPSILON

SourceIdentity = tuple[str, str, str, str]

# See docs/architecture.md for the paired-change silence criteria and rationale.
SILENT_CLIMATE_CHANGES = 2
SILENT_MINIMUM_SECONDS = 60


@dataclass(frozen=True, slots=True)
class TemperatureObservation:
    """One real source association and its temperature in canonical Celsius."""

    identity: SourceIdentity
    celsius: float

    def matches(self, other: TemperatureObservation) -> bool:
        """Ignore only floating-point conversion noise, never source replacement."""

        return self.identity == other.identity and isclose(
            self.celsius, other.celsius, rel_tol=0.0, abs_tol=FLOAT_COMPARISON_EPSILON
        )


@dataclass(frozen=True, slots=True)
class TemperatureVerdict:
    """The precise source's current eligibility and next silence boundary."""

    usable: bool
    recovery_pending: bool
    silent: bool
    silence_at: datetime | None


class PreciseTemperatureGuard:
    """Keep mapping-local evidence without reading sources or scheduling work."""

    def __init__(self) -> None:
        self._identity: SourceIdentity | None = None
        self._rejected: TemperatureObservation | None = None
        self._changes: list[datetime] = []
        self.candidate: TemperatureObservation | None = None

    def _update_identity(self, identity: SourceIdentity | None) -> None:
        if identity is not None and identity != self._identity:
            self._identity = identity
            self._rejected = None
            self._changes.clear()
            self.cancel_candidate()

    def _answer_changes(self, precise_changed_at: datetime | None) -> None:
        if precise_changed_at is not None:
            self._changes = [
                change for change in self._changes if change > precise_changed_at
            ]

    def climate_changed(
        self,
        identity: SourceIdentity | None,
        changed_at: datetime,
        precise_changed_at: datetime | None,
    ) -> None:
        """Record a rounded change after pruning any answered changes."""

        self._update_identity(identity)
        if identity is None:
            self._changes.clear()
            return
        self._answer_changes(precise_changed_at)
        if len(self._changes) < SILENT_CLIMATE_CHANGES:
            self._changes.append(changed_at)

    def cancel_candidate(self) -> None:
        self.candidate = None

    def reset_silence(self) -> None:
        """Require fresh silence evidence after a successful reload."""

        self._changes.clear()

    def observe(
        self,
        identity: SourceIdentity | None,
        observation: TemperatureObservation | None,
        agrees: bool | None,
        *,
        precise_changed_at: datetime | None,
        precise_usable: bool,
        now: datetime,
        pair_pending: bool = False,
        settled: bool | TemperatureObservation = False,
    ) -> TemperatureVerdict:
        """Project the observation, confirming disagreements only on timer fire."""

        self._update_identity(identity)
        silence_at = None
        if identity is not None and precise_usable:
            self._answer_changes(precise_changed_at)
            if len(self._changes) == SILENT_CLIMATE_CHANGES:
                silence_at = self._changes[0] + timedelta(
                    seconds=SILENT_MINIMUM_SECONDS
                )
        if silence_at is not None and now >= silence_at:
            self.cancel_candidate()
            return TemperatureVerdict(False, False, True, None)

        if observation is None or agrees is not False:
            self.cancel_candidate()
            if (
                observation is not None
                and agrees is True
                and self._rejected is not None
                and not observation.matches(self._rejected)
            ):
                self._rejected = None
        else:
            self._observe_disagreement(observation, pair_pending, settled)
        recovery_pending = self._rejected is not None
        return TemperatureVerdict(
            agrees is True and not recovery_pending, recovery_pending, False, silence_at
        )

    def _observe_disagreement(
        self,
        observation: TemperatureObservation,
        pair_pending: bool,
        settled: bool | TemperatureObservation,
    ) -> None:
        if settled is True or (
            isinstance(settled, TemperatureObservation) and observation.matches(settled)
        ):
            self._rejected = observation
        if pair_pending or (
            self._rejected is not None and observation.matches(self._rejected)
        ):
            self.cancel_candidate()
        elif self.candidate is None or not observation.matches(self.candidate):
            self.candidate = observation
