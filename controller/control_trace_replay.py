"""Pure validation of one typed controller control-trace session.

Replay consumes only persisted typed evidence. It never opens a controller,
mutates runtime state, or substitutes today's configuration for a recording.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from os import PathLike
from typing import Protocol, cast

from common.control_trace import (
    COMPATIBLE_TRACE_SCHEMA_VERSIONS,
    ActuationMode,
    AdaptiveHybridUpdatePayload,
    AllocationClampReason,
    AllocationPayload,
    AppliedOutputPayload,
    ControllerType,
    ControlTraceRecord,
    FramedPulseFramePayload,
    InhibitReason,
    ModelEvaluationPayload,
    ModelObservationPayload,
    MpcUpdatePayload,
    PidSpUpdatePayload,
    PidUpdatePayload,
    RecorderGapPayload,
    ResultStaleState,
    SafetyEventPayload,
    SafetyEventType,
    SessionPayload,
    TraceEventKind,
    TrajectorySegmentTracePayload,
)
from common.persistence.control_trace import read_control_trace_session
from controller.applied_output import OutputSource
from controller.mpc_allocator import ALLOCATOR_REVISION, allocate, normalized_load_from_auger_duty


class _TraceSessionReader(Protocol):
    def __call__(
        self, session_id: str, *, database_path: str | PathLike[str] | None = None
    ) -> list[ControlTraceRecord]: ...


_FLOAT_TOLERANCE = 1e-6
UpdatePayload = PidUpdatePayload | PidSpUpdatePayload | MpcUpdatePayload | AdaptiveHybridUpdatePayload
IssueAdder = Callable[["ReplayIssueCode", str, int | None], None]


class ReplayIssueSeverity(StrEnum):
    ERROR = "error"
    WARNING = "warning"


class ReplayIssueCode(StrEnum):
    EMPTY_SESSION = "empty_session"
    UNSUPPORTED_SCHEMA = "unsupported_schema"
    SESSION_COUNT = "session_count"
    SESSION_NOT_FIRST = "session_not_first"
    COOK_ID_MISMATCH = "cook_id_mismatch"
    SESSION_ID_MISMATCH = "session_id_mismatch"
    CONTROLLER_MISMATCH = "controller_mismatch"
    RECORDER_GAP = "recorder_gap"
    NON_MONOTONE_REVISION = "non_monotone_revision"
    MPC_COAST_REFERENCE_MISMATCH = "mpc_coast_reference_mismatch"
    MISSING_UPDATE = "missing_update"
    MISSING_ALLOCATION = "missing_allocation"
    DUPLICATE_ALLOCATION = "duplicate_allocation"
    ALLOCATION_MISMATCH = "allocation_mismatch"
    UNSUPPORTED_ALLOCATOR = "unsupported_allocator"
    FRAME_MODE_MISMATCH = "frame_mode_mismatch"
    FRAME_SCHEDULE_MISMATCH = "frame_schedule_mismatch"
    FRAME_DELIVERY_MISMATCH = "frame_delivery_mismatch"
    FRAME_TRANSITION_MISMATCH = "frame_transition_mismatch"
    OBSERVATION_MISMATCH = "observation_mismatch"
    TRAJECTORY_MISMATCH = "trajectory_mismatch"
    NON_POSITIVE_INTERVAL = "non_positive_interval"
    OVERLAPPING_INTERVAL = "overlapping_interval"
    APPLIED_OUTPUT_MISMATCH = "applied_output_mismatch"
    INVALID_PARTIAL_OUTPUT = "invalid_partial_output"
    INVALID_SEED_OUTPUT = "invalid_seed_output"
    UNEXPLAINED_INHIBIT = "unexplained_inhibit"
    UNEXPLAINED_OUTPUT_SOURCE = "unexplained_output_source"
    INVALID_SAFETY_TRANSITION = "invalid_safety_transition"


@dataclass(frozen=True, slots=True)
class ReplayRecordContext:
    index: int
    ts_ms: int
    event_kind: TraceEventKind
    result_revision: int | None


@dataclass(frozen=True, slots=True)
class ReplayIssue:
    code: ReplayIssueCode
    severity: ReplayIssueSeverity
    detail: str
    record: ReplayRecordContext | None


@dataclass(frozen=True, slots=True)
class ReplayReport:
    session_id: str | None
    controller: ControllerType | None
    issues: tuple[ReplayIssue, ...]

    @property
    def valid(self) -> bool:
        return not any(issue.severity is ReplayIssueSeverity.ERROR for issue in self.issues)


class TraceSelectionError(ValueError):
    """The requested typed trace session could not be selected."""


def replay_session(session_id: str, *, database_path: str | PathLike[str] | None = None) -> ReplayReport:
    """Read one session through the typed accessor, then validate insertion order."""
    reader = cast(_TraceSessionReader, read_control_trace_session)
    try:
        records = reader(session_id, database_path=database_path)
    except (OSError, ValueError, sqlite3.Error) as error:
        raise TraceSelectionError(f"could not select control-trace session {session_id!r}: {error}") from error
    return validate_records(records)


def validate_records(records: Sequence[ControlTraceRecord]) -> ReplayReport:
    """Validate typed records without consulting live controller/runtime state."""
    ordered = tuple(records)
    issues: list[ReplayIssue] = []

    def add(code: ReplayIssueCode, detail: str, index: int | None = None) -> None:
        if index is None:
            context = None
        else:
            record = ordered[index]
            revision = getattr(record.payload, "result_revision", None)
            context = ReplayRecordContext(
                index, record.ts_ms, record.event_kind, revision if isinstance(revision, int) else None
            )
        issues.append(ReplayIssue(code, ReplayIssueSeverity.ERROR, detail, context))

    if not ordered:
        add(ReplayIssueCode.EMPTY_SESSION, "a replay requires at least one typed record")
        return ReplayReport(None, None, tuple(issues))

    sessions: list[tuple[int, ControlTraceRecord]] = []
    for index, record in enumerate(ordered):
        if record.schema_version not in COMPATIBLE_TRACE_SCHEMA_VERSIONS:
            add(ReplayIssueCode.UNSUPPORTED_SCHEMA, f"schema revision {record.schema_version} is unsupported", index)
        if record.event_kind is TraceEventKind.SESSION:
            sessions.append((index, record))
    if len(sessions) != 1:
        add(ReplayIssueCode.SESSION_COUNT, f"expected exactly one SESSION record, found {len(sessions)}")
        return ReplayReport(None, None, tuple(issues))

    session_index, session_record = sessions[0]
    if not isinstance(session_record.payload, SessionPayload):
        add(ReplayIssueCode.SESSION_COUNT, "SESSION record lacks SessionPayload", session_index)
        return ReplayReport(session_record.session_id, None, tuple(issues))
    session = session_record.payload
    if session_index != 0:
        add(ReplayIssueCode.SESSION_NOT_FIRST, "SESSION must be first in insertion order", session_index)
    for index, record in enumerate(ordered):
        if (record.schema_version >= 10) != (session_record.schema_version >= 10):
            add(ReplayIssueCode.UNSUPPORTED_SCHEMA, "session mixes incompatible physical clock domains", index)
        if record.session_id != session_record.session_id:
            add(ReplayIssueCode.SESSION_ID_MISMATCH, "record belongs to another session", index)
        if record.cook_id != session_record.cook_id:
            add(ReplayIssueCode.COOK_ID_MISMATCH, "record cook differs from SESSION cook", index)
        if record.controller is not session.controller:
            add(ReplayIssueCode.CONTROLLER_MISMATCH, "record controller differs from SESSION", index)

    updates: dict[int, tuple[int, UpdatePayload]] = {}
    allocations: dict[int, tuple[int, AllocationPayload]] = {}
    framed_frames: list[tuple[int, FramedPulseFramePayload]] = []
    hybrid_observations: list[tuple[int, ModelObservationPayload]] = []
    physical_segments: dict[str, list[tuple[int, TrajectorySegmentTracePayload]]] = {}
    applied_outputs: list[tuple[int, AppliedOutputPayload]] = []
    safety_events: list[tuple[int, SafetyEventPayload]] = []
    scheduler_resets: dict[int, int] = {}
    last_revision = 0
    lid_active = manual_active = manual_fan_active = safety_active = False
    seed_seen = False
    seed_eligible = True

    for index, record in enumerate(ordered):
        payload = record.payload
        if isinstance(payload, RecorderGapPayload):
            add(ReplayIssueCode.RECORDER_GAP, "recorder explicitly dropped trace records", index)
        if isinstance(payload, SafetyEventPayload):
            safety_events.append((index, payload))
            if payload.manual_fan:
                _, manual_fan_active, _ = _advance_safety(
                    payload, lid_active, manual_fan_active, safety_active, add, index
                )
                continue
            if payload.event is SafetyEventType.SCHEDULER_RESET and payload.result_revision is not None:
                scheduler_resets[payload.result_revision] = scheduler_resets.get(payload.result_revision, 0) + 1
            lid_active, manual_active, safety_active = _advance_safety(
                payload, lid_active, manual_active, safety_active, add, index
            )
        elif isinstance(payload, UpdatePayload):
            if isinstance(payload, MpcUpdatePayload) and not payload.coast_reference_within_setpoint(
                session.temperature_unit
            ):
                add(
                    ReplayIssueCode.MPC_COAST_REFERENCE_MISMATCH,
                    "MPC coast reference is inconsistent with the recorded setpoint",
                    index,
                )
            prior_update = updates.get(payload.result_revision)
            if payload.result_revision < last_revision or (
                payload.result_revision == last_revision
                and not _is_stale_observation(prior_update[1] if prior_update is not None else None, payload)
            ):
                add(ReplayIssueCode.NON_MONOTONE_REVISION, "accepted result revisions must strictly increase", index)
            else:
                last_revision = max(last_revision, payload.result_revision)
                updates[payload.result_revision] = (index, payload)
                _validate_inhibit(payload.inhibit_reason, lid_active, manual_active, safety_active, add, index)
                _validate_output_source(payload.output_source, lid_active, manual_active, add, index)
        elif isinstance(payload, AllocationPayload):
            if payload.result_revision in allocations:
                add(ReplayIssueCode.DUPLICATE_ALLOCATION, "duplicate allocation result revision", index)
            else:
                allocations[payload.result_revision] = (index, payload)
        elif isinstance(payload, FramedPulseFramePayload):
            if payload.result_revision > 0:
                seed_eligible = False
            framed_frames.append((index, payload))
            _validate_framed_frame(
                payload,
                session,
                updates,
                scheduler_resets,
                lid_active,
                manual_active,
                safety_active,
                add,
                index,
            )
        elif isinstance(payload, ModelObservationPayload):
            if session.controller is ControllerType.ADAPTIVE_HYBRID:
                hybrid_observations.append((index, payload))
        elif isinstance(payload, TrajectorySegmentTracePayload):
            if session.controller in (ControllerType.ADAPTIVE_HYBRID, ControllerType.PID):
                physical_segments.setdefault(payload.segment_id, []).append((index, payload))
        elif isinstance(payload, ModelEvaluationPayload):
            # MPC forecasts do not determine physical delivery.
            continue
        elif isinstance(payload, AppliedOutputPayload):
            applied_outputs.append((index, payload))
            if payload.result_revision == 0:
                if (
                    seed_seen
                    or not seed_eligible
                    or payload.output_source is not OutputSource.SEED
                    or not payload.sample_complete
                ):
                    add(ReplayIssueCode.INVALID_SEED_OUTPUT, "invalid revision-zero seed lifecycle", index)
                seed_seen = True
            seed_eligible = False

    _validate_allocations(allocations, updates, session, add)
    _validate_framed_allocations(framed_frames, allocations, add)
    _validate_framed_timeline(framed_frames, add)
    for revision, (index, payload) in updates.items():
        if isinstance(payload, (MpcUpdatePayload, PidSpUpdatePayload, AdaptiveHybridUpdatePayload)) and (
            revision not in allocations
        ):
            add(
                ReplayIssueCode.MISSING_ALLOCATION,
                "accepted controller update has no joined allocation",
                index,
            )
    eligible_frames = (
        _validate_hybrid_observations(
            hybrid_observations, session, updates, allocations, framed_frames, safety_events, add
        )
        if hybrid_observations
        else None
    )
    _validate_applied_outputs(applied_outputs, framed_frames, updates, ordered, safety_events, add, eligible_frames)
    if physical_segments:
        if session.controller is ControllerType.PID:
            _validate_physical_segments(physical_segments, framed_frames, ordered, add)
        else:
            _validate_physical_segments(physical_segments, hybrid_observations, ordered, add)
    return ReplayReport(session_record.session_id, session.controller, tuple(issues))


def _is_stale_observation(previous: object, current: object) -> bool:
    """The sole legal equal-revision update observes a result becoming stale."""
    if not isinstance(previous, MpcUpdatePayload) or not isinstance(current, MpcUpdatePayload):
        return False
    if (
        previous.result_revision != current.result_revision
        or previous.result_age_ms >= current.result_age_ms
        or previous.stale
        or previous.stale_state is not ResultStaleState.FRESH
        or current.recovered
        or not current.stale
        or current.stale_state is not ResultStaleState.STALE
        or current.result_age_ms < 2_000 * current.control_period_seconds
    ):
        return False
    return (
        replace(
            current,
            result_age_ms=previous.result_age_ms,
            stale=False,
            stale_state=ResultStaleState.FRESH,
        )
        == previous
    )


def _advance_safety(
    payload: SafetyEventPayload, lid: bool, manual: bool, safety: bool, add: IssueAdder, index: int
) -> tuple[bool, bool, bool]:
    if payload.event is SafetyEventType.LID_DETECTED:
        if lid:
            add(ReplayIssueCode.INVALID_SAFETY_TRANSITION, "lid detected while already active", index)
        return True, manual, safety
    if payload.event is SafetyEventType.LID_CLEARED:
        if not lid:
            add(ReplayIssueCode.INVALID_SAFETY_TRANSITION, "lid cleared without detection", index)
        return False, manual, safety
    if payload.event is SafetyEventType.MANUAL_TAKEOVER:
        if manual:
            add(ReplayIssueCode.INVALID_SAFETY_TRANSITION, "manual takeover while already active", index)
        return lid, True, safety
    if payload.event is SafetyEventType.MANUAL_RELEASE:
        if not manual:
            add(ReplayIssueCode.INVALID_SAFETY_TRANSITION, "manual release without takeover", index)
        return lid, False, safety
    if payload.event in (
        SafetyEventType.STOP,
        SafetyEventType.ERROR,
        SafetyEventType.TEMPERATURE_GUARD,
        SafetyEventType.CONTROLLER_FALLBACK,
        SafetyEventType.CONTROLLER_RECONFIGURE,
        SafetyEventType.SCHEDULER_RESET,
    ):
        return lid, manual, True
    return lid, manual, safety


def _validate_framed_frame(
    payload: FramedPulseFramePayload,
    session: SessionPayload,
    updates: dict[int, tuple[int, UpdatePayload]],
    scheduler_resets: dict[int, int],
    lid: bool,
    manual: bool,
    safety: bool,
    add: IssueAdder,
    index: int,
) -> None:
    update = updates.get(payload.result_revision)
    if update is None:
        add(ReplayIssueCode.MISSING_UPDATE, "framed pulse cannot join its result revision", index)
    elif update[1].actuation_mode is not ActuationMode.FRAMED_PULSE:
        add(ReplayIssueCode.FRAME_MODE_MISMATCH, "framed pulse joined to a non-framed update", index)
    if not (
        _close(payload.pulse_slot_seconds, session.pulse_slot_seconds or 0)
        and _close(payload.frame_seconds, session.pulse_frame_seconds or 0)
        and _multiple_of(payload.scheduled_on_seconds, payload.pulse_slot_seconds)
    ):
        add(ReplayIssueCode.FRAME_SCHEDULE_MISMATCH, "framed pulse schedule differs from SESSION slot authority", index)
    if payload.delivered_on_seconds > payload.scheduled_on_seconds + _FLOAT_TOLERANCE:
        add(ReplayIssueCode.FRAME_DELIVERY_MISMATCH, "framed pulse delivered more on-time than scheduled", index)
    _validate_transition(
        payload.delivered_on_seconds,
        payload.actual_start_active,
        payload.transition_count,
        payload.actual_end_active,
        (payload.frame_end_ms - payload.frame_start_ms) / 1000,
        add,
        index,
    )
    _validate_inhibit(payload.inhibit_reason, lid, manual, safety, add, index)
    if payload.reset_reason is not None:
        count = scheduler_resets.get(payload.result_revision, 0)
        if count == 0:
            add(
                ReplayIssueCode.UNEXPLAINED_INHIBIT,
                "scheduler reset lacks a prior matching scheduler-reset event",
                index,
            )
        else:
            scheduler_resets[payload.result_revision] = count - 1


def _validate_transition(
    on_seconds: float,
    starts_active: bool,
    transitions: int,
    ends_active: bool,
    duration: float,
    add: IssueAdder,
    index: int,
) -> None:
    if on_seconds > duration + _FLOAT_TOLERANCE:
        add(ReplayIssueCode.FRAME_DELIVERY_MISMATCH, "actual on-time exceeds frame duration", index)
    if ends_active is not (starts_active ^ bool(transitions % 2)):
        add(ReplayIssueCode.FRAME_TRANSITION_MISMATCH, "transition parity disagrees with start and end state", index)
    if transitions == 0 and not _close(on_seconds, duration if starts_active else 0.0):
        add(ReplayIssueCode.FRAME_TRANSITION_MISMATCH, "zero-transition delivery disagrees with start state", index)


def _validate_inhibit(
    reason: InhibitReason, lid: bool, manual: bool, safety: bool, add: IssueAdder, index: int
) -> None:
    expected = {InhibitReason.LID_OPEN: lid, InhibitReason.MANUAL_OVERRIDE: manual, InhibitReason.SAFETY: safety}
    if reason in expected and not expected[reason]:
        add(ReplayIssueCode.UNEXPLAINED_INHIBIT, f"{reason.value} inhibition lacks a prior safety event", index)


def _validate_output_source(source: OutputSource, lid: bool, manual: bool, add: IssueAdder, index: int) -> None:
    if source is OutputSource.LID_OPEN and not lid:
        add(ReplayIssueCode.UNEXPLAINED_OUTPUT_SOURCE, "lid output lacks a lid-detected event", index)
    if source is OutputSource.MANUAL_OVERRIDE and not manual:
        add(ReplayIssueCode.UNEXPLAINED_OUTPUT_SOURCE, "manual output lacks a manual-takeover event", index)


def _hybrid_fan_setting(session: SessionPayload, add: IssueAdder) -> bool:
    """A historical header without fan inputs can only support passive fan operation."""
    settings: dict[str, str | int | float | bool] = {}
    for item in session.controller_config:
        if "fan" not in item.key.casefold():
            continue
        if item.key not in ("enable_fan_input", "fan_min_pct", "fan_max_pct", "coast_fan") or item.key in settings:
            add(ReplayIssueCode.ALLOCATION_MISMATCH, "unknown or duplicate Hybrid fan setting", 0)
            return False
        settings[item.key] = item.value
    if not settings and not session.fan_authority:
        return False
    enabled = settings.get("enable_fan_input")
    low = settings.get("fan_min_pct")
    high = settings.get("fan_max_pct")
    coast = settings.get("coast_fan")
    if (
        not isinstance(enabled, bool)
        or isinstance(low, bool)
        or isinstance(high, bool)
        or low != session.fan_min_duty
        or high != session.fan_max_duty
        or not 0 <= session.fan_min_duty <= session.fan_max_duty <= 100
        or (session.fan_authority and (not enabled or not session.fan_pwm_capable))
        or (coast is not None and (not session.fan_authority or not isinstance(coast, float) or not 0 <= coast <= 1))
    ):
        add(ReplayIssueCode.ALLOCATION_MISMATCH, "Hybrid fan configuration disagrees with session", 0)
        return False
    return enabled


def _validate_allocations(
    allocations: dict[int, tuple[int, AllocationPayload]],
    updates: dict[int, tuple[int, UpdatePayload]],
    session: SessionPayload,
    add: IssueAdder,
) -> None:
    hybrid_fan = session.controller is ControllerType.ADAPTIVE_HYBRID and _hybrid_fan_setting(session, add)
    for revision, (index, payload) in allocations.items():
        update = updates.get(revision)
        if update is None:
            add(ReplayIssueCode.MISSING_UPDATE, "allocation cannot join its result revision", index)
            continue
        update_payload = update[1]
        if payload.allocator_revision != ALLOCATOR_REVISION:
            add(
                ReplayIssueCode.UNSUPPORTED_ALLOCATOR,
                f"allocator revision {payload.allocator_revision} is unsupported",
                index,
            )
            continue
        if isinstance(update_payload, (MpcUpdatePayload, AdaptiveHybridUpdatePayload)):
            expected = allocate(
                payload.normalized_combustion_load,
                u_max=payload.u_max,
                fan_min_pct=payload.fan_min_pct,
                fan_max_pct=payload.fan_max_pct,
                enable_fan=payload.fan_enabled,
            )
            if isinstance(update_payload, MpcUpdatePayload):
                command_matches = _close(payload.normalized_combustion_load, update_payload.bounded_firing_load)
            else:
                command_matches = (
                    not payload.mpc_has_fan_authority
                    and 0 <= payload.fan_min_pct <= payload.fan_max_pct <= 100
                    and payload.fan_enabled is hybrid_fan
                    and payload.fan_min_pct == (session.fan_min_duty if hybrid_fan else 0.0)
                    and payload.fan_max_pct == (session.fan_max_duty if hybrid_fan else 0.0)
                    and _close(payload.requested_auger_duty, update_payload.requested_auger_duty)
                    and _optional_close(payload.requested_fan_duty, update_payload.requested_fan_duty)
                )
            matches = (
                command_matches
                and _close(payload.normalized_combustion_load, expected.normalized_combustion_load)
                and _close(payload.requested_auger_duty, expected.auger_duty)
                and _optional_close(payload.requested_fan_duty, expected.fan_duty)
                and payload.auger_clamp_reason is expected.auger_clamp_reason
                and payload.fan_clamp_reason is expected.fan_clamp_reason
            )
        elif isinstance(update_payload, PidSpUpdatePayload):
            if update_payload.raw_output < 0.0:
                expected_clamp = AllocationClampReason.AUGER_MIN
            elif update_payload.raw_output > 1.0:
                expected_clamp = AllocationClampReason.AUGER_MAX
            elif payload.auger_clamp_reason is AllocationClampReason.AUGER_NONFINITE:
                expected_clamp = AllocationClampReason.AUGER_NONFINITE
            else:
                expected_clamp = AllocationClampReason.NONE
            matches = (
                _close(payload.normalized_combustion_load, update_payload.requested_output)
                and _close(payload.requested_auger_duty, update_payload.requested_output)
                and payload.requested_fan_duty is None
                and _close(payload.u_max, 1.0)
                and _close(payload.fan_min_pct, 0.0)
                and _close(payload.fan_max_pct, 0.0)
                and not payload.fan_enabled
                and not payload.mpc_has_fan_authority
                and payload.auger_clamp_reason is expected_clamp
                and payload.fan_clamp_reason is AllocationClampReason.NONE
            )
        else:
            add(ReplayIssueCode.ALLOCATION_MISMATCH, "PID updates cannot join an allocation", index)
            continue
        if not matches:
            add(ReplayIssueCode.ALLOCATION_MISMATCH, "allocation outputs do not reproduce from recorded inputs", index)


def _validate_framed_allocations(
    framed_frames: list[tuple[int, FramedPulseFramePayload]],
    allocations: dict[int, tuple[int, AllocationPayload]],
    add: IssueAdder,
) -> None:
    for index, frame in framed_frames:
        allocation = allocations.get(frame.result_revision)
        if allocation is None:
            continue
        payload = allocation[1]
        if not (
            _close(frame.requested_combustion_load, payload.normalized_combustion_load)
            and _close(frame.requested_auger_duty, payload.requested_auger_duty)
            and _optional_close(frame.requested_fan_duty, payload.requested_fan_duty)
        ):
            add(ReplayIssueCode.FRAME_SCHEDULE_MISMATCH, "framed pulse command differs from joined allocation", index)


def _validate_framed_timeline(framed_frames: list[tuple[int, FramedPulseFramePayload]], add: IssueAdder) -> None:
    latest_end_ms: int | None = None
    for index, frame in sorted(framed_frames, key=lambda item: (item[1].frame_start_ms, item[1].frame_end_ms, item[0])):
        if latest_end_ms is not None and frame.frame_start_ms < latest_end_ms:
            add(ReplayIssueCode.OVERLAPPING_INTERVAL, "framed pulse intervals overlap", index)
        latest_end_ms = frame.frame_end_ms if latest_end_ms is None else max(latest_end_ms, frame.frame_end_ms)


def _manual_overlap(frame: FramedPulseFramePayload, safety_events: list[tuple[int, SafetyEventPayload]]) -> bool:
    """Check the physical interval, not the manual state when a delayed observation arrived."""
    auger = fan = False
    previous_ms = -1
    for _, event in safety_events:
        boundary = event.monotonic_ms
        if event.event not in (SafetyEventType.MANUAL_TAKEOVER, SafetyEventType.MANUAL_RELEASE):
            if event.inhibit_reason is InhibitReason.MANUAL_OVERRIDE and (
                boundary is None or frame.frame_start_ms <= boundary < frame.frame_end_ms
            ):
                return True
            continue
        if boundary is None or boundary < previous_ms:
            return True
        previous_ms = boundary
        if boundary >= frame.frame_end_ms:
            continue
        takeover = event.event is SafetyEventType.MANUAL_TAKEOVER
        if boundary > frame.frame_start_ms or (takeover and boundary == frame.frame_start_ms):
            return True
        if event.manual_fan:
            fan = takeover
        else:
            auger = takeover
    return auger or fan


def _validate_hybrid_observations(
    observations: list[tuple[int, ModelObservationPayload]],
    session: SessionPayload,
    updates: dict[int, tuple[int, UpdatePayload]],
    allocations: dict[int, tuple[int, AllocationPayload]],
    frames: list[tuple[int, FramedPulseFramePayload]],
    safety_events: list[tuple[int, SafetyEventPayload]],
    add: IssueAdder,
) -> set[int]:
    """Join physical intervals, not merely revisions: one command can span several frames."""
    generation = session.role_generation or 0
    digest = session.model_digest
    if generation == 0:
        from controller.model_learning.hybrid_fitting import hybrid_model_digest

        digest = hybrid_model_digest(None)
        if session.model_digest is not None and session.model_digest != digest:
            add(ReplayIssueCode.OBSERVATION_MISMATCH, "generation zero requires the cold Hybrid policy", 0)
    by_start = {frame.frame_start_ms: (index, frame) for index, frame in frames}
    eligible_frames: set[int] = set()
    last_sequence = last_end = -1
    for index, observation in observations:
        if observation.observation_sequence <= last_sequence or observation.frame_start_ms < last_end:
            add(ReplayIssueCode.OBSERVATION_MISMATCH, "duplicate or out-of-order Hybrid observation", index)
        last_sequence = observation.observation_sequence
        last_end = observation.frame_end_ms
        match = by_start.get(observation.frame_start_ms)
        if match is None:
            add(ReplayIssueCode.OBSERVATION_MISMATCH, "Hybrid observation lacks a physical frame", index)
            continue
        frame_index, frame = match
        fan = frame.applied_fan_duty
        requested_fan = frame.requested_fan_duty
        if (
            observation.result_revision != frame.result_revision
            or observation.frame_end_ms != frame.frame_end_ms
            or observation.wall_start_ms != frame.wall_start_ms
            or observation.wall_end_ms != frame.wall_end_ms
            or not _close(observation.scheduled_on_seconds, frame.scheduled_on_seconds)
            or not _close(observation.delivered_on_seconds, frame.delivered_on_seconds)
            or not _close(observation.requested_auger_duty, frame.requested_auger_duty)
            or not _optional_close(observation.actual_fan_duty, None if fan is None else fan / 100)
            or not _optional_close(
                observation.requested_fan_duty, None if requested_fan is None else requested_fan / 100
            )
        ):
            add(ReplayIssueCode.OBSERVATION_MISMATCH, "Hybrid observation differs from physical delivery", index)
        # Rejected rows audit a missing allocation, role mismatch or interrupted
        # frame; they cannot establish authority or count as training delivery.
        if not observation.eligible:
            continue
        eligible_frames.add(frame_index)
        update = updates.get(frame.result_revision)
        allocation = allocations.get(frame.result_revision)
        if (
            update is None
            or allocation is None
            or not update[0] < allocation[0] < min(index, frame_index)
            or update[1].output_source is not OutputSource.CONTROLLER
            or update[1].inhibit_reason is not InhibitReason.NONE
            or observation.manual_override is not False
            or observation.output_source is not OutputSource.CONTROLLER
            or _manual_overlap(frame, safety_events)
            or frame.inhibit_reason is not InhibitReason.NONE
            or frame.stale_command
            or frame.skipped
            or frame.reset_reason is not None
            or fan is None
            or not 0 < fan <= 100
            or observation.actual_fan_duty is None
            or observation.actual_fan_duty <= 0
            or (requested_fan is not None and observation.combined_allocation is None)
        ):
            add(ReplayIssueCode.OBSERVATION_MISMATCH, "Hybrid observation lacks an uninterrupted command", index)
            continue
        command = allocation[1]
        actual_duty = round(frame.delivered_on_seconds * 1_000) / (frame.frame_end_ms - frame.frame_start_ms)
        expected_load = normalized_load_from_auger_duty(actual_duty, u_max=command.u_max)
        clamps = tuple(
            reason
            for reason in (command.auger_clamp_reason, command.fan_clamp_reason)
            if reason is not AllocationClampReason.NONE
        )
        if (
            observation.role_generation != generation
            or observation.model_digest != digest
            or observation.allocator_revision != command.allocator_revision
            or observation.allocation_clamp_reasons != clamps
            or not _close(observation.requested_combustion_load, command.normalized_combustion_load)
            or not _close(observation.allocated_combustion_load, command.normalized_combustion_load)
            or not _close(observation.realized_auger_duty, actual_duty)
            or not _close(observation.realized_combustion_load, expected_load)
            or observation.combined_allocation not in (None, command)
            or observation.baseline_allocation not in (None, command)
        ):
            add(ReplayIssueCode.OBSERVATION_MISMATCH, "Hybrid observation differs from model or allocation", index)
    return eligible_frames


def _validate_physical_segments(
    segments: dict[str, list[tuple[int, TrajectorySegmentTracePayload]]],
    observations: list[tuple[int, ModelObservationPayload]] | list[tuple[int, FramedPulseFramePayload]],
    records: tuple[ControlTraceRecord, ...],
    add: IssueAdder,
) -> None:
    """Join asynchronous segment receipts by physical end, never publication order."""
    # The publisher timestamps each receipt with segment.end_wall_ms. Wall time
    # can jump, so use it only to locate a unique endpoint; measure the prefix
    # on the monotonic timeline already joined to commands and deliveries.
    endpoints: dict[int, tuple[int, int] | None] = {}
    run_length = 0
    previous_end = None
    for end, (_, observation) in enumerate(observations, 1):
        if observation.frame_start_ms != previous_end:
            run_length = 0
        previous_end = observation.frame_end_ms
        if isinstance(observation, FramedPulseFramePayload):
            # Direct PID produces physical frames but has no model or allocator.
            eligible = (
                observation.result_revision > 0
                and not observation.skipped
                and not observation.stale_command
                and observation.inhibit_reason is InhibitReason.NONE
                and observation.reset_reason is None
                and observation.frame_end_ms - observation.frame_start_ms == 20_000
            )
        else:
            eligible = observation.eligible
        if not eligible:
            run_length = 0
            continue
        run_length += 1
        wall_end = observation.wall_end_ms
        if wall_end is not None:
            endpoints[wall_end] = None if wall_end in endpoints else (end, run_length)

    claimed: set[int] = set()
    for receipts in segments.values():
        # Receipts materialize cumulative prefixes. Identical retries and a
        # finalization at the same count do not consume another observation.
        receipts.sort(
            key=lambda row: (row[1].scored_hold_frame_count, row[1].pre_roll_frame_count, row[1].state != "open")
        )
        previous = None
        start = None
        covered = 0
        for index, segment in receipts:
            record = records[index]
            count = segment.scored_hold_frame_count
            if previous is not None:
                prior_index, prior = previous
                if segment == prior and record.ts_ms == records[prior_index].ts_ms:
                    continue
                if (
                    prior.state != "open"
                    or segment.trajectory_session_id != prior.trajectory_session_id
                    or segment.fit_partition_digest != prior.fit_partition_digest
                    or segment.source_trace_digest != prior.source_trace_digest
                    or segment.source_row_digest != prior.source_row_digest
                    or segment.content_digest == prior.content_digest
                    or segment.pre_roll_frame_count < prior.pre_roll_frame_count
                    or (
                        prior.scored_hold_frame_count > 0 and segment.pre_roll_frame_count != prior.pre_roll_frame_count
                    )
                    or (
                        count == prior.scored_hold_frame_count
                        and segment.pre_roll_frame_count == prior.pre_roll_frame_count
                        and (segment.state == "open" or record.ts_ms != records[prior_index].ts_ms)
                    )
                ):
                    add(ReplayIssueCode.TRAJECTORY_MISMATCH, "conflicting Hybrid segment receipts", index)
                    break
            previous = (index, segment)
            # Smoke and carried rollover frames are context, not scored Hold.
            if count == 0:
                continue
            endpoint = endpoints.get(record.ts_ms)
            if endpoint is None or count > endpoint[1]:
                add(ReplayIssueCode.TRAJECTORY_MISMATCH, "Hybrid segment lacks eligible Hold coverage", index)
                break
            end = endpoint[0]
            if start is None:
                start = end - count
            suffix = range(start + covered, end)
            if start != end - count or not claimed.isdisjoint(suffix):
                add(ReplayIssueCode.TRAJECTORY_MISMATCH, "Hybrid segment reuses or shifts scored frames", index)
                break
            claimed.update(suffix)
            covered = count


def _validate_applied_outputs(
    applied: list[tuple[int, AppliedOutputPayload]],
    framed_frames: list[tuple[int, FramedPulseFramePayload]],
    updates: dict[int, tuple[int, UpdatePayload]],
    ordered: tuple[ControlTraceRecord, ...],
    safety_events: list[tuple[int, SafetyEventPayload]],
    add: IssueAdder,
    eligible_frames: set[int] | None,
) -> None:
    previous_end: int | None = None
    terminal_partials: list[int] = []
    for index, payload in applied:
        if payload.interval_end_ms <= payload.interval_start_ms:
            add(ReplayIssueCode.NON_POSITIVE_INTERVAL, "applied-output interval must be positive", index)
        if previous_end is not None and payload.interval_start_ms < previous_end:
            add(ReplayIssueCode.OVERLAPPING_INTERVAL, "applied-output intervals overlap", index)
        previous_end = payload.interval_end_ms
        if payload.result_revision not in updates and not (
            payload.result_revision == 0 and payload.output_source is OutputSource.SEED
        ):
            add(ReplayIssueCode.MISSING_UPDATE, "applied output cannot join its producing result revision", index)
        _validate_applied_source(payload, safety_events, ordered, add, index)
        if not payload.sample_complete:
            if payload.realized_combustion_load is not None:
                add(ReplayIssueCode.INVALID_PARTIAL_OUTPUT, "partial output must omit realized combustion load", index)
            if not _replacement_partial(index, payload, ordered):
                terminal_partials.append(index)
    _reconcile_framed_applied_outputs(applied, framed_frames, add, eligible_frames)
    if len(terminal_partials) > 1:
        for index in terminal_partials[1:]:
            add(ReplayIssueCode.INVALID_PARTIAL_OUTPUT, "only one terminal remainder is allowed", index)
    if terminal_partials:
        partial_index = terminal_partials[0]
        if any(index > partial_index for index, _ in applied) or any(
            index > partial_index for index, _ in updates.values()
        ):
            add(
                ReplayIssueCode.INVALID_PARTIAL_OUTPUT,
                "terminal partial output is followed by another command/output",
                partial_index,
            )


def _replacement_partial(index: int, payload: AppliedOutputPayload, ordered: tuple[ControlTraceRecord, ...]) -> bool:
    current_clock = ordered[index].schema_version >= 10
    if not current_clock and payload.interval_end_ms != ordered[index].ts_ms:
        return False
    manual_replacement = False
    if payload.output_source in (OutputSource.CONTROLLER, OutputSource.MANUAL_OVERRIDE) and index + 1 < len(ordered):
        event = ordered[index + 1]
        manual_replacement = (
            isinstance(event.payload, SafetyEventPayload)
            and (event.payload.monotonic_ms if current_clock else event.ts_ms) == payload.interval_end_ms
            and event.payload.event is SafetyEventType.MANUAL_TAKEOVER
            and not event.payload.manual_fan
        )
    manual_release = False
    if payload.output_source is OutputSource.MANUAL_OVERRIDE and index:
        event = ordered[index - 1]
        manual_release = (
            isinstance(event.payload, SafetyEventPayload)
            and (event.payload.monotonic_ms if current_clock else event.ts_ms) == payload.interval_end_ms
            and event.payload.event is SafetyEventType.MANUAL_RELEASE
            and not event.payload.manual_fan
        )
    lid_replacement = False
    if payload.output_source in (OutputSource.CONTROLLER, OutputSource.LID_OPEN) and index:
        event = ordered[index - 1]
        lid_replacement = (
            isinstance(event.payload, SafetyEventPayload)
            and (event.payload.monotonic_ms if current_clock else event.ts_ms) == payload.interval_end_ms
            and event.payload.event is SafetyEventType.LID_DETECTED
        )
    return manual_replacement or manual_release or lid_replacement


def _validate_applied_source(
    payload: AppliedOutputPayload,
    safety_events: list[tuple[int, SafetyEventPayload]],
    ordered: tuple[ControlTraceRecord, ...],
    add: IssueAdder,
    index: int,
) -> None:
    lid = manual = False
    current_clock = ordered[index].schema_version >= 10
    events = safety_events if current_clock else sorted(safety_events, key=lambda item: ordered[item[0]].ts_ms)
    for event_index, event in events:
        boundary_ms = event.monotonic_ms if current_clock else ordered[event_index].ts_ms
        if (
            event.manual_fan
            or (current_clock and event_index >= index)
            or boundary_ms is None
            or boundary_ms > payload.interval_start_ms
        ):
            continue
        if event.event is SafetyEventType.LID_DETECTED:
            lid = True
        elif event.event is SafetyEventType.LID_CLEARED:
            lid = False
        elif event.event is SafetyEventType.MANUAL_TAKEOVER:
            manual = True
        elif event.event is SafetyEventType.MANUAL_RELEASE:
            manual = False
    if payload.output_source is OutputSource.LID_OPEN and not lid:
        add(ReplayIssueCode.UNEXPLAINED_OUTPUT_SOURCE, "lid interval lacks a lid-detected event at its start", index)
    if payload.output_source is OutputSource.MANUAL_OVERRIDE and not manual:
        add(
            ReplayIssueCode.UNEXPLAINED_OUTPUT_SOURCE,
            "manual interval lacks a manual-takeover event at its start",
            index,
        )


def _reconcile_framed_applied_outputs(
    applied: list[tuple[int, AppliedOutputPayload]],
    framed_frames: list[tuple[int, FramedPulseFramePayload]],
    add: IssueAdder,
    eligible_frames: set[int] | None,
) -> None:
    for frame_index, frame in framed_frames:
        cursor_ms = frame.frame_start_ms
        delivered_on_seconds = 0.0
        incomplete = False
        fan_integral = 0.0
        fan_known = True
        eligible_hybrid = eligible_frames is not None and frame_index in eligible_frames
        for _, payload in applied:
            if (
                payload.result_revision != frame.result_revision
                or payload.output_source is not OutputSource.CONTROLLER
                or payload.interval_end_ms <= cursor_ms
                or payload.interval_start_ms >= frame.frame_end_ms
            ):
                continue
            if payload.interval_start_ms > cursor_ms:
                break
            if eligible_hybrid and (
                payload.interval_start_ms < frame.frame_start_ms or payload.interval_end_ms > frame.frame_end_ms
            ):
                # A mean spanning the boundary cannot identify delivery on either side.
                break
            overlap_end_ms = min(payload.interval_end_ms, frame.frame_end_ms)
            overlap_seconds = (overlap_end_ms - cursor_ms) / 1000
            delivered_on_seconds += payload.realized_auger_duty * overlap_seconds
            incomplete = incomplete or not payload.sample_complete
            if payload.actual_fan_duty is None:
                fan_known = False
            else:
                if eligible_hybrid and not 0 <= payload.actual_fan_duty <= 100:
                    add(ReplayIssueCode.OBSERVATION_MISMATCH, "invalid Hybrid fan delivery percentage", frame_index)
                fan_integral += payload.actual_fan_duty * overlap_seconds
            cursor_ms = overlap_end_ms
            if cursor_ms == frame.frame_end_ms:
                break
        if incomplete:
            if eligible_hybrid:
                add(ReplayIssueCode.OBSERVATION_MISMATCH, "eligible Hybrid frame has partial delivery", frame_index)
            continue
        if cursor_ms != frame.frame_end_ms:
            add(
                ReplayIssueCode.APPLIED_OUTPUT_MISMATCH,
                "framed pulse lacks contiguous same-revision applied-output coverage",
                frame_index,
            )
            continue
        if not _close(delivered_on_seconds, frame.delivered_on_seconds):
            add(
                ReplayIssueCode.APPLIED_OUTPUT_MISMATCH,
                "framed pulse applied duty disagrees with delivered on-time",
                frame_index,
            )
        mean_fan_duty = fan_integral / ((frame.frame_end_ms - frame.frame_start_ms) / 1000) if fan_known else None
        if (eligible_hybrid and (mean_fan_duty is None or mean_fan_duty <= 0)) or not _optional_close(
            mean_fan_duty, frame.applied_fan_duty
        ):
            add(
                ReplayIssueCode.APPLIED_OUTPUT_MISMATCH,
                "framed pulse mean fan disagrees with same-revision applied-output integral",
                frame_index,
            )


def _close(left: float, right: float) -> bool:
    return abs(left - right) <= _FLOAT_TOLERANCE


def _multiple_of(value: float, unit: float) -> bool:
    return unit > 0 and _close(value / unit, round(value / unit))


def _optional_close(left: float | None, right: float | None) -> bool:
    return (left is None and right is None) or (left is not None and right is not None and _close(left, right))
