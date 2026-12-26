from __future__ import annotations

import logging
from dataclasses import FrozenInstanceError, dataclass, replace
from hashlib import sha256
from math import inf, nan
from threading import Event, Thread
from typing import Any

import pytest

from common.control_trace import AmbientSource, AmbientUncertainty
from common.controller_model_state import ControllerModelStore
from common.learning_trajectory import (
    FrameDeliveryCertainty,
    LearningTrajectoryFrame,
    LearningTrajectorySegment,
    TrajectoryBreakReason,
)
from common.persistence.learning_trajectory import LearningTrajectoryRepository, SegmentCursor
from controller.model_learning.contracts import FrameObservation
from controller.runtime.actuation_delivery import DeliveredActuationIntegral
from controller.runtime.learning_trajectory import (
    LearningTrajectoryRuntime,
    ModeEntered,
    ModeExited,
    ThermalSample,
    TrajectoryBoundary,
    TrajectoryStatus,
)
from controller.runtime.model_persistence import (
    ModelPersistenceWorker,
    TrajectoryAppendBatch,
    TrajectoryPersistenceGap,
)
from controller.runtime.modes.hold_learning import HoldLearningRuntime
from controller.runtime.passive_learning import PassiveLearning

_FRAME_MS = 20_000
# ControlMode sleeps for 50 ms between normal samples; timestamps are persisted at
# millisecond precision, so one interval plus one quantization millisecond is valid.
_SAMPLE_AGE_LIMIT_MS = 51
_WALL_OFFSET_MS = 1_700_000_000_000


def _digest(label: str) -> str:
    return sha256(label.encode("utf-8")).hexdigest()


class _SegmentIds:
    def __init__(self, start: int = 1) -> None:
        self.next_value = start

    def __call__(self) -> str:
        value = f"segment-{self.next_value}"
        self.next_value += 1
        return value


class _Journal:
    """Deterministic observation-only journal double; it has no actuator API."""

    def __init__(self) -> None:
        self.integrals: dict[tuple[int, int], DeliveredActuationIntegral] = {}
        self.calls: list[tuple[int, int]] = []

    def set_exact(
        self,
        start_ms: int,
        end_ms: int,
        *,
        auger_on_s: float = 0.0,
        fan_on_s: float | None = None,
        fan_duty_integral_s: float | None = None,
    ) -> None:
        duration_s = (end_ms - start_ms) / 1_000
        fan_on = duration_s if fan_on_s is None else fan_on_s
        fan_integral = fan_on if fan_duty_integral_s is None else fan_duty_integral_s
        self.integrals[(start_ms, end_ms)] = DeliveredActuationIntegral(
            monotonic_start_ms=start_ms,
            monotonic_end_ms=end_ms,
            auger_on_seconds=auger_on_s,
            fan_on_seconds=fan_on,
            fan_duty_integral_seconds=fan_integral,
            auger_start_active=False,
            auger_end_active=False,
            fan_start_active=fan_on > 0.0,
            fan_end_active=fan_on > 0.0,
            pwm_start=0.0 if fan_on == 0.0 else fan_integral / fan_on,
            pwm_end=0.0 if fan_on == 0.0 else fan_integral / fan_on,
            auger_certainty=FrameDeliveryCertainty.EXACT,
            fan_certainty=FrameDeliveryCertainty.EXACT,
            unknown_reasons=(),
        )

    def set_unknown(self, start_ms: int, end_ms: int, reason: str) -> None:
        self.set_exact(start_ms, end_ms)
        exact = self.integrals[(start_ms, end_ms)]
        self.integrals[(start_ms, end_ms)] = DeliveredActuationIntegral(
            monotonic_start_ms=exact.monotonic_start_ms,
            monotonic_end_ms=exact.monotonic_end_ms,
            auger_on_seconds=exact.auger_on_seconds,
            fan_on_seconds=exact.fan_on_seconds,
            fan_duty_integral_seconds=exact.fan_duty_integral_seconds,
            auger_start_active=exact.auger_start_active,
            auger_end_active=exact.auger_end_active,
            fan_start_active=exact.fan_start_active,
            fan_end_active=exact.fan_end_active,
            pwm_start=exact.pwm_start,
            pwm_end=exact.pwm_end,
            auger_certainty=FrameDeliveryCertainty.UNKNOWN,
            fan_certainty=exact.fan_certainty,
            unknown_reasons=(reason,),
        )

    def integrate(self, start_ms: int, end_ms: int) -> DeliveredActuationIntegral:
        self.calls.append((start_ms, end_ms))
        integral = self.integrals.get((start_ms, end_ms))
        if integral is None:
            self.set_exact(start_ms, end_ms)
            integral = self.integrals[(start_ms, end_ms)]
        return integral


@dataclass(slots=True)
class _Receipt:
    accepted: bool
    durable: bool
    cursor: SegmentCursor | None
    error: str | None = None
    gap: TrajectoryPersistenceGap | None = None
    segments: tuple[LearningTrajectorySegment, ...] = ()

    def complete(
        self,
        *,
        durable: bool,
        error: str | None = None,
    ) -> None:
        self.completed = True
        self.durable = durable
        self.error = error

    completed: bool = True

    def wait(self, timeout: float | None = None) -> bool:
        del timeout
        return self.durable


class _Persistence:
    """Immediate deterministic worker double with real append-batch boundaries."""

    def __init__(self) -> None:
        self.batches: list[TrajectoryAppendBatch] = []
        self.reject_next: str | None = None
        self.barrier_calls: list[float] = []
        self.close_calls: list[float] = []
        self.delay_next = False
        self.pending_receipts: list[_Receipt] = []
        self.delay_quarantine = False
        self.pending_quarantine_receipts: list[_Receipt] = []
        self.quarantine_rejections: list[str] = []
        self.quarantine_barrier_completion: tuple[bool, str | None] | None = None
        self.barrier_completion: tuple[bool, str | None] | None = None
        self.close_result = True
        self.close_error: BaseException | None = None
        self.revision = 0
        self.readback_segments = False
        self.quarantined_segment_ids: list[str] = []

    def submit_trajectory_batch(self, batch: TrajectoryAppendBatch) -> _Receipt:
        assert isinstance(batch, TrajectoryAppendBatch)
        self.batches.append(batch)
        if self.reject_next is not None:
            error = self.reject_next
            self.reject_next = None
            return _Receipt(
                accepted=False,
                durable=False,
                cursor=None,
                error=error,
                gap=TrajectoryPersistenceGap(reason=error),
            )

        self.revision += 1
        segments: tuple[LearningTrajectorySegment, ...] = ()
        cursor = batch.cursor
        if batch.begin_segment is not None:
            segment = batch.begin_segment
            cursor = SegmentCursor(
                segment_id=segment.segment_id,
                next_ordinal=len(segment.pre_roll_frames) + len(segment.scored_hold_frames),
                chain_digest=_digest(f"{segment.segment_id}:{self.revision}"),
                corpus_revision=self.revision,
            )
            segments = (segment,)
        elif batch.next_segment is not None:
            segment = batch.next_segment
            cursor = SegmentCursor(
                segment_id=segment.segment_id,
                next_ordinal=len(segment.pre_roll_frames) + len(segment.scored_hold_frames),
                chain_digest=_digest(f"{segment.segment_id}:{self.revision}"),
                corpus_revision=self.revision,
            )
            segments = (segment,)
        elif cursor is not None and (batch.pre_roll or batch.scored):
            cursor = SegmentCursor(
                segment_id=cursor.segment_id,
                next_ordinal=cursor.next_ordinal + len(batch.pre_roll) + len(batch.scored),
                chain_digest=_digest(f"{cursor.segment_id}:{self.revision}"),
                corpus_revision=self.revision,
            )
        receipt = _Receipt(
            accepted=True,
            durable=not self.delay_next,
            cursor=cursor,
            completed=not self.delay_next,
            segments=segments if self.readback_segments else (),
        )
        if self.delay_next:
            self.delay_next = False
            self.pending_receipts.append(receipt)
        return receipt

    def submit_trajectory_quarantine(self, segment_id: str) -> _Receipt:
        self.quarantined_segment_ids.append(segment_id)
        if self.quarantine_rejections:
            return _Receipt(
                accepted=False,
                durable=False,
                cursor=None,
                error=self.quarantine_rejections.pop(0),
            )
        receipt = _Receipt(
            accepted=True,
            durable=not self.delay_quarantine,
            cursor=None,
            completed=not self.delay_quarantine,
        )
        if self.delay_quarantine:
            self.delay_quarantine = False
            self.pending_quarantine_receipts.append(receipt)
        return receipt

    def barrier(self, timeout: float = 2.0) -> bool:
        self.barrier_calls.append(timeout)
        if self.pending_receipts and self.barrier_completion is not None:
            durable, error = self.barrier_completion
            self.barrier_completion = None
            self.complete_next(durable=durable, error=error)
        for receipt in self.pending_quarantine_receipts:
            completion = self.quarantine_barrier_completion
            if completion is None:
                receipt.complete(durable=True)
            else:
                durable, error = completion
                receipt.complete(durable=durable, error=error)
                self.quarantine_barrier_completion = None
        self.pending_quarantine_receipts.clear()
        return True

    def close(self, timeout: float = 2.0) -> bool:
        self.close_calls.append(timeout)
        if self.close_error is not None:
            raise self.close_error
        return self.close_result

    def complete_next(
        self,
        *,
        durable: bool = True,
        error: str | None = None,
    ) -> None:
        self.pending_receipts.pop(0).complete(durable=durable, error=error)


def _entered(
    mode: str,
    *,
    at_ms: int = 0,
    cook_id: str = "cook-1",
    persisted_mode: str | None = None,
    recipe_step_id: str | None = None,
    units: str = "C",
    settings_revision: int = 7,
) -> ModeEntered:
    return ModeEntered(
        effective_mode=mode,
        persisted_mode=mode if persisted_mode is None else persisted_mode,
        monotonic_ms=at_ms,
        wall_ms=_WALL_OFFSET_MS + at_ms,
        cook_id=cook_id,
        trajectory_session_id="trajectory-session",
        trace_session_id=f"trace-{cook_id}",
        recipe_step_id=recipe_step_id,
        units=units,
        settings_revision=settings_revision,
        collection_provenance={"origin": "passive-online", "role_generation": 4},
        configuration_provenance={"controller": "MPC", "revision": settings_revision},
        cadence_digest=_digest("cadence-20-seconds-v1"),
        model_structure_digest=_digest("grey-one-zone-erlang-v1"),
        held_physics_digest=_digest("held-grey-physics-v1"),
        delay_input_mapping_digest=_digest("normalized-combustion-load-v1"),
        actuation_mapping_digest=_digest("framed-pulse-v1"),
        scored_fan_regime_digest=_digest("fan-regime-v1"),
        ambient_semantics_digest=_digest("ambient-configured-v1"),
        source_trace_digest=_digest(f"source-{cook_id}"),
        source_schema_version=7,
        source_row_digest=_digest(f"rows-{cook_id}"),
        build_provenance={"builder": "trajectory-runtime", "revision": 1},
    )


def _exited(
    mode: str,
    next_mode: str,
    at_ms: int,
    *,
    reason: TrajectoryBreakReason | None = None,
) -> ModeExited:
    return ModeExited(
        effective_mode=mode,
        next_effective_mode=next_mode,
        monotonic_ms=at_ms,
        wall_ms=_WALL_OFFSET_MS + at_ms,
        reason=reason,
    )


def _sample(
    at_ms: int,
    temperature: float | None = 110.0,
    *,
    units: str = "C",
    valid: bool = True,
    ambient: float = 25.0,
    settings_revision: int = 7,
    wall_skew_ms: int = 0,
    recipe_step_id: str | None = None,
) -> ThermalSample:
    return ThermalSample(
        monotonic_ms=at_ms,
        wall_ms=_WALL_OFFSET_MS + at_ms + wall_skew_ms,
        chamber_temperature=temperature,
        units=units,
        probe_valid=valid,
        probe_source="grill-probe-1" if valid else None,
        ambient_temperature=ambient,
        ambient_source="configured",
        ambient_uncertainty=1.5,
        settings_revision=settings_revision,
        recipe_step_id=recipe_step_id,
    )


def _boundary(
    reason: TrajectoryBreakReason,
    at_ms: int,
    detail: str | None = None,
    *,
    replacement_mode: ModeEntered | None = None,
) -> TrajectoryBoundary:
    return TrajectoryBoundary(
        reason=reason,
        monotonic_ms=at_ms,
        wall_ms=_WALL_OFFSET_MS + at_ms,
        detail=detail or reason.value,
        replacement_mode=replacement_mode,
    )


def _hold_frame(
    sequence: int,
    *,
    start_ms: int = 0,
    temp_c: float = 110.0,
    delivered_on_s: float = 5.0,
) -> FrameObservation:
    end_ms = start_ms + _FRAME_MS
    return FrameObservation(
        frame_start_s=start_ms / 1_000,
        frame_end_s=end_ms / 1_000,
        wall_start_ms=_WALL_OFFSET_MS + start_ms,
        wall_end_ms=_WALL_OFFSET_MS + end_ms,
        temp_c=temp_c,
        setpoint_c=120.0,
        ambient_c=25.0,
        requested_q=0.25,
        realized_q=delivered_on_s / 20.0,
        requested_auger_duty=0.25,
        delivered_on_s=delivered_on_s,
        requested_fan_duty=0.5,
        actual_fan_duty=0.5,
        result_revision=sequence,
        output_source="mpc",
        lid_open=False,
        safety_inhibited=False,
        manual_override=False,
        stale=False,
        skipped=False,
        reset=False,
        continuous=True,
        role_generation=4,
        observation_sequence=sequence,
        probe_valid=True,
        probe_source="grill-probe-1",
        ambient_source=AmbientSource.CONFIGURED,
        ambient_uncertainty=AmbientUncertainty.UNMEASURED,
    )


class _BoundLearningTrajectoryRuntime(LearningTrajectoryRuntime):
    """Exercise persistence with the real UUID trace-binding prerequisite."""

    def mode_entered(self, event: ModeEntered) -> None:
        super().mode_entered(event)
        if event.effective_mode == "Smoke":
            assert self.bind_trace_session(
                "00000000-0000-4000-8000-000000000001",
                event.cook_id,
                lambda _segment: True,
            )


def _runtime(
    *,
    journal: _Journal | None = None,
    persistence: _Persistence | None = None,
    ids: _SegmentIds | None = None,
    bind_trace: bool = True,
) -> tuple[LearningTrajectoryRuntime, _Journal, _Persistence]:
    owned_journal = journal or _Journal()
    owned_persistence = persistence or _Persistence()
    runtime_class = _BoundLearningTrajectoryRuntime if bind_trace else LearningTrajectoryRuntime
    runtime = runtime_class(
        journal=owned_journal,
        persistence=owned_persistence,
        segment_id_factory=ids or _SegmentIds(),
        sample_age_limit_ms=_SAMPLE_AGE_LIMIT_MS,
    )
    return runtime, owned_journal, owned_persistence


def _segments(persistence: _Persistence) -> list[Any]:
    return [
        segment
        for batch in persistence.batches
        for segment in (batch.begin_segment, batch.next_segment)
        if segment is not None
    ]


def _pre_roll_frames(persistence: _Persistence) -> list[LearningTrajectoryFrame]:
    frames: list[LearningTrajectoryFrame] = []
    for batch in persistence.batches:
        if batch.begin_segment is not None:
            frames.extend(batch.begin_segment.pre_roll_frames)
        if batch.next_segment is not None:
            frames.extend(batch.next_segment.pre_roll_frames)
        frames.extend(batch.pre_roll)
    return frames


def _scored_frames(persistence: _Persistence) -> list[LearningTrajectoryFrame]:
    frames: list[LearningTrajectoryFrame] = []
    for batch in persistence.batches:
        if batch.begin_segment is not None:
            frames.extend(batch.begin_segment.scored_hold_frames)
        if batch.next_segment is not None:
            frames.extend(batch.next_segment.scored_hold_frames)
        frames.extend(batch.scored)
    return frames


def test_segment_trace_publication_waits_for_durable_readback_and_real_session() -> None:
    runtime, journal, persistence = _runtime(bind_trace=False)
    runtime.mode_entered(_entered("Smoke"))
    journal.set_exact(0, _FRAME_MS, auger_on_s=6.0)
    runtime.observe_temperature(_sample(_FRAME_MS, 110.0))
    runtime.mode_exited(
        ModeExited(
            effective_mode="Smoke",
            next_effective_mode="Hold",
            monotonic_ms=_FRAME_MS,
            wall_ms=_WALL_OFFSET_MS + _FRAME_MS,
        )
    )
    runtime.mode_entered(_entered("Hold", at_ms=_FRAME_MS))
    persistence.readback_segments = True
    persistence.delay_next = True
    published: list[LearningTrajectorySegment] = []
    session_id = "00000000-0000-4000-8000-000000000001"

    assert runtime.bind_trace_session(
        session_id,
        "cook-1",
        lambda segment: not published.append(segment),
    )
    assert published == []
    assert len(persistence.pending_receipts) == 1
    pending_segment = persistence.pending_receipts[0].segments[0]
    assert pending_segment.trace_session_ids == (session_id,)

    persistence.complete_next()
    runtime.status()

    assert published == [pending_segment]
    assert published[0].content_digest == pending_segment.content_digest


def test_trace_session_rotation_keeps_each_durable_segment_with_its_original_publisher() -> None:
    runtime, journal, persistence = _runtime(bind_trace=False)
    runtime.mode_entered(_entered("Smoke"))
    persistence.readback_segments = True
    old_session_id = "00000000-0000-4000-8000-000000000001"
    new_session_id = "00000000-0000-4000-8000-000000000002"
    old_published: list[LearningTrajectorySegment] = []
    new_published: list[LearningTrajectorySegment] = []
    assert runtime.bind_trace_session(
        old_session_id,
        "cook-1",
        lambda segment: not old_published.append(segment),
    )
    persistence.delay_next = True
    journal.set_exact(0, _FRAME_MS, auger_on_s=6.0)
    runtime.observe_temperature(_sample(_FRAME_MS, 110.0))
    old_segment = persistence.pending_receipts[0].segments[0]

    runtime.intervention(
        _boundary(
            TrajectoryBreakReason.COOK_ROTATED,
            _FRAME_MS,
            replacement_mode=_entered(
                "Smoke",
                at_ms=_FRAME_MS,
                cook_id="cook-2",
            ),
        )
    )
    assert runtime.bind_trace_session(
        new_session_id,
        "cook-2",
        lambda segment: not new_published.append(segment),
    )
    persistence.complete_next()
    runtime.status()

    assert old_published == [old_segment]
    assert old_published[0].trace_session_ids == (old_session_id,)
    assert new_published == []

    journal.set_exact(_FRAME_MS, 2 * _FRAME_MS, auger_on_s=7.0)
    runtime.observe_temperature(_sample(2 * _FRAME_MS, 111.0))

    assert new_published
    assert all(segment.trace_session_ids == (new_session_id,) for segment in new_published)


def test_trace_publication_failure_blocks_learning_and_quarantines_durable_segment() -> None:
    runtime, journal, persistence = _runtime(bind_trace=False)
    runtime.mode_entered(_entered("Smoke"))
    persistence.readback_segments = True
    failures: list[str] = []
    assert runtime.bind_trace_session(
        "00000000-0000-4000-8000-000000000001",
        "cook-1",
        lambda _segment: False,
        failure_handler=failures.append,
    )
    journal.set_exact(0, _FRAME_MS, auger_on_s=6.0)

    runtime.observe_temperature(_sample(_FRAME_MS, 110.0))

    status = runtime.status()
    assert status.enabled is False
    assert status.last_break_reason is TrajectoryBreakReason.RECORDER_GAP
    assert failures == ["trajectory-trace-publication-failed"]
    assert persistence.quarantined_segment_ids == ["segment-1"]


def test_barrier_fences_quarantine_submitted_after_delayed_publication_failure() -> None:
    runtime, journal, persistence = _runtime(bind_trace=False)
    runtime.mode_entered(_entered("Smoke"))
    persistence.readback_segments = True
    persistence.delay_next = True
    persistence.barrier_completion = (True, None)
    persistence.delay_quarantine = True
    assert runtime.bind_trace_session(
        "00000000-0000-4000-8000-000000000001",
        "cook-1",
        lambda _segment: False,
    )
    journal.set_exact(0, _FRAME_MS, auger_on_s=6.0)
    runtime.observe_temperature(_sample(_FRAME_MS, 110.0))

    assert runtime.barrier() is False

    assert persistence.quarantined_segment_ids == ["segment-1"]
    assert persistence.pending_quarantine_receipts == []
    assert persistence.barrier_calls == [2.0, 2.0]


def test_rejected_quarantine_is_retried_and_fenced() -> None:
    runtime, journal, persistence = _runtime(bind_trace=False)
    runtime.mode_entered(_entered("Smoke"))
    persistence.readback_segments = True
    persistence.quarantine_rejections.append("quarantine-queue-rejected")
    assert runtime.bind_trace_session(
        "00000000-0000-4000-8000-000000000001",
        "cook-1",
        lambda _segment: False,
    )
    journal.set_exact(0, _FRAME_MS, auger_on_s=6.0)

    runtime.observe_temperature(_sample(_FRAME_MS, 110.0))

    assert runtime.barrier() is False
    assert persistence.quarantined_segment_ids == ["segment-1", "segment-1"]
    assert persistence.pending_quarantine_receipts == []


def test_nondurable_quarantine_is_retried_and_fenced() -> None:
    runtime, journal, persistence = _runtime(bind_trace=False)
    runtime.mode_entered(_entered("Smoke"))
    persistence.readback_segments = True
    persistence.delay_quarantine = True
    persistence.quarantine_barrier_completion = (
        False,
        "quarantine-write-failed",
    )
    assert runtime.bind_trace_session(
        "00000000-0000-4000-8000-000000000001",
        "cook-1",
        lambda _segment: False,
    )
    journal.set_exact(0, _FRAME_MS, auger_on_s=6.0)

    runtime.observe_temperature(_sample(_FRAME_MS, 110.0))

    assert runtime.barrier() is False
    assert persistence.quarantined_segment_ids == ["segment-1", "segment-1"]
    assert persistence.pending_quarantine_receipts == []


def test_barrier_serializes_with_frame_submission() -> None:
    barrier_entered = Event()
    barrier_release = Event()

    class _BlockingPersistence(_Persistence):
        def barrier(self, timeout: float = 2.0) -> bool:
            barrier_entered.set()
            assert barrier_release.wait(timeout)
            return super().barrier(timeout)

    persistence = _BlockingPersistence()
    runtime, _journal, _persistence = _runtime(persistence=persistence)
    runtime.mode_entered(_entered("Smoke"))
    barrier_result: list[bool] = []
    mutation_finished = Event()

    barrier_thread = Thread(target=lambda: barrier_result.append(runtime.barrier()))
    mutation_thread = Thread(
        target=lambda: (
            runtime.observe_temperature(_sample(_FRAME_MS, 110.0)),
            mutation_finished.set(),
        )
    )
    barrier_thread.start()
    assert barrier_entered.wait(1.0)
    mutation_thread.start()
    try:
        assert not mutation_finished.wait(0.05)
    finally:
        barrier_release.set()
        barrier_thread.join(timeout=1.0)
        mutation_thread.join(timeout=1.0)

    assert not barrier_thread.is_alive()
    assert not mutation_thread.is_alive()
    assert barrier_result == [True]
    assert mutation_finished.is_set()


def _finalize_reasons(persistence: _Persistence) -> list[TrajectoryBreakReason]:
    return [
        reason
        for batch in persistence.batches
        for reason in (batch.finalize_reason, batch.break_reason)
        if reason is not None
    ]


def test_smoke_closes_exact_twenty_second_delivered_auger_and_fan_integrals() -> None:
    runtime, journal, persistence = _runtime()
    journal.set_exact(
        0,
        _FRAME_MS,
        auger_on_s=7.5,
        fan_on_s=12.0,
        fan_duty_integral_s=6.0,
    )

    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 111.0))

    (frame,) = _pre_roll_frames(persistence)
    assert journal.calls == [(0, _FRAME_MS)]
    assert frame.monotonic_start_ms == 0
    assert frame.monotonic_end_ms == _FRAME_MS
    assert frame.delivered_auger_on_seconds == pytest.approx(7.5)
    assert frame.realized_auger_duty == pytest.approx(0.375)
    assert frame.delivered_fan_on_seconds == pytest.approx(12.0)
    assert frame.fan_duty_integral_seconds == pytest.approx(6.0)
    assert frame.mean_actual_fan_duty == pytest.approx(0.3)
    assert frame.effective_mode == "Smoke"
    assert frame.complete is True
    assert frame.partial is False


def test_temperature_uses_actual_prior_sample_timestamp_age_and_never_interpolates() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS - _SAMPLE_AGE_LIMIT_MS, 123.25))
    runtime.observe_temperature(_sample(_FRAME_MS + 1, 999.0))

    (frame,) = _pre_roll_frames(persistence)
    assert frame.chamber_temperature_c == pytest.approx(123.25)
    assert frame.temperature_sample_monotonic_ms == _FRAME_MS - _SAMPLE_AGE_LIMIT_MS
    assert frame.temperature_sample_wall_ms == _WALL_OFFSET_MS + _FRAME_MS - _SAMPLE_AGE_LIMIT_MS
    assert frame.temperature_sample_age_ms == _SAMPLE_AGE_LIMIT_MS
    assert frame.source_temperature_units == "C"
    assert frame.settings_revision == 7

    stale_runtime, _journal, stale_persistence = _runtime()
    stale_runtime.mode_entered(_entered("Smoke"))
    stale_runtime.observe_temperature(_sample(_FRAME_MS - _SAMPLE_AGE_LIMIT_MS - 1, 88.0))
    stale_runtime.observe_temperature(_sample(_FRAME_MS + 1, 200.0))

    assert _pre_roll_frames(stale_persistence) == []
    assert stale_runtime.status().last_break_reason is TrajectoryBreakReason.PROBE_GAP


@pytest.mark.parametrize(
    ("temperature", "valid"),
    [
        pytest.param(None, False, id="missing"),
        pytest.param(nan, True, id="nan"),
        pytest.param(inf, True, id="infinite"),
        pytest.param(110.0, False, id="invalid-flag"),
    ],
)
def test_invalid_nonfinite_or_missing_probe_finalizes_without_last_value_fill(
    temperature: float | None,
    valid: bool,
) -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(1_000, 100.0))
    runtime.observe_temperature(_sample(2_000, temperature, valid=valid))
    runtime.observe_temperature(_sample(_FRAME_MS, 140.0))

    assert _pre_roll_frames(persistence) == []
    assert runtime.status().last_break_reason is TrajectoryBreakReason.PROBE_GAP


def test_compatible_smoke_to_hold_keeps_one_segment_with_partial_tail_and_exact_anchor() -> None:
    runtime, journal, persistence = _runtime()
    journal.set_exact(0, _FRAME_MS, auger_on_s=5.0)
    journal.set_exact(_FRAME_MS, 40_000, auger_on_s=6.0)
    journal.set_exact(40_000, 55_000, auger_on_s=3.0)

    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    runtime.observe_temperature(_sample(40_000, 105.0))
    runtime.observe_temperature(_sample(54_975, 106.0))
    runtime.mode_exited(_exited("Smoke", "Hold", 55_000))
    runtime.mode_entered(_entered("Hold", at_ms=55_000))
    runtime.observe_temperature(_sample(55_025, 106.5))
    runtime.observe_temperature(_sample(74_975, 108.0))
    observation = replace(
        _hold_frame(1, start_ms=55_000, temp_c=108.75),
        ambient_c=26.25,
        probe_source="frame-completion-probe",
        ambient_source=AmbientSource.MEASURED,
    )
    runtime.observe_hold_frame(observation)

    segments = _segments(persistence)
    assert {segment.segment_id for segment in segments} == {"segment-1"}
    pre_roll = _pre_roll_frames(persistence)
    assert len(pre_roll) == 3
    assert pre_roll[-1].monotonic_start_ms == 40_000
    assert pre_roll[-1].monotonic_end_ms == 55_000
    assert pre_roll[-1].partial is True
    assert pre_roll[-1].complete is False
    assert pre_roll[-1].boundary_reason is TrajectoryBreakReason.MODE_TRANSITION
    assert _finalize_reasons(persistence) == []

    scored_batches = [batch for batch in persistence.batches if batch.scored]
    assert len(scored_batches) == 1
    anchor = scored_batches[0].hold_entry
    assert anchor is not None
    assert anchor.monotonic_ms == 55_025
    assert anchor.wall_ms == _WALL_OFFSET_MS + 55_025
    scored = scored_batches[0].scored[0]
    assert scored.chamber_temperature_c == pytest.approx(108.75)
    assert scored.ambient_temperature_c == pytest.approx(26.25)
    assert scored.probe_source == "frame-completion-probe"
    assert scored.ambient_source == AmbientSource.MEASURED.value
    assert scored.ambient_uncertainty_c == pytest.approx(1.5)
    assert scored.temperature_sample_monotonic_ms == 74_975
    assert scored.temperature_sample_wall_ms == _WALL_OFFSET_MS + 74_975
    assert scored.temperature_sample_age_ms == 25
    assert anchor.chamber_temperature_c == pytest.approx(106.5)
    assert len(scored_batches[0].scored) == 1
    assert scored_batches[0].scored[0].sequence == 3


def test_manual_fan_excludes_only_hybrid_readback_not_mpc_measurement_or_replay(ds) -> None:
    runtime, journal, persistence = _runtime()
    mode = replace(
        _entered("Hold"),
        configuration_provenance={"controller": "mpc"},
        trace_session_id="00000000-0000-4000-8000-000000000001",
    )
    runtime.mode_entered(mode)
    logger = logging.getLogger(__name__)
    repository = LearningTrajectoryRepository()
    worker = ModelPersistenceWorker(ControllerModelStore(), logger, trajectory_repository=repository)
    try:
        runtime.passive = PassiveLearning(
            controller="mpc",
            settings={},
            repository=repository,
            persistence=worker,
            partition=mode.fit_partition_digest,
            session_id=mode.trace_session_id,
            cook_id=mode.cook_id,
            logger=logger,
        )
        runtime.manual_fan_overlaps = lambda start, end: start < 30_000 and end > 20_000
        for i in range(3):
            start = i * _FRAME_MS
            end = start + _FRAME_MS
            journal.set_exact(start, end, auger_on_s=5.0, fan_duty_integral_s=10.0)
            runtime.observe_temperature(_sample(end - 25, 111.0 + i))
            observation = replace(_hold_frame(i + 1, start_ms=start, temp_c=112.0 + i), output_source="controller")
            assert runtime.observe_hold_frame(observation)
        frames = _scored_frames(persistence)
        assert [frame.independent_readback for frame in frames] == [True, False, True]
        assert [frame.chamber_temperature_c for frame in frames] == [111.0, 112.0, 113.0]
        assert [frame.mean_actual_fan_duty for frame in frames] == [0.5, 0.5, 0.5]
        seed = runtime.seed_for(theta=20.0, n_delay=1, at_ms=60_000, measured_temp_c=113.0)
        assert seed.status == "exact" and seed.pre_roll_frame_count == 3
    finally:
        if runtime.passive is not None:
            runtime.passive.close(durable=False)
        worker.close()


@pytest.mark.parametrize("verified", [False, True])
def test_hold_fan_evidence_uses_observed_integral_not_numeric_request(verified: bool) -> None:
    runtime, journal, persistence = _runtime()
    runtime.mode_entered(_entered("Hold"))
    runtime.observe_temperature(_sample(25, 109.5))
    runtime.observe_temperature(_sample(19_975, 111.0))
    journal.set_exact(0, 20_000, fan_on_s=15.0, fan_duty_integral_s=9.0)
    if not verified:
        journal.integrals[(0, 20_000)] = replace(
            journal.integrals[(0, 20_000)],
            fan_certainty=FrameDeliveryCertainty.UNKNOWN,
            unknown_reasons=("uncertified fan readback",),
        )
    observation = replace(_hold_frame(1, temp_c=111.0), actual_fan_duty=0.45 if verified else 1.0)

    assert runtime.observe_hold_frame(observation) is verified
    scored = _scored_frames(persistence)
    if verified:
        assert scored[0].mean_actual_fan_duty == pytest.approx(0.45)
        assert scored[0].delivered_fan_on_seconds == 15.0
        assert scored[0].fan_duty_integral_seconds == 9.0
    else:
        assert scored == []
        assert runtime.status().last_break_reason is TrajectoryBreakReason.ACTUATION_UNKNOWN


@pytest.mark.parametrize("defect", ["unknown-auger", "contradictory-auger", "stale-probe", "late-probe", None])
def test_hybrid_scores_only_exact_readback_and_the_fresh_in_frame_probe_sample(defect: str | None) -> None:
    runtime, journal, persistence = _runtime()
    runtime.mode_entered(replace(_entered("Hold"), configuration_provenance={"controller": "adaptive_hybrid"}))
    journal.set_exact(0, _FRAME_MS, auger_on_s=4.0 if defect == "contradictory-auger" else 5.0)
    if defect == "unknown-auger":
        journal.integrals[(0, _FRAME_MS)] = replace(
            journal.integrals[(0, _FRAME_MS)],
            auger_certainty=FrameDeliveryCertainty.UNKNOWN,
            unknown_reasons=("uncertified auger readback",),
        )
    if defect != "late-probe":
        age = _SAMPLE_AGE_LIMIT_MS + int(defect == "stale-probe")
        runtime.observe_temperature(_sample(_FRAME_MS - age, 111.5))
    # The control tick may close a frame several seconds late. Its temperature
    # must never be backdated and attributed to the preceding delivery.
    runtime.observe_temperature(_sample(_FRAME_MS + 2_000, 115.0))
    observation = replace(
        _hold_frame(1, temp_c=115.0), output_source="controller", requested_fan_duty=None, actual_fan_duty=1.0
    )
    assert runtime.observe_hold_frame(observation) is (defect is None)
    scored = _scored_frames(persistence)
    if defect:
        assert not scored
        assert runtime.status().last_break_reason is (
            TrajectoryBreakReason.PROBE_GAP if "probe" in defect else TrajectoryBreakReason.ACTUATION_UNKNOWN
        )
    else:
        assert scored[0].chamber_temperature_c == 111.5
        assert scored[0].temperature_sample_age_ms == _SAMPLE_AGE_LIMIT_MS
        assert scored[0].probe_source == "grill-probe-1"
        assert scored[0].realized_auger_duty == 0.25


def test_pure_hold_begins_without_pre_roll_and_anchors_first_valid_measurement() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Hold"))
    runtime.observe_temperature(_sample(25, 109.5))
    runtime.observe_temperature(_sample(19_975, 111.0))
    runtime.observe_hold_frame(_hold_frame(1, temp_c=111.0))

    (segment,) = _segments(persistence)
    assert segment.pre_roll_frames == ()
    assert segment.hold_entry is not None
    assert segment.hold_entry.monotonic_ms == 25
    assert segment.hold_entry.chamber_temperature_c == pytest.approx(109.5)
    assert len(segment.scored_hold_frames) == 1
    assert segment.scored_hold_frames[0].sequence == 0
    assert segment.scored_hold_frames[0].role_generation == 4
    assert tuple(dict(item.items()) for item in segment.generation_audit_ranges) == (
        {"start_sequence": 0, "end_sequence": 0, "role_generation": 4},
    )


def test_hold_frame_owns_synchronized_temperature_after_late_probe_publication() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Hold"))
    runtime.observe_temperature(_sample(25, 109.5))
    runtime.observe_temperature(
        _sample(
            _FRAME_MS + 60,
            999.0,
            ambient=99.0,
            wall_skew_ms=7,
        )
    )
    observation = replace(
        _hold_frame(1, temp_c=111.25),
        ambient_c=26.5,
        probe_source="frame-completion-probe",
        ambient_source=AmbientSource.MEASURED,
        ambient_uncertainty=AmbientUncertainty.MEASURED,
    )

    runtime.observe_hold_frame(observation)

    (frame,) = _scored_frames(persistence)
    assert frame.monotonic_start_ms == 0
    assert frame.monotonic_end_ms == _FRAME_MS
    assert frame.wall_start_ms == _WALL_OFFSET_MS
    assert frame.wall_end_ms == _WALL_OFFSET_MS + _FRAME_MS
    assert frame.chamber_temperature_c == pytest.approx(111.25)
    assert frame.ambient_temperature_c == pytest.approx(26.5)
    assert frame.probe_valid is True
    assert frame.probe_source == "frame-completion-probe"
    assert frame.ambient_source == AmbientSource.MEASURED.value
    assert frame.temperature_sample_monotonic_ms == _FRAME_MS
    assert frame.temperature_sample_wall_ms == _WALL_OFFSET_MS + _FRAME_MS
    assert frame.temperature_sample_age_ms == 0
    assert frame.temperature_sample_wall_age_ms == 0
    assert frame.temperature_sample_clock_skew_ms == 0
    assert frame.source_temperature_units == "C"
    assert frame.settings_revision == 7


def test_hold_frame_without_probe_source_fails_closed_as_probe_gap() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Hold"))
    runtime.observe_temperature(_sample(25, 109.5))

    runtime.observe_hold_frame(replace(_hold_frame(1), probe_source=None))

    assert _scored_frames(persistence) == []
    assert runtime.status().last_break_reason is TrajectoryBreakReason.PROBE_GAP


def test_fixed_fan_hold_uses_exact_delivery_journal_when_controller_duty_is_absent() -> None:
    runtime, journal, persistence = _runtime()
    journal.set_exact(
        0,
        _FRAME_MS,
        auger_on_s=5.0,
        fan_on_s=20.0,
        fan_duty_integral_s=20.0,
    )
    runtime.mode_entered(_entered("Hold"))
    runtime.observe_temperature(_sample(25, 109.5))
    runtime.observe_temperature(_sample(19_975, 111.0))
    observation = replace(
        _hold_frame(1, temp_c=111.0),
        requested_fan_duty=None,
        actual_fan_duty=None,
    )

    runtime.observe_hold_frame(observation)

    (scored,) = _scored_frames(persistence)
    assert scored.mean_actual_fan_duty == 1.0
    assert scored.fan_delivery_certainty is FrameDeliveryCertainty.EXACT
    assert journal.calls == [(0, _FRAME_MS)]


def test_delayed_first_hold_frame_reanchors_inside_its_scored_interval() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Hold"))
    runtime.observe_temperature(_sample(25, 109.5))
    runtime.observe_temperature(_sample(_FRAME_MS + 25, 110.0))
    runtime.observe_temperature(_sample(2 * _FRAME_MS - 25, 111.0))

    runtime.observe_hold_frame(
        _hold_frame(
            2,
            start_ms=_FRAME_MS,
            temp_c=111.0,
        )
    )

    (segment,) = _segments(persistence)
    assert segment.hold_entry is not None
    assert segment.hold_entry.monotonic_ms == _FRAME_MS + 25
    assert segment.hold_entry.chamber_temperature_c == pytest.approx(110.0)
    assert len(segment.scored_hold_frames) == 1


@pytest.mark.parametrize("replay_only", [False, True])
def test_missing_hold_interval_starts_a_fresh_segment_without_an_explicit_gap_event(replay_only: bool) -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Hold"))
    runtime.observe_temperature(_sample(25, 109.5))
    assert runtime.observe_hold_frame(_hold_frame(1), replay_only=replay_only)
    assert runtime.barrier()

    # The runner dropped the second observation. The third frame itself is
    # continuous, but its physical interval cannot adjoin the first frame.
    assert runtime.observe_hold_frame(_hold_frame(3, start_ms=2 * _FRAME_MS, temp_c=113.0))
    assert runtime.barrier()
    assert runtime.status().last_break_reason is TrajectoryBreakReason.RECORDER_GAP
    first, second = _segments(persistence)
    assert first.segment_id != second.segment_id
    assert second.pre_roll_frames == ()
    (scored,) = second.scored_hold_frames
    assert scored.sequence == 0
    assert scored.monotonic_start_ms == 2 * _FRAME_MS
    assert second.hold_entry is not None
    assert second.hold_entry.chamber_temperature_c == pytest.approx(113.0)


def test_post_gap_hold_frame_reanchors_from_its_synchronized_terminal_measurement() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Hold"))
    runtime.observe_temperature(_sample(25, 109.5))
    runtime.observe_hold_frame(_hold_frame(1, temp_c=111.0))
    runtime.intervention(_boundary(TrajectoryBreakReason.RECORDER_GAP, _FRAME_MS))
    runtime.observe_temperature(_sample(2 * _FRAME_MS + 60, 999.0))
    observation = replace(
        _hold_frame(2, start_ms=_FRAME_MS, temp_c=112.25),
        probe_source="frame-completion-probe",
    )

    runtime.observe_hold_frame(observation)

    assert len(_scored_frames(persistence)) == 2
    replacement = _segments(persistence)[-1]
    assert replacement.hold_entry is not None
    assert replacement.hold_entry.monotonic_ms == 2 * _FRAME_MS
    assert replacement.hold_entry.wall_ms == _WALL_OFFSET_MS + 2 * _FRAME_MS
    assert replacement.hold_entry.chamber_temperature_c == pytest.approx(112.25)
    assert replacement.hold_entry.probe_source == "frame-completion-probe"
    assert replacement.scored_hold_frames == (_scored_frames(persistence)[-1],)


def test_post_gap_hold_frame_reanchors_without_duplicate_temperature_callback() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Hold"))
    runtime.observe_temperature(_sample(25, 109.5))
    runtime.observe_hold_frame(_hold_frame(1, temp_c=111.0))
    runtime.intervention(_boundary(TrajectoryBreakReason.RECORDER_GAP, _FRAME_MS))
    observation = replace(
        _hold_frame(2, start_ms=_FRAME_MS, temp_c=112.25),
        probe_source="frame-completion-probe",
    )

    runtime.observe_hold_frame(observation)

    assert len(_scored_frames(persistence)) == 2
    replacement = _segments(persistence)[-1]
    assert replacement.hold_entry is not None
    assert replacement.hold_entry.monotonic_ms == 2 * _FRAME_MS
    assert replacement.hold_entry.chamber_temperature_c == pytest.approx(112.25)
    assert replacement.hold_entry.probe_source == "frame-completion-probe"


def test_scored_rollover_adopts_successor_and_reanchors_next_scored_interval() -> None:
    class _RolloverPersistence(_Persistence):
        def __init__(self) -> None:
            super().__init__()
            self.roll_next_scored = True

        def submit_trajectory_batch(self, batch: TrajectoryAppendBatch) -> _Receipt:
            receipt = super().submit_trajectory_batch(batch)
            has_scored = bool(
                batch.scored or (batch.begin_segment is not None and batch.begin_segment.scored_hold_frames)
            )
            if self.roll_next_scored and has_scored and receipt.cursor is not None:
                self.roll_next_scored = False
                receipt.cursor = SegmentCursor(
                    segment_id=f"{receipt.cursor.segment_id}:roll",
                    next_ordinal=180,
                    chain_digest=_digest("rolled"),
                    corpus_revision=receipt.cursor.corpus_revision,
                )
            return receipt

    persistence = _RolloverPersistence()
    runtime, _journal, _persistence = _runtime(persistence=persistence)
    runtime.mode_entered(_entered("Hold"))
    runtime.observe_temperature(_sample(25, 109.5))
    runtime.observe_temperature(_sample(_FRAME_MS - 25, 110.0))

    runtime.observe_hold_frame(_hold_frame(1, temp_c=110.0))

    rolled = runtime.status()
    assert rolled.segment_id == "segment-1:roll"
    assert rolled.pre_roll_count == 180
    assert rolled.scored_count == 0

    runtime.observe_temperature(_sample(_FRAME_MS + 25, 110.5))
    runtime.observe_temperature(_sample(2 * _FRAME_MS - 25, 111.0))
    runtime.observe_hold_frame(_hold_frame(2, start_ms=_FRAME_MS, temp_c=111.0))

    append = persistence.batches[-1]
    assert append.cursor is not None
    assert append.cursor.segment_id == "segment-1:roll"
    assert append.hold_entry is not None
    assert append.hold_entry.monotonic_ms == _FRAME_MS + 25
    assert runtime.status().scored_count == 1


def test_rollover_seed_digest_is_independent_of_receipt_completion_timing() -> None:
    def capture(*, delayed: bool) -> tuple[str, int]:
        class _RolloverPersistence(_Persistence):
            def __init__(self) -> None:
                super().__init__()
                self.scored_submissions = 0

            def submit_trajectory_batch(self, batch: TrajectoryAppendBatch) -> _Receipt:
                has_scored = bool(
                    batch.scored or (batch.begin_segment is not None and batch.begin_segment.scored_hold_frames)
                )
                if has_scored:
                    self.scored_submissions += 1
                    if delayed and self.scored_submissions == 180:
                        self.delay_next = True
                receipt = super().submit_trajectory_batch(batch)
                if self.scored_submissions == 180 and has_scored and receipt.cursor is not None:
                    receipt.cursor = SegmentCursor(
                        segment_id=f"{receipt.cursor.segment_id}:roll",
                        next_ordinal=180,
                        chain_digest=_digest("rolled"),
                        corpus_revision=receipt.cursor.corpus_revision,
                    )
                return receipt

        persistence = _RolloverPersistence()
        runtime, _journal, _persistence = _runtime(persistence=persistence)
        runtime.mode_entered(_entered("Smoke"))
        runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
        runtime.observe_temperature(_sample(2 * _FRAME_MS, 101.0))
        hold_start_ms = 2 * _FRAME_MS
        runtime.mode_exited(_exited("Smoke", "Hold", hold_start_ms))
        runtime.mode_entered(_entered("Hold", at_ms=hold_start_ms))
        for index in range(180):
            start_ms = hold_start_ms + index * _FRAME_MS
            end_ms = start_ms + _FRAME_MS
            temperature = 101.0 + index / 100
            runtime.observe_temperature(_sample(start_ms + 25, temperature))
            runtime.observe_temperature(_sample(end_ms - 25, temperature))
            runtime.observe_hold_frame(
                _hold_frame(
                    index + 1,
                    start_ms=start_ms,
                    temp_c=temperature,
                )
            )
        if delayed:
            persistence.complete_next()
            runtime.status()
        anchor = runtime.estimator_seed_anchor()
        assert anchor is not None
        seed = runtime.seed_for(
            theta=1_200.0,
            n_delay=8,
            at_ms=anchor[0],
            measured_temp_c=anchor[1],
        )
        assert runtime.status().pre_roll_count == 180
        assert runtime.status().scored_count == 0
        return seed.pre_roll_digest, len(runtime._replay_frames)

    immediate = capture(delayed=False)
    delayed = capture(delayed=True)

    assert immediate == delayed
    assert immediate[1] == 180


@pytest.mark.parametrize(
    ("exit_reason", "expected_reason"),
    [
        pytest.param(TrajectoryBreakReason.STOP, TrajectoryBreakReason.STOP, id="stop"),
        pytest.param(TrajectoryBreakReason.ERROR, TrajectoryBreakReason.ERROR, id="error"),
    ],
)
def test_smoke_only_terminal_exit_records_unscored_tail_without_hold_anchor(
    exit_reason: TrajectoryBreakReason,
    expected_reason: TrajectoryBreakReason,
) -> None:
    runtime, journal, persistence = _runtime()
    journal.set_exact(0, _FRAME_MS, auger_on_s=4.0)
    journal.set_exact(_FRAME_MS, 27_000, auger_on_s=1.0)
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    runtime.observe_temperature(_sample(26_975, 101.0))

    runtime.mode_exited(_exited("Smoke", exit_reason.value.title(), 27_000, reason=exit_reason))

    pre_roll = _pre_roll_frames(persistence)
    assert len(pre_roll) == 2
    assert pre_roll[-1].partial is True
    assert pre_roll[-1].boundary_reason is expected_reason
    assert _scored_frames(persistence) == []
    assert all(segment.hold_entry is None for segment in _segments(persistence))
    assert expected_reason in _finalize_reasons(persistence)


def test_hold_completed_frame_is_scored_once_and_generic_temperature_grid_is_not_duplicated() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Hold"))
    runtime.observe_temperature(_sample(10, 109.0))
    runtime.observe_temperature(_sample(_FRAME_MS, 110.0))
    before = len(persistence.batches)
    observation = _hold_frame(17, temp_c=110.0)

    runtime.observe_hold_frame(observation)
    runtime.observe_hold_frame(observation)

    scored = _scored_frames(persistence)
    assert len(persistence.batches) == before + 1
    assert len(scored) == 1
    assert scored[0].sequence == 0
    assert scored[0].effective_mode == "Hold"
    assert _pre_roll_frames(persistence) == []


def test_replayed_hold_warmup_is_persisted_as_pre_roll_before_scoring() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Hold"))
    runtime.observe_temperature(_sample(10, 109.0))
    runtime.observe_temperature(_sample(_FRAME_MS, 110.0))

    runtime.observe_hold_frame(_hold_frame(1, temp_c=110.0), replay_only=True)
    assert runtime.barrier()

    runtime.observe_temperature(_sample(2 * _FRAME_MS, 111.0))
    runtime.observe_hold_frame(_hold_frame(2, start_ms=_FRAME_MS, temp_c=111.0))
    assert runtime.barrier()

    assert len(_pre_roll_frames(persistence)) == 1
    assert len(_scored_frames(persistence)) == 1
    assert runtime.status().pre_roll_count == 1
    assert runtime.status().scored_count == 1


@pytest.mark.parametrize("wall_jump_ms", (-3_600_000, 0, 3_600_000), ids=("backward", "steady", "forward"))
def test_hold_seed_warmup_admits_eight_distinct_frames_across_clock_domains(wall_jump_ms: int) -> None:
    trajectory, _journal, persistence = _runtime()
    trajectory.mode_entered(_entered("Hold"))
    trajectory.observe_temperature(_sample(10, 109.0))
    learning = HoldLearningRuntime(
        runner=None,
        model_store=None,
        persistence=None,
        trace=None,
        controller_name="mpc",
        logger=logging.getLogger(__name__),
        initial_generation=0,
        learning_trajectory=trajectory,
    )
    learning.set_seed_warmup_remaining(8)
    for index in range(8):
        start_ms = index * _FRAME_MS
        wall_shift = wall_jump_ms if index >= 3 else 0
        previous_shift = wall_jump_ms if index > 3 else 0
        sample = _sample(start_ms + _FRAME_MS, 110.0)
        trajectory.observe_temperature(replace(sample, wall_ms=sample.wall_ms + wall_shift))
        frame = _hold_frame(index + 1, start_ms=start_ms)
        frame = replace(
            frame,
            wall_start_ms=frame.wall_start_ms + previous_shift,
            wall_end_ms=frame.wall_end_ms + wall_shift,
        )
        learning.submit_completed_observation((start_ms, start_ms + _FRAME_MS), frame)
        assert learning.seed_warmup_remaining == 7 - index
        if index < 7:
            learning.submit_completed_observation((start_ms, start_ms + _FRAME_MS), frame)
            assert learning.seed_warmup_remaining == 7 - index
    assert trajectory.barrier()
    assert len(_pre_roll_frames(persistence)) == 8
    sample = _sample(9 * _FRAME_MS, 111.0)
    trajectory.observe_temperature(replace(sample, wall_ms=sample.wall_ms + wall_jump_ms))
    frame = _hold_frame(9, start_ms=8 * _FRAME_MS)
    trajectory.observe_hold_frame(
        replace(
            frame,
            wall_start_ms=frame.wall_start_ms + wall_jump_ms,
            wall_end_ms=frame.wall_end_ms + wall_jump_ms,
        )
    )
    assert trajectory.barrier()
    assert trajectory.status().scored_count == 1
    assert _scored_frames(persistence)[0].monotonic_start_ms == 160_000


@pytest.mark.parametrize(
    "reason",
    (TrajectoryBreakReason.STOP, TrajectoryBreakReason.ERROR),
    ids=lambda reason: reason.value,
)
def test_terminal_intervention_finalizes_segment_before_trace_teardown(
    reason: TrajectoryBreakReason,
) -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Hold"))
    runtime.observe_temperature(_sample(10, 109.0))
    runtime.observe_temperature(_sample(_FRAME_MS, 110.0))
    runtime.observe_hold_frame(_hold_frame(1, temp_c=110.0))

    runtime.intervention(_boundary(reason, _FRAME_MS))

    assert reason in _finalize_reasons(persistence)
    assert runtime.barrier()


def test_terminal_intervention_reaps_completed_begin_before_due_smoke_boundary() -> None:
    persistence = _Persistence()
    persistence.delay_next = True
    runtime, _journal, _persistence = _runtime(persistence=persistence)
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    runtime.observe_temperature(_sample(2 * _FRAME_MS, 101.0))
    persistence.complete_next()

    runtime.intervention(_boundary(TrajectoryBreakReason.STOP, 2 * _FRAME_MS))

    status = runtime.status()
    assert status.enabled
    assert status.last_error is None
    assert TrajectoryBreakReason.STOP in _finalize_reasons(persistence)


_NONTERMINAL_BOUNDARIES = (
    TrajectoryBreakReason.MANUAL,
    TrajectoryBreakReason.LID_OPEN,
    TrajectoryBreakReason.SAFETY,
    TrajectoryBreakReason.RESET,
    TrajectoryBreakReason.COOK_ROTATED,
    TrajectoryBreakReason.HISTORY_CLEARED,
    TrajectoryBreakReason.RECORDER_GAP,
    TrajectoryBreakReason.CLOCK_DISCONTINUITY,
    TrajectoryBreakReason.STRUCTURE_CHANGED,
    TrajectoryBreakReason.ACTUATION_MAPPING_CHANGED,
    TrajectoryBreakReason.FAN_MAPPING_CHANGED,
    TrajectoryBreakReason.AMBIENT_SEMANTICS_CHANGED,
)


@pytest.mark.parametrize("reason", _NONTERMINAL_BOUNDARIES, ids=lambda reason: reason.value)
def test_every_explicit_boundary_reason_appends_only_exact_tail_before_split(
    reason: TrajectoryBreakReason,
) -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    runtime.observe_temperature(_sample(24_975, 100.5))
    old_segment_id = runtime.status().segment_id
    before = len(persistence.batches)

    boundary = _boundary(
        reason,
        25_000,
        replacement_mode=_entered("Smoke", at_ms=25_000, settings_revision=8)
        if reason
        in {
            TrajectoryBreakReason.STRUCTURE_CHANGED,
            TrajectoryBreakReason.ACTUATION_MAPPING_CHANGED,
            TrajectoryBreakReason.FAN_MAPPING_CHANGED,
            TrajectoryBreakReason.AMBIENT_SEMANTICS_CHANGED,
        }
        else None,
    )
    if reason in {
        TrajectoryBreakReason.STRUCTURE_CHANGED,
        TrajectoryBreakReason.ACTUATION_MAPPING_CHANGED,
        TrajectoryBreakReason.FAN_MAPPING_CHANGED,
        TrajectoryBreakReason.AMBIENT_SEMANTICS_CHANGED,
    }:
        runtime.configuration_changed(boundary)
    else:
        runtime.intervention(boundary)
    runtime.observe_temperature(_sample(45_000, 101.0))

    assert reason in _finalize_reasons(persistence)
    assert runtime.status().segment_id != old_segment_id
    old_appends = [
        batch
        for batch in persistence.batches[before:]
        if batch.cursor is not None and batch.cursor.segment_id == old_segment_id and (batch.pre_roll or batch.scored)
    ]
    assert len(old_appends) == 1
    boundary_batch = old_appends[0]
    assert boundary_batch.scored == ()
    assert len(boundary_batch.pre_roll) == 1
    boundary_tail = boundary_batch.pre_roll[0]
    assert boundary_tail.partial is True
    assert boundary_tail.complete is False
    assert boundary_tail.boundary_reason is reason
    assert boundary_tail.monotonic_end_ms == 25_000
    assert all(not batch.scored and not any(not frame.partial for frame in batch.pre_roll) for batch in old_appends)
    next_segments = [batch.next_segment for batch in persistence.batches[before:] if batch.next_segment is not None]
    assert len(next_segments) == 1
    assert next_segments[0].segment_id == runtime.status().segment_id
    assert next_segments[0].segment_id != old_segment_id
    assert next_segments[0].pre_roll_frames[0].partial is False


@pytest.mark.parametrize("detail", ["manual-auger", "manual-fan", "manual-pwm"])
def test_manual_channels_lid_safety_and_uncertain_delivery_have_exact_breaks(detail: str) -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    runtime.observe_temperature(_sample(20_975, 100.5))
    runtime.intervention(_boundary(TrajectoryBreakReason.MANUAL, 21_000, detail))
    assert runtime.status().last_break_reason is TrajectoryBreakReason.MANUAL
    runtime.observe_temperature(_sample(41_000, 101.0))
    assert TrajectoryBreakReason.MANUAL in _finalize_reasons(persistence)

    for reason in (TrajectoryBreakReason.LID_OPEN, TrajectoryBreakReason.SAFETY):
        next_runtime, _journal, next_persistence = _runtime()
        next_runtime.mode_entered(_entered("Smoke"))
        next_runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
        next_runtime.observe_temperature(_sample(20_975, 100.5))
        next_runtime.intervention(_boundary(reason, 21_000))
        assert next_runtime.status().last_break_reason is reason
        next_runtime.observe_temperature(_sample(41_000, 101.0))
        assert reason in _finalize_reasons(next_persistence)

    uncertain_runtime, uncertain_journal, uncertain_persistence = _runtime()
    uncertain_journal.set_unknown(0, _FRAME_MS, "auger-readback-unavailable")
    uncertain_runtime.mode_entered(_entered("Smoke"))
    uncertain_runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    assert uncertain_runtime.status().last_break_reason is TrajectoryBreakReason.ACTUATION_UNKNOWN
    assert _pre_roll_frames(uncertain_persistence) == []


def test_clock_regression_is_detected_without_accepting_a_cross_epoch_frame() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Smoke", at_ms=1_000))
    runtime.observe_temperature(_sample(10_000, 100.0))
    runtime.observe_temperature(_sample(9_999, 101.0))
    runtime.observe_temperature(_sample(21_000, 102.0))

    assert runtime.status().last_break_reason is TrajectoryBreakReason.CLOCK_DISCONTINUITY
    assert _pre_roll_frames(persistence) == []


def test_recipe_uses_effective_smoke_hold_modes_and_hold_to_smoke_breaks_left_hold() -> None:
    runtime, journal, persistence = _runtime()
    journal.set_exact(0, _FRAME_MS, auger_on_s=4.0)
    journal.set_exact(_FRAME_MS, 30_000, auger_on_s=2.0)
    runtime.mode_entered(_entered("Smoke", persisted_mode="Recipe", recipe_step_id="step-smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0, recipe_step_id="step-smoke"))
    runtime.observe_temperature(_sample(29_975, 101.0, recipe_step_id="step-smoke"))
    runtime.mode_exited(_exited("Smoke", "Hold", 30_000))
    runtime.mode_entered(
        _entered(
            "Hold",
            at_ms=30_000,
            persisted_mode="Recipe",
            recipe_step_id="step-hold",
        )
    )
    runtime.observe_temperature(_sample(30_025, 102.0, recipe_step_id="step-hold"))
    runtime.observe_temperature(_sample(49_975, 103.0, recipe_step_id="step-hold"))
    runtime.observe_hold_frame(_hold_frame(1, start_ms=30_000, temp_c=103.0))
    first_segment_id = runtime.status().segment_id
    runtime.mode_exited(_exited("Hold", "Smoke", 50_000))
    runtime.mode_entered(
        _entered(
            "Smoke",
            at_ms=50_000,
            persisted_mode="Recipe",
            recipe_step_id="step-smoke-2",
        )
    )
    runtime.observe_temperature(_sample(70_000, 104.0, recipe_step_id="step-smoke-2"))

    assert _pre_roll_frames(persistence)[0].effective_mode == "Smoke"
    assert _pre_roll_frames(persistence)[0].recipe_step_id == "step-smoke"
    assert _scored_frames(persistence)[0].effective_mode == "Hold"
    assert TrajectoryBreakReason.LEFT_HOLD in _finalize_reasons(persistence)
    assert runtime.status().segment_id != first_segment_id


def test_celsius_fahrenheit_capture_parity_and_unit_change_split() -> None:
    c_runtime, _journal, c_persistence = _runtime()
    c_runtime.mode_entered(_entered("Smoke", units="C"))
    c_runtime.observe_temperature(_sample(_FRAME_MS, 100.0, units="C", ambient=25.0))

    f_runtime, _journal, f_persistence = _runtime()
    f_runtime.mode_entered(_entered("Smoke", units="F"))
    f_runtime.observe_temperature(_sample(_FRAME_MS, 212.0, units="F", ambient=77.0))

    c_frame = _pre_roll_frames(c_persistence)[0]
    f_frame = _pre_roll_frames(f_persistence)[0]
    assert f_frame.chamber_temperature_c == pytest.approx(c_frame.chamber_temperature_c)
    assert f_frame.ambient_temperature_c == pytest.approx(c_frame.ambient_temperature_c)
    assert c_frame.source_temperature_units == "C"
    assert f_frame.source_temperature_units == "F"

    old_id = c_runtime.status().segment_id
    c_runtime.observe_temperature(_sample(24_975, 100.5, units="C", ambient=25.0))
    c_runtime.configuration_changed(
        _boundary(
            TrajectoryBreakReason.UNITS_CHANGED,
            25_000,
            replacement_mode=_entered(
                "Smoke",
                at_ms=25_000,
                units="F",
                settings_revision=8,
            ),
        )
    )
    c_runtime.observe_temperature(_sample(45_000, 212.0, units="F", ambient=77.0, settings_revision=8))
    assert TrajectoryBreakReason.UNITS_CHANGED in _finalize_reasons(c_persistence)
    assert c_runtime.status().segment_id != old_id


def test_persistence_rejection_disables_learning_records_gap_and_never_commands_hardware() -> None:
    persistence = _Persistence()
    persistence.reject_next = "trajectory-queue-overflow"
    runtime, journal, _persistence = _runtime(persistence=persistence)
    hardware = {"auger": True, "fan": True, "pwm": 0.4}
    runtime.mode_entered(_entered("Smoke"))

    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    calls_after_rejection = list(journal.calls)
    runtime.observe_temperature(_sample(40_000, 101.0))

    status = runtime.status()
    assert hardware == {"auger": True, "fan": True, "pwm": 0.4}
    assert status.enabled is False
    assert status.gap is True
    assert status.last_break_reason is TrajectoryBreakReason.RECORDER_GAP
    assert status.last_error == "trajectory-queue-overflow"
    assert journal.calls == calls_after_rejection
    assert len(persistence.batches) == 1

    runtime.mode_exited(_exited("Smoke", "Stop", 40_000, reason=TrajectoryBreakReason.STOP))
    runtime.mode_entered(_entered("Smoke", at_ms=40_000, cook_id="cook-2"))
    runtime.observe_temperature(_sample(60_000, 102.0))

    assert len(persistence.batches) == 2
    assert runtime.status().enabled is True
    assert runtime.status().segment_id == "segment-2"


def test_process_restart_finalizes_unclean_and_new_epoch_cannot_seed_across() -> None:
    persistence = _Persistence()
    ids = _SegmentIds()
    runtime, _journal, _persistence = _runtime(persistence=persistence, ids=ids)
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    runtime.observe_temperature(_sample(24_975, 101.0))
    old_segment_id = runtime.status().segment_id
    runtime.intervention(_boundary(TrajectoryBreakReason.PROCESS_RESTART, 25_000))

    restarted, _journal, _persistence = _runtime(persistence=persistence, ids=ids)
    restarted.mode_entered(_entered("Hold", at_ms=0))
    restarted.observe_temperature(_sample(10, 105.0))
    restarted.observe_temperature(_sample(19_975, 106.0))
    restarted.observe_hold_frame(_hold_frame(1, temp_c=106.0))

    assert TrajectoryBreakReason.UNCLEAN_RESTART in _finalize_reasons(persistence)
    assert restarted.status().segment_id != old_segment_id
    restarted_segment = _segments(persistence)[-1]
    assert restarted_segment.pre_roll_frames == ()
    assert restarted_segment.hold_entry is not None
    assert restarted_segment.hold_entry.monotonic_ms == 10


def test_status_reports_logical_counts_segment_break_and_persistence_error() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    runtime.observe_temperature(_sample(40_000, 101.0))
    runtime.mode_exited(_exited("Smoke", "Hold", 40_000))
    runtime.mode_entered(_entered("Hold", at_ms=40_000))
    runtime.observe_temperature(_sample(40_010, 102.0))
    runtime.observe_temperature(_sample(59_975, 103.0))
    runtime.observe_hold_frame(_hold_frame(2, start_ms=40_000, temp_c=103.0))

    status = runtime.status()
    assert isinstance(status, TrajectoryStatus)
    assert status.enabled is True
    assert status.segment_id == "segment-1"
    assert status.pre_roll_count == 2
    assert status.scored_count == 1
    assert status.last_break_reason is None
    assert status.last_error is None
    assert status.gap is False

    persistence.reject_next = "sqlite-unavailable"
    runtime.observe_temperature(_sample(79_975, 104.0))
    runtime.observe_hold_frame(_hold_frame(3, start_ms=60_000, temp_c=104.0))
    failed = runtime.status()
    assert failed.enabled is False
    assert failed.pre_roll_count == 2
    assert failed.scored_count == 1
    assert failed.last_break_reason is TrajectoryBreakReason.RECORDER_GAP
    assert failed.last_error == "sqlite-unavailable"


def test_one_process_runtime_spans_modes_and_cooks_barriers_teardown_and_closes_once() -> None:
    runtime, _journal, persistence = _runtime(ids=_SegmentIds())
    runtime.mode_entered(_entered("Smoke", cook_id="cook-1"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    runtime.mode_exited(_exited("Smoke", "Stop", _FRAME_MS, reason=TrajectoryBreakReason.STOP))

    runtime.mode_entered(_entered("Smoke", cook_id="cook-2", at_ms=40_000))
    runtime.observe_temperature(_sample(60_000, 101.0))
    runtime.mode_exited(_exited("Smoke", "Stop", 60_000, reason=TrajectoryBreakReason.STOP))

    assert [segment.cook_id for segment in _segments(persistence)] == ["cook-1", "cook-2"]
    assert len({segment.segment_id for segment in _segments(persistence)}) == 2
    assert len(persistence.barrier_calls) == 2
    assert persistence.close_calls == []
    assert runtime.barrier(timeout=0.25) is True
    assert persistence.barrier_calls[-1] == 0.25

    runtime.close()
    runtime.close()
    assert persistence.close_calls == [2.0]


def test_runtime_events_and_status_are_frozen_owned_values() -> None:
    event = _entered("Smoke")
    runtime, _journal, _persistence = _runtime()
    runtime.mode_entered(event)
    status = runtime.status()

    with pytest.raises(FrozenInstanceError):
        event.effective_mode = "Hold"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        status.enabled = False  # type: ignore[misc]


def test_temperature_persists_independent_wall_age_and_clock_skew() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(
        _sample(
            _FRAME_MS - _SAMPLE_AGE_LIMIT_MS,
            123.0,
            wall_skew_ms=2,
        )
    )
    runtime.observe_temperature(_sample(_FRAME_MS + 1, 124.0, wall_skew_ms=10))

    (frame,) = _pre_roll_frames(persistence)
    assert frame.temperature_sample_age_ms == 51
    assert frame.wall_end_ms == _WALL_OFFSET_MS + _FRAME_MS + 11
    assert frame.temperature_sample_wall_age_ms == 60
    assert frame.temperature_sample_clock_skew_ms == 9


def test_boundary_stages_until_delayed_begin_receipt_owns_cursor() -> None:
    persistence = _Persistence()
    persistence.delay_next = True
    runtime, _journal, _persistence = _runtime(persistence=persistence)
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    segment_id = runtime.status().segment_id
    runtime.observe_temperature(_sample(24_975, 101.0))

    runtime.intervention(_boundary(TrajectoryBreakReason.MANUAL, 25_000))

    staged = runtime.status()
    assert staged.segment_id == segment_id
    assert staged.enabled is True
    persistence.complete_next()
    runtime.status()
    runtime.observe_temperature(_sample(45_000, 102.0))

    partials = [frame for frame in _pre_roll_frames(persistence) if frame.partial]
    assert len(partials) == 1
    assert partials[0].boundary_reason is TrajectoryBreakReason.MANUAL
    assert TrajectoryBreakReason.MANUAL in _finalize_reasons(persistence)
    assert runtime.status().segment_id != segment_id


def test_short_first_partial_can_begin_and_finalize_smoke_segment() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(4_975, 100.0))

    runtime.mode_exited(_exited("Smoke", "Stop", 5_000, reason=TrajectoryBreakReason.STOP))

    (segment,) = _segments(persistence)
    assert segment.pre_roll_frames[0].monotonic_start_ms == 0
    assert segment.pre_roll_frames[0].monotonic_end_ms == 5_000
    assert segment.pre_roll_frames[0].partial is True
    assert TrajectoryBreakReason.STOP in _finalize_reasons(persistence)


def test_unknown_fan_delivery_breaks_current_capture() -> None:
    runtime, journal, persistence = _runtime()
    journal.set_exact(0, _FRAME_MS, auger_on_s=5.0)
    journal.integrals[(0, _FRAME_MS)] = replace(
        journal.integrals[(0, _FRAME_MS)],
        fan_certainty=FrameDeliveryCertainty.UNKNOWN,
        unknown_reasons=("fan-readback-unavailable",),
    )
    runtime.mode_entered(_entered("Smoke"))

    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))

    assert _pre_roll_frames(persistence) == []
    assert runtime.status().last_break_reason is TrajectoryBreakReason.ACTUATION_UNKNOWN


def test_close_returns_worker_result_and_records_timeout_or_error() -> None:
    persistence = _Persistence()
    persistence.close_result = False
    runtime, _journal, _persistence = _runtime(persistence=persistence)

    assert runtime.close() is False
    assert runtime.status().last_error == "persistence-close-timeout"
    assert runtime.close() is False

    failed_persistence = _Persistence()
    failed_persistence.close_error = RuntimeError("worker-close-failed")
    failed_runtime, _journal, _persistence = _runtime(persistence=failed_persistence)
    assert failed_runtime.close() is False
    assert failed_runtime.status().last_error == "worker-close-failed"


def test_boundary_without_fresh_partial_sample_records_probe_gap() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))

    runtime.intervention(_boundary(TrajectoryBreakReason.MANUAL, 25_000))

    assert runtime.status().last_break_reason is TrajectoryBreakReason.PROBE_GAP
    assert TrajectoryBreakReason.PROBE_GAP in _finalize_reasons(persistence)


def test_failed_lineage_ignores_delayed_receipt_and_cannot_resurrect_cursor_or_counts() -> None:
    persistence = _Persistence()
    runtime, _journal, _persistence = _runtime(persistence=persistence)
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    first_id = runtime.status().segment_id
    persistence.delay_next = True
    runtime.observe_temperature(_sample(40_000, 101.0))

    persistence.complete_next(durable=False, error="sqlite-failed")
    failed = runtime.status()
    assert failed.enabled is False
    assert failed.segment_id is None
    assert failed.pre_roll_count == 1

    runtime.mode_entered(_entered("Smoke", at_ms=40_000, cook_id="cook-2"))
    runtime.observe_temperature(_sample(60_000, 102.0))
    recovered = runtime.status()
    assert recovered.enabled is True
    assert recovered.segment_id != first_id
    assert recovered.pre_roll_count == 1


def test_reset_boundary_is_deduplicated_before_later_hold_frames() -> None:
    runtime, _journal, persistence = _runtime()
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    runtime.observe_temperature(_sample(20_975, 100.5))
    boundary = _boundary(TrajectoryBreakReason.RESET, 21_000, "controller-reset")

    runtime.intervention(boundary)
    runtime.intervention(boundary)
    runtime.observe_temperature(_sample(41_000, 101.0))

    assert _finalize_reasons(persistence).count(TrajectoryBreakReason.RESET) == 1


def test_retired_delayed_append_failure_disables_replacement_lineage() -> None:
    persistence = _Persistence()
    runtime, _journal, _persistence = _runtime(persistence=persistence)
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    persistence.delay_next = True
    runtime.observe_temperature(_sample(40_000, 101.0))
    runtime.observe_temperature(_sample(44_975, 101.5))
    runtime.intervention(_boundary(TrajectoryBreakReason.MANUAL, 45_000))
    runtime.observe_temperature(_sample(65_000, 102.0))
    replacement_id = runtime.status().segment_id

    persistence.complete_next(durable=False, error="retired-append-failed")
    failed = runtime.status()

    assert replacement_id is not None
    assert failed.enabled is False
    assert failed.segment_id is None
    assert failed.last_error == "retired-append-failed"
    assert failed.last_break_reason is TrajectoryBreakReason.RECORDER_GAP


def test_delayed_terminal_finalize_makes_close_fail_even_when_worker_closes() -> None:
    persistence = _Persistence()
    runtime, _journal, _persistence = _runtime(persistence=persistence)
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    persistence.delay_next = True

    assert runtime.close() is False
    assert persistence.close_calls == [2.0]
    assert runtime.status().last_break_reason is TrajectoryBreakReason.RECORDER_GAP
    assert runtime.status().last_error == "persistence-barrier-timeout"


def test_delayed_begin_crossing_full_frame_boundary_records_gap_without_loss() -> None:
    persistence = _Persistence()
    persistence.delay_next = True
    runtime, _journal, _persistence = _runtime(persistence=persistence)
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    runtime.observe_temperature(_sample(40_000, 101.0))
    runtime.observe_temperature(_sample(44_975, 101.5))

    runtime.intervention(_boundary(TrajectoryBreakReason.MANUAL, 45_000))

    failed = runtime.status()
    assert failed.enabled is False
    assert failed.last_break_reason is TrajectoryBreakReason.RECORDER_GAP
    assert failed.last_error == "pending-cursor-prevented-exact-boundary-closure"
    assert len(_pre_roll_frames(persistence)) == 1
    assert not any(frame.partial for frame in _pre_roll_frames(persistence))

    persistence.complete_next(durable=True)
    after_stale_success = runtime.status()
    assert after_stale_success.enabled is False
    assert after_stale_success.segment_id is None
    assert after_stale_success.pre_roll_count == 0


def test_nondurable_terminal_finalize_disables_runtime_after_stop_barrier() -> None:
    persistence = _Persistence()
    runtime, _journal, _persistence = _runtime(persistence=persistence)
    runtime.mode_entered(_entered("Smoke"))
    runtime.observe_temperature(_sample(_FRAME_MS, 100.0))
    persistence.delay_next = True
    persistence.barrier_completion = (False, "terminal-finalize-failed")

    runtime.mode_exited(
        _exited(
            "Smoke",
            "Stop",
            _FRAME_MS,
            reason=TrajectoryBreakReason.STOP,
        )
    )

    status = runtime.status()
    assert status.enabled is False
    assert status.last_error == "terminal-finalize-failed"
    assert status.last_break_reason is TrajectoryBreakReason.RECORDER_GAP
