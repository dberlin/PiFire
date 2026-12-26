"""Contracts for pure, typed control-trace replay validation."""

import json
import sqlite3
from dataclasses import replace
from typing import Any, TypedDict, cast

import pytest

from common.control_trace import (
    TRACE_SCHEMA_VERSION,
    ActuationMode,
    AdaptiveHybridUpdatePayload,
    AllocationPayload,
    AmbientSource,
    AmbientUncertainty,
    AppliedOutputPayload,
    ControllerType,
    ControlTraceRecord,
    FramedPulseFramePayload,
    InhibitReason,
    ModelEventPayload,
    ModelEventType,
    ModelObservationPayload,
    MpcCoastReference,
    MpcFailureState,
    MpcUpdatePayload,
    PidSpUpdatePayload,
    PidUpdatePayload,
    RecorderGapPayload,
    ResultStaleState,
    SafetyEventPayload,
    SafetyEventType,
    SessionPayload,
    TraceEventKind,
    TraceSetting,
    TrajectorySegmentTracePayload,
)
from common.learning_trajectory import (
    TRAJECTORY_OBSERVATION_SCHEMA_VERSION,
    TRAJECTORY_SEGMENT_SCHEMA_VERSION,
    canonical_trajectory_digest,
)
from controller.applied_output import OutputSource
from controller.control_trace_replay import ReplayIssueCode, TraceSelectionError, replay_session, validate_records
from controller.mpc_allocator import ALLOCATOR_REVISION, allocate
from tests.unit.controller._control_trace_fixtures import current_pid_sp_records

_SESSION_ID = "session-1"


class _CommonUpdate(TypedDict):
    monotonic_ms: int
    wall_ms: int
    result_revision: int
    result_age_ms: int
    control_period_seconds: float
    observed_dt_seconds: float
    setpoint: float
    measured_temperature: float
    raw_output: float
    requested_output: float
    actuation_mode: ActuationMode
    prior_requested_auger_duty: float
    prior_realized_auger_duty: float
    requested_fan_duty: float | None
    applied_fan_duty: float | None
    output_source: OutputSource
    inhibit_reason: InhibitReason


def _record(ts_ms, controller, kind, payload, *, session_id=_SESSION_ID):
    return ControlTraceRecord(
        ts_ms=ts_ms,
        session_id=session_id,
        cook_id="cook-1",
        controller=controller,
        event_kind=kind,
        schema_version=TRACE_SCHEMA_VERSION,
        payload=payload,
    )


def _common(
    revision,
    *,
    mode=ActuationMode.FRAMED_PULSE,
    output=0.5,
    requested_fan_duty=None,
    applied_fan_duty=None,
) -> _CommonUpdate:
    return {
        "monotonic_ms": revision * 2_000,
        "wall_ms": revision * 2_000,
        "result_revision": revision,
        "result_age_ms": 0,
        "control_period_seconds": 2.0,
        "observed_dt_seconds": 2.0,
        "setpoint": 225.0,
        "measured_temperature": 220.0,
        "raw_output": output,
        "requested_output": output,
        "actuation_mode": mode,
        "prior_requested_auger_duty": 0.5,
        "prior_realized_auger_duty": 0.5,
        "requested_fan_duty": requested_fan_duty,
        "applied_fan_duty": applied_fan_duty,
        "output_source": OutputSource.CONTROLLER,
        "inhibit_reason": InhibitReason.NONE,
    }


def _pid_session(controller=ControllerType.PID):
    return SessionPayload(
        controller=controller,
        controller_config=(TraceSetting(key="kp", value=1.0),),
        temperature_unit="F",
        control_period_seconds=2.0,
        model_revision=None,
        model_provenance=None,
        pulse_slot_seconds=2.0,
        pulse_frame_seconds=20.0,
        fan_authority=False,
        fan_pwm_capable=False,
        fan_min_duty=0.0,
        fan_max_duty=100.0,
        setpoint=225.0,
        ambient_temperature=70.0,
        software_version="test",
        build_version="1",
    )


def _mpc_session():
    return SessionPayload(
        controller=ControllerType.MPC,
        controller_config=(TraceSetting(key="unused", value=1),),
        temperature_unit="F",
        control_period_seconds=2.0,
        model_revision=1,
        model_provenance="configured",
        pulse_slot_seconds=2.0,
        pulse_frame_seconds=20.0,
        fan_authority=True,
        fan_pwm_capable=True,
        fan_min_duty=40.0,
        fan_max_duty=100.0,
        setpoint=225.0,
        ambient_temperature=70.0,
        software_version="test",
        build_version="1",
    )


def _pid_update(revision=1):
    return PidUpdatePayload(
        **_common(revision),
        error=5.0,
        proportional_term=0.2,
        integral_term=0.2,
        derivative_term=0.1,
        integral_accumulator=0.2,
        integral_clamped=False,
        derivative_input=0.0,
        derivative_state=0.0,
        proportional_band=100.0,
        kp=1.0,
        ki=0.1,
        kd=0.0,
        center=225.0,
        previous_temperature=219.0,
        previous_update_ms=(revision - 1) * 2_000,
    )


def _mpc_update(revision=1, *, mode=ActuationMode.FRAMED_PULSE):
    return MpcUpdatePayload(
        **_common(revision, mode=mode, output=0.5, requested_fan_duty=70.0, applied_fan_duty=70.0),
        state_names=("temperature",),
        state_values=(220.0,),
        disturbance_estimate=0.0,
        model_revision=1,
        model_provenance="configured",
        raw_policy_firing_load=0.5,
        equilibrium_feed_forward=0.45,
        residual_move=0.05,
        bounded_firing_load=0.5,
        policy_kind="net",
        failure_state=MpcFailureState.SUCCESS,
        solve_start_ms=revision * 2_000 - 1,
        solve_end_ms=revision * 2_000,
        deadline_miss_count=0,
        stale=False,
        recovered=False,
        predicted_feasible=True,
        predicted_steady_load=0.5,
        solve_duration_ms=1,
        consecutive_deadline_miss_count=0,
        stale_state=ResultStaleState.FRESH,
    )


def _allocation(revision=1):
    result = allocate(0.5, u_max=0.9, fan_min_pct=40.0, fan_max_pct=100.0, enable_fan=True)
    return AllocationPayload(
        result_revision=revision,
        normalized_combustion_load=result.normalized_combustion_load,
        requested_auger_duty=result.auger_duty,
        requested_fan_duty=result.fan_duty,
        u_max=result.u_max,
        fan_min_pct=result.fan_min_pct,
        fan_max_pct=result.fan_max_pct,
        fan_enabled=result.fan_enabled,
        mpc_has_fan_authority=True,
        auger_clamp_reason=result.auger_clamp_reason,
        fan_clamp_reason=result.fan_clamp_reason,
        allocator_revision=ALLOCATOR_REVISION,
    )


def _applied(revision=1):
    return AppliedOutputPayload(
        result_revision=revision,
        interval_start_ms=2_000,
        interval_end_ms=4_000,
        realized_auger_duty=0.5,
        realized_combustion_load=0.5,
        actual_fan_duty=70.0,
        sample_complete=True,
        output_source=OutputSource.CONTROLLER,
    )


def _pid_records(controller=ControllerType.PID):
    if controller is ControllerType.PID_SP:
        return list(current_pid_sp_records())
    return [
        _record(0, controller, TraceEventKind.SESSION, _pid_session(controller)),
        _record(2_000, controller, TraceEventKind.CONTROL_UPDATE, _pid_update()),
        _record(
            4_000,
            controller,
            TraceEventKind.APPLIED_OUTPUT,
            replace(_applied(), realized_combustion_load=None),
        ),
    ]


def _mpc_framed_records():
    allocation = _allocation()
    frame = FramedPulseFramePayload(
        **cast(
            Any,
            {
                "result_revision": 1,
                "pulse_slot_seconds": 2.0,
                "frame_seconds": 20.0,
                "frame_start_ms": 2_000,
                "frame_end_ms": 22_000,
                "wall_start_ms": 2_000,
                "wall_end_ms": 22_000,
                "requested_combustion_load": 0.5,
                "requested_auger_duty": allocation.requested_auger_duty,
                "credit_before_seconds": 0.0,
                "credit_after_seconds": 0.0,
                "scheduled_on_seconds": 10.0,
                "delivered_on_seconds": 10.0,
                "transition_count": 2,
                "actual_start_active": False,
                "actual_end_active": False,
                "requested_fan_duty": 70.0,
                "applied_fan_duty": 70.0,
                "skipped": False,
                "stale_command": False,
                "inhibit_reason": InhibitReason.NONE,
                "reset_reason": None,
            },
        )
    )
    return [
        _record(0, ControllerType.MPC, TraceEventKind.SESSION, _mpc_session()),
        _record(2_000, ControllerType.MPC, TraceEventKind.CONTROL_UPDATE, _mpc_update(mode=ActuationMode.FRAMED_PULSE)),
        _record(2_000, ControllerType.MPC, TraceEventKind.ALLOCATION, allocation),
        _record(22_000, ControllerType.MPC, TraceEventKind.ACTUATION_FRAME, frame),
        _record(
            22_000,
            ControllerType.MPC,
            TraceEventKind.APPLIED_OUTPUT,
            replace(_applied(), interval_end_ms=22_000),
        ),
    ]


def _hybrid_records(*, fan_enabled=False, fan_authority=False, measured_fan_pct=100.0):
    controller = ControllerType.ADAPTIVE_HYBRID
    header = replace(
        _mpc_session(),
        controller=controller,
        controller_config=(
            TraceSetting(key="enable_fan_input", value=fan_enabled),
            TraceSetting(key="fan_min_pct", value=40.0),
            TraceSetting(key="fan_max_pct", value=100.0),
        ),
        temperature_unit="C",
        ambient_temperature=20.0,
        model_revision=4,
        model_provenance="restored",
        model_digest="b" * 64,
        role_generation=2,
        fan_authority=fan_authority,
    )
    allocation = replace(_allocation(), mpc_has_fan_authority=False)
    if not fan_enabled:
        allocation = replace(allocation, requested_fan_duty=None, fan_enabled=False, fan_min_pct=0.0, fan_max_pct=0.0)
    update = AdaptiveHybridUpdatePayload(
        monotonic_ms=2_000,
        wall_ms=2_000,
        result_revision=1,
        result_age_ms=0,
        control_period_seconds=2.0,
        setpoint=225.0,
        measured_temperature=180.0,
        requested_auger_duty=allocation.requested_auger_duty,
        requested_fan_duty=allocation.requested_fan_duty,
        actuation_mode=ActuationMode.FRAMED_PULSE,
        output_source=OutputSource.CONTROLLER,
        inhibit_reason=InhibitReason.NONE,
    )
    frame = replace(
        _mpc_framed_records()[3].payload,
        requested_fan_duty=allocation.requested_fan_duty,
        applied_fan_duty=measured_fan_pct,
    )
    applied = replace(
        _applied(), interval_end_ms=22_000, actual_fan_duty=measured_fan_pct, realized_combustion_load=0.5 / 0.9
    )
    observation = ModelObservationPayload(
        frame_start_ms=2_000,
        frame_end_ms=22_000,
        wall_start_ms=2_000,
        wall_end_ms=22_000,
        temp_c=185.0,
        setpoint_c=225.0,
        ambient_c=20.0,
        observation_sequence=1,
        probe_valid=True,
        probe_source="chamber",
        ambient_source=AmbientSource.CONFIGURED,
        ambient_uncertainty=AmbientUncertainty.UNMEASURED,
        baseline_combustion_load=0.5,
        calibration_probe_load=0.0,
        requested_combustion_load=0.5,
        allocated_combustion_load=0.5,
        realized_combustion_load=0.5 / 0.9,
        requested_auger_duty=allocation.requested_auger_duty,
        scheduled_on_seconds=10.0,
        delivered_on_seconds=10.0,
        realized_auger_duty=0.5,
        allocator_revision=ALLOCATOR_REVISION,
        allocation_clamp_reasons=(),
        calibration_stage=None,
        calibration_fit=False,
        result_revision=1,
        eligible=True,
        rejection_reasons=(),
        input_variance=0.0,
        input_levels=0,
        effective_updates=0,
        role_generation=2,
        model_digest="b" * 64,
        combined_allocation=allocation,
        requested_fan_duty=0.7 if fan_enabled else None,
        actual_fan_duty=measured_fan_pct / 100,
        output_source=OutputSource.CONTROLLER,
        lid_open=False,
        safety_inhibited=False,
        manual_override=False,
        stale=False,
        skipped=False,
        reset=False,
        continuous=True,
    )
    return [
        _record(0, controller, TraceEventKind.SESSION, header),
        _record(2_000, controller, TraceEventKind.CONTROL_UPDATE, update),
        _record(2_000, controller, TraceEventKind.ALLOCATION, allocation),
        _record(22_000, controller, TraceEventKind.ACTUATION_FRAME, frame),
        _record(22_000, controller, TraceEventKind.APPLIED_OUTPUT, applied),
        _record(22_000, controller, TraceEventKind.MODEL_OBSERVATION, observation),
    ]


def test_hybrid_replay_joins_exact_delivery_and_restored_authority():
    records = _hybrid_records()
    assert validate_records(records).valid
    observation = records[-1]
    for change in (
        {"role_generation": 3},
        {"model_digest": "c" * 64},
        {"frame_start_ms": 2_001, "frame_end_ms": 22_001},
        {"wall_end_ms": 22_001},
        {"scheduled_on_seconds": 11.0},
        {"realized_combustion_load": 0.5},
        {"actual_fan_duty": 0.7},
        {"allocator_revision": ALLOCATOR_REVISION + 1},
    ):
        altered = observation.model_copy(update={"payload": replace(observation.payload, **change)})
        assert not validate_records([*records[:-1], altered]).valid, change
    assert not validate_records([*records, observation]).valid
    assert not validate_records([*records[:3], *records[4:]]).valid
    assert not validate_records([*records[:2], observation, *records[2:-1]]).valid
    output = records[4]
    partial = replace(output.payload, sample_complete=False, realized_combustion_load=None)
    records[4] = output.model_copy(update={"payload": partial})
    assert not validate_records(records).valid


@pytest.mark.parametrize("enabled,authority", [(False, False), (True, False), (True, True)])
def test_hybrid_replay_reconciles_measured_pwm_separately_from_fan_command(enabled, authority):
    records = _hybrid_records(fan_enabled=enabled, fan_authority=authority, measured_fan_pct=60.0)
    output = records[4]
    first = replace(output.payload, interval_end_ms=7_000, actual_fan_duty=30.0)
    second = replace(output.payload, interval_start_ms=7_000, actual_fan_duty=70.0)
    records[4:5] = [
        output.model_copy(update={"payload": first, "ts_ms": 7_000}),
        output.model_copy(update={"payload": second}),
    ]
    restored = [ControlTraceRecord.from_db_row(record.to_db_row()) for record in records]
    assert (report := validate_records(restored)).valid, report.issues
    for change in (
        {"actual_fan_duty": None},
        {"actual_fan_duty": 0.0},
        {"actual_fan_duty": 70.0},
        {"interval_end_ms": 6_999},
        {"result_revision": 2},
    ):
        altered = records[4].model_copy(update={"payload": replace(first, **change)})
        assert not validate_records([*records[:4], altered, *records[5:]]).valid, change


def test_hybrid_replay_rejects_broken_pwm_joins_and_mpc_authority():
    records = _hybrid_records(fan_enabled=True, fan_authority=True, measured_fan_pct=55.0)
    assert validate_records(records).valid
    header = records[0].payload
    assert isinstance(header, SessionPayload)
    allocation = records[2].payload
    for index, change in (
        (0, {"fan_pwm_capable": False}),
        (0, {"fan_max_duty": 90.0}),
        (0, {"controller_config": ()}),
        (0, {"controller_config": (*header.controller_config, TraceSetting(key="fan_enabled", value=True))}),
        (0, {"controller_config": (*header.controller_config, TraceSetting(key="mpc.fan_min_pct", value=40))}),
        (0, {"controller_config": (*header.controller_config[:2], TraceSetting(key="fan_max_pct", value="100"))}),
        (0, {"controller_config": header.controller_config[1:]}),
        (0, {"controller_config": (*header.controller_config, header.controller_config[0])}),
        (
            0,
            {"controller_config": (TraceSetting(key="enable_fan_input", value=False), *header.controller_config[1:])},
        ),
        (1, {"requested_fan_duty": None}),
        (2, {"mpc_has_fan_authority": True}),
        (2, {"fan_min_pct": 50.0, "fan_max_pct": 90.0}),
        (3, {"requested_fan_duty": 55.0}),
        (3, {"applied_fan_duty": 70.0}),
        (4, {"actual_fan_duty": None}),
        (5, {"manual_override": True}),
        (5, {"output_source": OutputSource.MANUAL_OVERRIDE}),
        (5, {"requested_fan_duty": None}),
        (5, {"requested_fan_duty": 0.55}),
        (5, {"actual_fan_duty": 0.7}),
        (5, {"combined_allocation": None}),
        (5, {"baseline_allocation": replace(allocation, mpc_has_fan_authority=True)}),
        (5, {"combined_allocation": replace(allocation, mpc_has_fan_authority=True)}),
    ):
        mutated = records.copy()
        mutated[index] = records[index].model_copy(update={"payload": replace(records[index].payload, **change)})
        assert not validate_records(mutated).valid, (index, change)


@pytest.mark.parametrize("enabled,authority", [(False, False), (True, False), (True, True)])
def test_hybrid_missing_fan_settings_only_support_historical_passive_sessions(enabled, authority):
    records = _hybrid_records(fan_enabled=enabled, fan_authority=authority)
    header = replace(records[0].payload, controller_config=(TraceSetting(key="plateau_trim", value=False),))
    records[0] = records[0].model_copy(update={"payload": header})
    assert validate_records(records).valid is (not enabled and not authority)
    assert validate_records(records[:1]).valid is (not authority)


@pytest.mark.parametrize(
    ("takeover", "release", "valid"),
    [
        (1_000, 2_000, True),
        (1_000, 2_001, False),
        (2_000, 3_000, False),
        (7_000, 8_000, False),
        (21_999, None, False),
        (22_000, None, True),
        (8_000, 7_000, False),
    ],
)
@pytest.mark.parametrize("manual_fan", [False, True])
def test_hybrid_replay_excludes_manual_fan_interventions_by_monotonic_overlap(takeover, release, valid, manual_fan):
    records = _hybrid_records(fan_enabled=True, measured_fan_pct=55.0)
    events = [
        _record(
            42_000,
            ControllerType.ADAPTIVE_HYBRID,
            TraceEventKind.SAFETY_EVENT,
            SafetyEventPayload(event, reason, 1, "manual PWM", monotonic_ms=boundary, manual_fan=manual_fan),
        )
        for event, reason, boundary in (
            (SafetyEventType.MANUAL_TAKEOVER, InhibitReason.MANUAL_OVERRIDE, takeover),
            (SafetyEventType.MANUAL_RELEASE, InhibitReason.NONE, release),
        )
        if boundary is not None
    ]
    report = validate_records([*records[:3], *events, *records[3:]])
    assert report.valid is valid, report.issues
    if not valid:
        assert ReplayIssueCode.OBSERVATION_MISMATCH in {issue.code for issue in report.issues}


def test_hybrid_manual_fan_and_auger_authority_release_independently():
    records = _hybrid_records(fan_enabled=True, measured_fan_pct=55.0)
    events = [
        _record(
            boundary,
            ControllerType.ADAPTIVE_HYBRID,
            TraceEventKind.SAFETY_EVENT,
            SafetyEventPayload(event, InhibitReason.NONE, 1, "manual", monotonic_ms=boundary, manual_fan=fan),
        )
        for event, fan, boundary in (
            (SafetyEventType.MANUAL_TAKEOVER, False, 500),
            (SafetyEventType.MANUAL_TAKEOVER, True, 1_000),
            (SafetyEventType.MANUAL_RELEASE, False, 1_500),
            (SafetyEventType.MANUAL_RELEASE, True, 2_000),
        )
    ]
    assert validate_records([records[0], *events, *records[1:]]).valid
    missing_release = validate_records([records[0], *events[:-1], *records[1:]])
    assert ReplayIssueCode.OBSERVATION_MISMATCH in {issue.code for issue in missing_release.issues}
    duplicate = validate_records([records[0], *events, events[-1], *records[1:]])
    assert ReplayIssueCode.INVALID_SAFETY_TRANSITION in {issue.code for issue in duplicate.issues}


def test_manual_fan_event_never_licenses_a_manual_auger_interval():
    records = _hybrid_records(fan_enabled=True)
    event = _record(
        2_000,
        ControllerType.ADAPTIVE_HYBRID,
        TraceEventKind.SAFETY_EVENT,
        SafetyEventPayload(
            SafetyEventType.MANUAL_TAKEOVER,
            InhibitReason.MANUAL_OVERRIDE,
            1,
            "manual fan",
            monotonic_ms=2_000,
            manual_fan=True,
        ),
    )
    manual = replace(records[4].payload, output_source=OutputSource.MANUAL_OVERRIDE)
    report = validate_records([*records[:3], event, records[4].model_copy(update={"payload": manual})])
    assert ReplayIssueCode.UNEXPLAINED_OUTPUT_SOURCE in {issue.code for issue in report.issues}


@pytest.mark.parametrize(
    ("authority", "coast", "valid"),
    [(True, 0.45, True), (False, 0.4, False), (True, True, False), (True, "0.5", False), (True, 1.1, False)],
)
def test_hybrid_coast_fan_requires_a_bounded_fraction_and_authority(authority, coast, valid):
    records = _hybrid_records(fan_enabled=True, fan_authority=authority)
    header = records[0].payload
    assert isinstance(header, SessionPayload)
    settings = (*header.controller_config, TraceSetting(key="coast_fan", value=coast))
    records[0] = records[0].model_copy(update={"payload": replace(header, controller_config=settings)})
    assert validate_records(records).valid is valid


@pytest.mark.parametrize("start,end", [(1_999, 22_000), (2_000, 22_001)])
def test_hybrid_replay_cannot_use_a_wider_interval_mean_for_a_pwm_frame(start, end):
    records = _hybrid_records(fan_enabled=True, measured_fan_pct=55.0)
    applied = replace(records[4].payload, interval_start_ms=start, interval_end_ms=end)
    records[4] = records[4].model_copy(update={"payload": applied})
    assert ReplayIssueCode.APPLIED_OUTPUT_MISMATCH in {issue.code for issue in validate_records(records).issues}


@pytest.mark.parametrize("measured", [None, 0.0])
def test_hybrid_replay_requires_positive_measured_delivery_even_with_matching_records(measured):
    records = _hybrid_records(fan_enabled=True, measured_fan_pct=70.0)
    for index, field in ((3, "applied_fan_duty"), (4, "actual_fan_duty"), (5, "actual_fan_duty")):
        payload = replace(records[index].payload, **{field: measured})
        records[index] = records[index].model_copy(update={"payload": payload})
    assert ReplayIssueCode.OBSERVATION_MISMATCH in {issue.code for issue in validate_records(records).issues}

    # Missing delivery is still auditable, never eligible training evidence.
    rejected = replace(
        records[5].payload,
        eligible=False,
        rejection_reasons=("fan-delivery-unconfirmed",),
        model_digest=None,
    )
    records[5] = records[5].model_copy(update={"payload": rejected})
    restored = [ControlTraceRecord.from_db_row(record.to_db_row()) for record in records]
    assert (report := validate_records(restored)).valid, report.issues


def test_hybrid_replay_rejects_impossible_applied_percentages_even_when_their_average_matches():
    records = _hybrid_records(fan_enabled=True, measured_fan_pct=60.0)
    output = records[4]
    first = replace(output.payload, interval_end_ms=12_000, actual_fan_duty=101.0)
    second = replace(output.payload, interval_start_ms=12_000, actual_fan_duty=19.0)
    records[4:5] = [
        output.model_copy(update={"payload": first, "ts_ms": 12_000}),
        output.model_copy(update={"payload": second}),
    ]
    assert ReplayIssueCode.OBSERVATION_MISMATCH in {issue.code for issue in validate_records(records).issues}


def test_hybrid_cold_replay_accepts_only_the_cold_profile_identity():
    from controller.model_learning.hybrid_fitting import hybrid_model_digest

    records = _hybrid_records()
    header = replace(
        records[0].payload,
        controller_config=(TraceSetting(key="plateau_trim", value=False),),
        role_generation=None,
        model_digest=None,
        model_revision=None,
        model_provenance=None,
    )
    records[0] = records[0].model_copy(update={"payload": header})
    assert validate_records(records[:-1]).valid
    assert not validate_records(records).valid
    observation = replace(records[-1].payload, role_generation=0, model_digest=hybrid_model_digest(None))
    records[-1] = records[-1].model_copy(update={"payload": observation})
    assert validate_records(records).valid
    wrong_digest = replace(observation, model_digest="a" * 64)
    records[-1] = records[-1].model_copy(update={"payload": wrong_digest})
    assert not validate_records(records).valid


def _hybrid_segment(scored=1, *, pre_roll=0, segment_id="segment", end_ms=22_000, finalized=False):
    payload = TrajectorySegmentTracePayload(
        segment_id=segment_id,
        trajectory_session_id="trajectory",
        trace_session_ids=(_SESSION_ID,),
        cook_id="cook-1",
        segment_schema_version=TRAJECTORY_SEGMENT_SCHEMA_VERSION,
        observation_schema_version=TRAJECTORY_OBSERVATION_SCHEMA_VERSION,
        state="finalized" if finalized else "open",
        source_trace_digest="a" * 64,
        content_digest=canonical_trajectory_digest(
            {"id": segment_id, "pre_roll": pre_roll, "scored": scored, "finalized": finalized}
        ),
        fit_partition_digest="b" * 64,
        source_row_digest="c" * 64,
        pre_roll_frame_count=pre_roll,
        scored_hold_frame_count=scored,
        terminal_break_reason="stop" if finalized else None,
    )
    return _record(end_ms, ControllerType.ADAPTIVE_HYBRID, TraceEventKind.TRAJECTORY_SEGMENT, payload)


def _hybrid_two_frames(*, gap_ms=0):
    records = _hybrid_records()
    frame, applied, observation = records[-3:]
    bounds = {
        "frame_start_ms": 22_000 + gap_ms,
        "frame_end_ms": 42_000 + gap_ms,
        "wall_start_ms": 22_000,
        "wall_end_ms": 42_000,
    }
    return [
        *records,
        _record(42_000, frame.controller, frame.event_kind, replace(frame.payload, **bounds)),
        _record(
            42_000,
            applied.controller,
            applied.event_kind,
            replace(applied.payload, interval_start_ms=22_000 + gap_ms, interval_end_ms=42_000 + gap_ms),
        ),
        _record(
            42_000,
            observation.controller,
            observation.event_kind,
            replace(observation.payload, **bounds, observation_sequence=2),
        ),
    ]


def test_hybrid_replay_counts_only_distinct_scored_prefixes_independent_of_receipt_order():
    records = _hybrid_two_frames()
    pre_roll = _hybrid_segment(0, pre_roll=6, end_ms=2_000)
    first = _hybrid_segment(1, pre_roll=6)
    second = _hybrid_segment(2, pre_roll=6, end_ms=42_000)
    closed = _hybrid_segment(2, pre_roll=6, end_ms=42_000, finalized=True)
    report = validate_records([records[0], closed, pre_roll, *records[1:], second, first, first, closed])
    assert report.valid, report.issues
    assert validate_records([records[0], pre_roll]).valid
    rollover = _hybrid_segment(1, pre_roll=7, segment_id="next", end_ms=42_000)
    assert validate_records([*records, first, rollover]).valid


def test_hybrid_replay_requires_unambiguous_contiguous_eligible_segment_coverage():
    records = _hybrid_records()
    claim = _hybrid_segment()
    rejected = replace(records[-1].payload, eligible=False, model_digest=None, rejection_reasons=("role-mismatch",))
    for invalid in (
        [records[0], claim],
        [*records[:-1], claim],
        [*records[:-1], records[-1].model_copy(update={"payload": rejected}), claim],
        [*records, _hybrid_segment(2)],
        [*records, _hybrid_segment(end_ms=22_001)],
        [*records, claim, _hybrid_segment(segment_id="other")],
        [*_hybrid_two_frames(gap_ms=1), _hybrid_segment(2, end_ms=42_000)],
        [*_hybrid_two_frames(), claim, _hybrid_segment(1, segment_id="other")],
    ):
        assert not validate_records(invalid).valid


def test_hybrid_segment_joins_by_unique_wall_endpoint_but_counts_monotonic_frames():
    records = _hybrid_two_frames()
    for wall_end in (21_000, 22_000):
        for index in (-3, -1):
            payload = replace(records[index].payload, wall_start_ms=1_000, wall_end_ms=wall_end)
            records[index] = records[index].model_copy(update={"payload": payload})
        claim = _hybrid_segment(2, end_ms=wall_end)
        report = validate_records([*records, claim])
        if wall_end == 21_000:
            assert report.valid, report.issues
        else:
            assert [issue.code for issue in report.issues] == [ReplayIssueCode.TRAJECTORY_MISMATCH]


def test_hybrid_replay_rejects_conflicting_receipts_for_the_same_segment():
    records = _hybrid_two_frames()
    claim = _hybrid_segment()
    for change in (
        {"trajectory_session_id": "other"},
        {"fit_partition_digest": "d" * 64},
        {"source_row_digest": "d" * 64},
        {"source_trace_digest": "d" * 64},
        {"content_digest": "d" * 64},
    ):
        altered = claim.model_copy(update={"payload": replace(claim.payload, **change)})
        assert not validate_records([*records, claim, altered]).valid, change
    assert not validate_records([*records, claim, _hybrid_segment(1, end_ms=42_000)]).valid
    assert not validate_records([*records, claim, _hybrid_segment(2, pre_roll=1, end_ms=42_000)]).valid
    closed = _hybrid_segment(finalized=True)
    assert not validate_records([*records, closed, _hybrid_segment(2, end_ms=42_000)]).valid


def _pid_framed_records(controller=ControllerType.PID):
    if controller is ControllerType.PID_SP:
        return list(current_pid_sp_records(include_frame=True))
    pid_records = _pid_records(controller)
    mpc_records = _mpc_framed_records()
    frame = _record(22_000, controller, TraceEventKind.ACTUATION_FRAME, mpc_records[3].payload)
    applied = _record(22_000, controller, TraceEventKind.APPLIED_OUTPUT, mpc_records[4].payload)
    return [*pid_records[:-1], frame, applied]


def test_current_pid_sp_trace_has_current_order_and_valid_replay():
    records = current_pid_sp_records()

    assert tuple(record.event_kind for record in records) == (
        TraceEventKind.SESSION,
        TraceEventKind.CONTROL_UPDATE,
        TraceEventKind.ALLOCATION,
        TraceEventKind.APPLIED_OUTPUT,
    )
    assert validate_records(records).valid


def test_current_pid_sp_completed_frame_uses_production_quantized_delivery():
    records = current_pid_sp_records(raw_demand=0.45, include_frame=True)
    allocation = cast(AllocationPayload, records[2].payload)
    frame = cast(FramedPulseFramePayload, records[3].payload)
    applied = cast(AppliedOutputPayload, records[4].payload)

    assert tuple(record.event_kind for record in records) == (
        TraceEventKind.SESSION,
        TraceEventKind.CONTROL_UPDATE,
        TraceEventKind.ALLOCATION,
        TraceEventKind.ACTUATION_FRAME,
        TraceEventKind.APPLIED_OUTPUT,
    )
    assert allocation.requested_auger_duty == pytest.approx(0.45)
    assert frame.requested_auger_duty == pytest.approx(0.45)
    assert frame.scheduled_on_seconds == pytest.approx(8.0)
    assert frame.delivered_on_seconds == pytest.approx(8.0)
    assert frame.credit_before_seconds == pytest.approx(0.0)
    assert frame.credit_after_seconds == pytest.approx(1.0)
    assert applied.realized_auger_duty == pytest.approx(0.4)
    assert applied.realized_combustion_load == pytest.approx(0.4)
    assert validate_records(records).valid


def test_current_pid_sp_negative_demand_stays_raw_while_all_physical_output_is_zero():
    records = current_pid_sp_records(raw_demand=-0.15963, include_frame=True)
    update = cast(PidSpUpdatePayload, records[1].payload)
    allocation = cast(AllocationPayload, records[2].payload)
    frame = cast(FramedPulseFramePayload, records[3].payload)
    applied = cast(AppliedOutputPayload, records[4].payload)

    assert update.raw_output == pytest.approx(-0.15963)
    assert update.requested_output == pytest.approx(0.0)
    assert update.prior_requested_auger_duty == pytest.approx(0.0)
    assert update.prior_realized_auger_duty == pytest.approx(0.0)
    assert allocation.normalized_combustion_load == pytest.approx(0.0)
    assert allocation.requested_auger_duty == pytest.approx(0.0)
    assert frame.requested_combustion_load == pytest.approx(0.0)
    assert frame.requested_auger_duty == pytest.approx(0.0)
    assert frame.scheduled_on_seconds == pytest.approx(0.0)
    assert frame.delivered_on_seconds == pytest.approx(0.0)
    assert applied.realized_auger_duty == pytest.approx(0.0)
    assert applied.realized_combustion_load == pytest.approx(0.0)
    assert validate_records(records).valid


@pytest.mark.parametrize("records", [_pid_records(), _pid_records(ControllerType.PID_SP), _mpc_framed_records()])
def test_validate_records_accepts_pristine_typed_sessions(records):
    report = validate_records(records)
    assert report.valid
    assert report.session_id == _SESSION_ID
    assert report.controller is records[0].controller
    assert report.issues == ()


@pytest.mark.parametrize("schema_version", [2, 3, 4, 5])
def test_validate_records_accepts_compatible_historical_sessions(schema_version):
    historical_payloads = (
        (
            0,
            "session",
            {
                "payload_type": "session",
                "controller": "pid",
                "controller_config": [{"key": "kp", "value": 1.0}],
                "temperature_unit": "F",
                "control_period_seconds": 2.0,
                "model_revision": None,
                "model_provenance": None,
                "pulse_slot_seconds": 2.0,
                "pulse_frame_seconds": 20.0,
                "fan_authority": False,
                "fan_pwm_capable": False,
                "fan_min_duty": 0.0,
                "fan_max_duty": 100.0,
                "setpoint": 225.0,
                "ambient_temperature": 70.0,
                "software_version": "test",
                "build_version": "1",
            },
        ),
        (
            2_000,
            "control_update",
            {
                "payload_type": "pid_update",
                "monotonic_ms": 2_000,
                "wall_ms": 2_000,
                "result_revision": 1,
                "result_age_ms": 0,
                "control_period_seconds": 2.0,
                "observed_dt_seconds": 2.0,
                "setpoint": 225.0,
                "measured_temperature": 220.0,
                "raw_output": 0.5,
                "requested_output": 0.5,
                "actuation_mode": "framed_pulse",
                "prior_requested_auger_duty": 0.5,
                "prior_realized_auger_duty": 0.5,
                "requested_fan_duty": None,
                "applied_fan_duty": None,
                "output_source": "controller",
                "inhibit_reason": "none",
                "error": 5.0,
                "proportional_term": 0.2,
                "integral_term": 0.2,
                "derivative_term": 0.1,
                "integral_accumulator": 0.2,
                "integral_clamped": False,
                "derivative_input": 0.0,
                "derivative_state": 0.0,
                "proportional_band": 100.0,
                "kp": 1.0,
                "ki": 0.1,
                "kd": 0.0,
                "center": 225.0,
                "previous_temperature": 219.0,
                "previous_update_ms": 0,
            },
        ),
        (
            4_000,
            "applied_output",
            {
                "payload_type": "applied_output",
                "result_revision": 1,
                "interval_start_ms": 2_000,
                "interval_end_ms": 4_000,
                "realized_auger_duty": 0.5,
                "realized_combustion_load": None,
                "actual_fan_duty": 70.0,
                "sample_complete": True,
                "output_source": "controller",
            },
        ),
    )
    records = [
        ControlTraceRecord.model_validate_json(
            json.dumps(
                {
                    "ts_ms": timestamp,
                    "session_id": _SESSION_ID,
                    "cook_id": "cook-1",
                    "controller": "pid",
                    "event_kind": kind,
                    "schema_version": schema_version,
                    "payload": payload,
                }
            )
        )
        for timestamp, kind, payload in historical_payloads
    ]

    report = validate_records(records)

    assert report.valid
    assert ReplayIssueCode.UNSUPPORTED_SCHEMA not in [issue.code for issue in report.issues]


@pytest.mark.parametrize("controller", [ControllerType.PID, ControllerType.PID_SP])
def test_validate_records_accepts_completed_pid_family_framed_frames(controller):
    assert validate_records(_pid_framed_records(controller)).valid


def test_validate_records_checks_frame_allocation_fan_after_a_deferred_allocation():
    records = _mpc_framed_records()
    deferred = [records[0], records[1], records[3], records[2], records[4]]

    assert validate_records(deferred).valid

    mismatched_frame = deferred[2].model_copy(update={"payload": replace(deferred[2].payload, requested_fan_duty=71.0)})
    report = validate_records([*deferred[:2], mismatched_frame, *deferred[3:]])

    assert ReplayIssueCode.FRAME_SCHEDULE_MISMATCH in [issue.code for issue in report.issues]


def test_validate_records_rejects_a_framed_record_owned_by_another_session_controller():
    records = _pid_framed_records()
    mismatched_frame = records[2].model_copy(update={"controller": ControllerType.MPC})

    report = validate_records([records[0], records[1], mismatched_frame, records[3]])

    assert ReplayIssueCode.CONTROLLER_MISMATCH in [issue.code for issue in report.issues]


@pytest.mark.parametrize(
    ("unit", "setpoint", "reference_c", "valid"),
    [
        ("F", 212.0, 100.0, True),
        ("F", 212.0, 100.01, False),
        ("C", 120.0, 119.0, True),
        ("C", 120.0, 120.01, False),
        ("K", 350.0, 100.0, False),
    ],
)
def test_mpc_replay_bounds_native_coast_reference_by_update_not_initial_target(unit, setpoint, reference_c, valid):
    records = _mpc_framed_records()
    session = replace(_mpc_session(), temperature_unit=unit)
    records[0] = _record(0, ControllerType.MPC, TraceEventKind.SESSION, session)
    update = replace(_mpc_update(), setpoint=setpoint, coast_reference=MpcCoastReference(reference_c=reference_c))
    records[1] = _record(2_000, ControllerType.MPC, TraceEventKind.CONTROL_UPDATE, update)

    report = validate_records(records)
    assert report.valid is valid
    if not valid:
        assert [issue.code for issue in report.issues] == [ReplayIssueCode.MPC_COAST_REFERENCE_MISMATCH]


def test_replay_accepts_exactly_one_same_revision_mpc_stale_observation():
    records = _mpc_framed_records()
    fresh = records[1].payload
    stale = replace(
        fresh,
        result_age_ms=10_000,
        stale=True,
        stale_state=ResultStaleState.STALE,
    )
    stale_record = _record(3_000, ControllerType.MPC, TraceEventKind.CONTROL_UPDATE, stale)
    observed = records[:3] + [stale_record] + records[3:]

    assert validate_records(observed).valid

    duplicate_fresh = _record(3_000, ControllerType.MPC, TraceEventKind.CONTROL_UPDATE, fresh)
    repeated_stale = _record(3_001, ControllerType.MPC, TraceEventKind.CONTROL_UPDATE, stale)
    changed_stale = _record(
        3_001,
        ControllerType.MPC,
        TraceEventKind.CONTROL_UPDATE,
        replace(stale, bounded_firing_load=0.6),
    )
    for invalid in (duplicate_fresh, repeated_stale, changed_stale):
        report = validate_records(observed + [invalid])
        assert ReplayIssueCode.NON_MONOTONE_REVISION in [issue.code for issue in report.issues]


def test_validate_records_rejects_overlapping_same_revision_frames_before_reusing_applied_output():
    records = _mpc_framed_records()
    duplicate_frame = _record(22_000, ControllerType.MPC, TraceEventKind.ACTUATION_FRAME, records[3].payload)

    report = validate_records([*records[:4], duplicate_frame, records[4]])

    assert ReplayIssueCode.OVERLAPPING_INTERVAL in [issue.code for issue in report.issues]


def test_validate_records_accepts_adjacent_same_revision_framed_intervals():
    records = _mpc_framed_records()
    adjacent_frame = _record(
        42_000,
        ControllerType.MPC,
        TraceEventKind.ACTUATION_FRAME,
        replace(
            records[3].payload,
            frame_start_ms=22_000,
            frame_end_ms=42_000,
            wall_start_ms=22_000,
            wall_end_ms=42_000,
        ),
    )
    adjacent_output = _record(
        42_000,
        ControllerType.MPC,
        TraceEventKind.APPLIED_OUTPUT,
        replace(records[4].payload, interval_start_ms=22_000, interval_end_ms=42_000),
    )

    assert validate_records([*records, adjacent_frame, adjacent_output]).valid


def test_validate_records_reconciles_framed_delivery_across_feedback_intervals_and_defers_open_tail():
    records = _mpc_framed_records()
    first = replace(_applied(), interval_start_ms=2_000, interval_end_ms=12_000)
    second = replace(_applied(), interval_start_ms=12_000, interval_end_ms=22_000)
    open_tail = replace(_applied(), interval_start_ms=22_000, interval_end_ms=24_000, realized_auger_duty=0.0)
    records = (
        records[:3]
        + [_record(12_000, ControllerType.MPC, TraceEventKind.APPLIED_OUTPUT, first)]
        + [records[3]]
        + [
            _record(22_000, ControllerType.MPC, TraceEventKind.APPLIED_OUTPUT, second),
            _record(24_000, ControllerType.MPC, TraceEventKind.APPLIED_OUTPUT, open_tail),
        ]
    )

    assert validate_records(records).valid


def test_framed_fan_mean_reconciles_intra_frame_changes_not_the_initial_setting():
    records = _mpc_framed_records()
    first = replace(_applied(), interval_start_ms=2_000, interval_end_ms=7_000, actual_fan_duty=100.0)
    second = replace(_applied(), interval_start_ms=7_000, interval_end_ms=22_000, actual_fan_duty=60.0)
    records = [
        *records[:3],
        _record(7_000, ControllerType.MPC, TraceEventKind.APPLIED_OUTPUT, first),
        records[3],
        _record(22_000, ControllerType.MPC, TraceEventKind.APPLIED_OUTPUT, second),
    ]
    assert validate_records(records).valid

    records[4] = records[4].model_copy(update={"payload": replace(records[4].payload, applied_fan_duty=100.0)})
    assert ReplayIssueCode.APPLIED_OUTPUT_MISMATCH in {issue.code for issue in validate_records(records).issues}


def test_validate_records_accepts_queued_earlier_model_event_after_session():
    records = _pid_records()
    session = records[0].model_copy(update={"ts_ms": 2_000})
    restore = _record(
        1_000,
        ControllerType.PID,
        TraceEventKind.MODEL_EVENT,
        ModelEventPayload(ModelEventType.RESTORE, None, "persisted", "queued at setup"),
    )

    assert validate_records([session, restore] + records[1:]).valid


def test_validate_records_preserves_deterministic_issue_order_after_typed_round_trip():
    records = _mpc_framed_records()
    corrupted = records[:3] + [
        _record(
            22_000,
            ControllerType.MPC,
            TraceEventKind.ACTUATION_FRAME,
            replace(records[3].payload, delivered_on_seconds=11.0),
        )
    ]
    round_tripped = [ControlTraceRecord.model_validate_json(record.model_dump_json()) for record in corrupted]
    assert validate_records(corrupted).issues == validate_records(round_tripped).issues


@pytest.mark.parametrize(
    ("records", "code"),
    [
        (
            _mpc_framed_records()
            + [_record(23_000, ControllerType.MPC, TraceEventKind.RECORDER_GAP, RecorderGapPayload(1, 22_000, 23_000))],
            ReplayIssueCode.RECORDER_GAP,
        ),
        (
            _mpc_framed_records()[:2]
            + [
                _record(
                    2_000,
                    ControllerType.MPC,
                    TraceEventKind.ALLOCATION,
                    replace(_allocation(), requested_auger_duty=0.1),
                )
            ]
            + _mpc_framed_records()[3:],
            ReplayIssueCode.ALLOCATION_MISMATCH,
        ),
        (
            _mpc_framed_records()[:3]
            + [
                _record(
                    22_000,
                    ControllerType.MPC,
                    TraceEventKind.ACTUATION_FRAME,
                    replace(_mpc_framed_records()[3].payload, delivered_on_seconds=11.0),
                )
            ],
            ReplayIssueCode.FRAME_DELIVERY_MISMATCH,
        ),
        (
            _pid_records() + [_record(3_000, ControllerType.PID, TraceEventKind.CONTROL_UPDATE, _pid_update())],
            ReplayIssueCode.NON_MONOTONE_REVISION,
        ),
    ],
)
def test_validate_records_reports_each_independent_corruption(records, code):
    assert code in [issue.code for issue in validate_records(records).issues]


def test_validate_records_rejects_mixed_session_and_controller_in_deterministic_order():
    records = _pid_records()
    mixed = records[-1].model_copy(update={"session_id": "other", "controller": ControllerType.MPC})
    report = validate_records(records + [mixed])
    assert [issue.code for issue in report.issues][:2] == [
        ReplayIssueCode.SESSION_ID_MISMATCH,
        ReplayIssueCode.CONTROLLER_MISMATCH,
    ]


def test_validate_records_requires_scheduler_reset_event_for_framed_reset():
    records = _mpc_framed_records()
    reset_frame = replace(
        records[3].payload,
        frame_end_ms=3_000,
        wall_end_ms=3_000,
        delivered_on_seconds=0.0,
        transition_count=0,
        actual_start_active=False,
        actual_end_active=False,
        reset_reason="scheduler reset",
    )
    coverage = _record(
        3_000,
        ControllerType.MPC,
        TraceEventKind.APPLIED_OUTPUT,
        replace(_applied(), interval_end_ms=3_000, realized_auger_duty=0.0),
    )
    without_event = records[:3] + [
        _record(3_000, ControllerType.MPC, TraceEventKind.ACTUATION_FRAME, reset_frame),
        coverage,
    ]
    assert ReplayIssueCode.UNEXPLAINED_INHIBIT in [issue.code for issue in validate_records(without_event).issues]
    reset = _record(
        3_000,
        ControllerType.MPC,
        TraceEventKind.SAFETY_EVENT,
        SafetyEventPayload(
            SafetyEventType.SCHEDULER_RESET, InhibitReason.SAFETY, 1, "scheduler reset", monotonic_ms=3_000
        ),
    )
    assert validate_records(
        records[:3] + [reset, _record(3_000, ControllerType.MPC, TraceEventKind.ACTUATION_FRAME, reset_frame), coverage]
    ).valid


def test_validate_records_requires_safety_event_for_manual_and_allows_recorded_transition():
    records = _pid_records()
    manual = replace(records[-1].payload, output_source=OutputSource.MANUAL_OVERRIDE)
    without_event = records[:-1] + [_record(4_000, ControllerType.PID, TraceEventKind.APPLIED_OUTPUT, manual)]
    assert ReplayIssueCode.UNEXPLAINED_OUTPUT_SOURCE in [issue.code for issue in validate_records(without_event).issues]
    event = _record(
        2_000,
        ControllerType.PID,
        TraceEventKind.SAFETY_EVENT,
        SafetyEventPayload(
            SafetyEventType.MANUAL_TAKEOVER, InhibitReason.MANUAL_OVERRIDE, 1, "manual", monotonic_ms=2_000
        ),
    )
    assert validate_records(
        records[:2]
        + [event]
        + records[2:-1]
        + [_record(4_000, ControllerType.PID, TraceEventKind.APPLIED_OUTPUT, manual)]
    ).valid


def test_validate_records_requires_lid_event_for_lid_output():
    records = _pid_records()
    lid_output = replace(records[-1].payload, output_source=OutputSource.LID_OPEN)
    without_event = records[:-1] + [_record(4_000, ControllerType.PID, TraceEventKind.APPLIED_OUTPUT, lid_output)]
    assert ReplayIssueCode.UNEXPLAINED_OUTPUT_SOURCE in [issue.code for issue in validate_records(without_event).issues]
    detected = _record(
        2_000,
        ControllerType.PID,
        TraceEventKind.SAFETY_EVENT,
        SafetyEventPayload(SafetyEventType.LID_DETECTED, InhibitReason.LID_OPEN, 1, "lid", monotonic_ms=2_000),
    )
    assert validate_records(
        records[:2]
        + [detected]
        + records[2:-1]
        + [_record(4_000, ControllerType.PID, TraceEventKind.APPLIED_OUTPUT, lid_output)]
    ).valid


def test_validate_records_models_terminal_partial_output_and_rejects_interior_partial():
    records = _pid_records()
    terminal = replace(records[-1].payload, sample_complete=False, realized_combustion_load=None)
    assert validate_records(
        records[:-1] + [_record(4_000, ControllerType.PID, TraceEventKind.APPLIED_OUTPUT, terminal)]
    ).valid
    interior = records[:-1] + [_record(3_000, ControllerType.PID, TraceEventKind.APPLIED_OUTPUT, terminal), records[-1]]
    assert ReplayIssueCode.INVALID_PARTIAL_OUTPUT in [issue.code for issue in validate_records(interior).issues]


def test_replay_session_uses_typed_accessor_and_translates_selection_failure(monkeypatch):
    import controller.control_trace_replay as replay

    monkeypatch.setattr(replay, "read_control_trace_session", lambda *_args, **_kwargs: _pid_records())
    assert replay_session(_SESSION_ID, database_path="trace.db").valid
    monkeypatch.setattr(
        replay,
        "read_control_trace_session",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("missing")),
    )
    with pytest.raises(TraceSelectionError, match="session-1"):
        replay_session(_SESSION_ID)


def test_validate_records_accepts_controller_partial_followed_by_manual_takeover():
    records = _pid_records()
    partial = replace(records[-1].payload, sample_complete=False, realized_combustion_load=None)
    takeover = _record(
        4_000,
        ControllerType.PID,
        TraceEventKind.SAFETY_EVENT,
        SafetyEventPayload(
            SafetyEventType.MANUAL_TAKEOVER, InhibitReason.MANUAL_OVERRIDE, 1, "manual", monotonic_ms=4_000
        ),
    )
    replay = records[:-1] + [
        _record(4_000, ControllerType.PID, TraceEventKind.APPLIED_OUTPUT, partial),
        takeover,
        _record(6_000, ControllerType.PID, TraceEventKind.CONTROL_UPDATE, _pid_update(2)),
    ]
    assert validate_records(replay).valid


def test_validate_records_rejects_duplicate_allocation_and_mismatched_cook():
    records = _mpc_framed_records()
    duplicate = _record(2_001, ControllerType.MPC, TraceEventKind.ALLOCATION, _allocation())
    report = validate_records(records[:3] + [duplicate] + records[3:])
    assert ReplayIssueCode.DUPLICATE_ALLOCATION in [issue.code for issue in report.issues]
    wrong_cook = records[-1].model_copy(update={"cook_id": "other-cook"})
    assert ReplayIssueCode.COOK_ID_MISMATCH in [
        issue.code for issue in validate_records(records[:-1] + [wrong_cook]).issues
    ]


def test_replay_session_translates_missing_table_and_corrupt_sqlite(tmp_path):
    missing_table = tmp_path / "empty.db"
    sqlite3.connect(missing_table).close()
    with pytest.raises(TraceSelectionError, match="session-1"):
        replay_session(_SESSION_ID, database_path=missing_table)

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database")
    with pytest.raises(TraceSelectionError, match="session-1"):
        replay_session(_SESSION_ID, database_path=corrupt)


def test_validate_records_reconciles_framed_delivery_by_result_revision():
    framed = _mpc_framed_records()
    wrong_coverage = _record(
        22_000,
        ControllerType.MPC,
        TraceEventKind.APPLIED_OUTPUT,
        replace(_applied(), interval_end_ms=22_000, realized_auger_duty=0.1),
    )
    assert ReplayIssueCode.APPLIED_OUTPUT_MISMATCH in [
        issue.code for issue in validate_records(framed[:4] + [wrong_coverage]).issues
    ]


def test_validate_records_requires_safety_evidence_for_update_fields_and_matching_scheduler_reset():
    records = _pid_records()
    manual_update = _record(
        2_000,
        ControllerType.PID,
        TraceEventKind.CONTROL_UPDATE,
        replace(_pid_update(), output_source=OutputSource.MANUAL_OVERRIDE),
    )
    assert ReplayIssueCode.UNEXPLAINED_OUTPUT_SOURCE in [
        issue.code for issue in validate_records([records[0], manual_update] + records[2:]).issues
    ]

    frame = _mpc_framed_records()[3].payload
    reset = replace(
        frame,
        frame_end_ms=3_000,
        wall_end_ms=3_000,
        delivered_on_seconds=0.0,
        transition_count=0,
        actual_start_active=False,
        actual_end_active=False,
        reset_reason="scheduler reset",
    )
    coverage = _record(
        3_000,
        ControllerType.MPC,
        TraceEventKind.APPLIED_OUTPUT,
        replace(_applied(), interval_end_ms=3_000, realized_auger_duty=0.0),
    )
    framed = _mpc_framed_records()
    wrong_reset = _record(
        3_000,
        ControllerType.MPC,
        TraceEventKind.SAFETY_EVENT,
        SafetyEventPayload(
            SafetyEventType.SCHEDULER_RESET, InhibitReason.SAFETY, 2, "wrong revision", monotonic_ms=3_000
        ),
    )
    assert ReplayIssueCode.UNEXPLAINED_INHIBIT in [
        issue.code
        for issue in validate_records(
            framed[:3]
            + [wrong_reset, _record(3_000, ControllerType.MPC, TraceEventKind.ACTUATION_FRAME, reset), coverage]
        ).issues
    ]


@pytest.mark.parametrize(
    "event, timestamp",
    [
        (SafetyEventType.MANUAL_TAKEOVER, 4_001),
        (SafetyEventType.STOP, 4_000),
    ],
)
def test_validate_records_rejects_partial_without_exact_replacement_boundary(event, timestamp):
    records = _pid_records()
    partial = replace(records[-1].payload, sample_complete=False, realized_combustion_load=None)
    replacement = _record(
        timestamp,
        ControllerType.PID,
        TraceEventKind.SAFETY_EVENT,
        SafetyEventPayload(
            event, InhibitReason.MANUAL_OVERRIDE, 1, "not an exact manual replacement", monotonic_ms=timestamp
        ),
    )
    later_update = _record(6_000, ControllerType.PID, TraceEventKind.CONTROL_UPDATE, _pid_update(2))
    report = validate_records(
        records[:-1]
        + [_record(4_000, ControllerType.PID, TraceEventKind.APPLIED_OUTPUT, partial), replacement, later_update]
    )
    assert ReplayIssueCode.INVALID_PARTIAL_OUTPUT in [issue.code for issue in report.issues]


@pytest.mark.parametrize(
    ("detected", "cleared", "source"),
    [
        (SafetyEventType.MANUAL_TAKEOVER, SafetyEventType.MANUAL_RELEASE, OutputSource.MANUAL_OVERRIDE),
        (SafetyEventType.LID_DETECTED, SafetyEventType.LID_CLEARED, OutputSource.LID_OPEN),
    ],
)
def test_validate_records_uses_source_authority_at_interval_start_after_later_release(detected, cleared, source):
    records = _pid_records()
    open_event = _record(
        2_000,
        ControllerType.PID,
        TraceEventKind.SAFETY_EVENT,
        SafetyEventPayload(detected, InhibitReason.NONE, 1, "start authority", monotonic_ms=2_000),
    )
    release_event = _record(
        3_000,
        ControllerType.PID,
        TraceEventKind.SAFETY_EVENT,
        SafetyEventPayload(cleared, InhibitReason.NONE, 1, "later release", monotonic_ms=3_000),
    )
    historical = replace(records[-1].payload, output_source=source)
    report = validate_records(
        records[:2]
        + [open_event, release_event]
        + records[2:-1]
        + [_record(4_000, ControllerType.PID, TraceEventKind.APPLIED_OUTPUT, historical)]
    )
    assert ReplayIssueCode.UNEXPLAINED_OUTPUT_SOURCE not in [issue.code for issue in report.issues]


def test_validate_records_allows_only_seed_applied_output_without_an_update():
    records = _pid_records()
    seed = replace(
        records[-1].payload,
        result_revision=0,
        interval_start_ms=0,
        interval_end_ms=1_000,
        realized_combustion_load=None,
        output_source=OutputSource.SEED,
    )
    assert validate_records(
        [records[0], _record(1_000, ControllerType.PID, TraceEventKind.APPLIED_OUTPUT, seed)] + records[1:]
    ).valid

    non_seed = replace(seed, output_source=OutputSource.CONTROLLER)
    assert ReplayIssueCode.MISSING_UPDATE in [
        issue.code
        for issue in validate_records(
            [records[0], _record(1_000, ControllerType.PID, TraceEventKind.APPLIED_OUTPUT, non_seed)] + records[1:]
        ).issues
    ]


def test_validate_records_allows_framed_feedback_tail_before_frame_completion():
    records = _mpc_framed_records()[:3] + [
        _record(
            22_000,
            ControllerType.MPC,
            TraceEventKind.APPLIED_OUTPUT,
            replace(_applied(), interval_end_ms=22_000),
        )
    ]

    report = validate_records(records)

    assert report.valid
    assert ReplayIssueCode.APPLIED_OUTPUT_MISMATCH not in [issue.code for issue in report.issues]


def test_validate_records_enforces_optional_seed_lifecycle():
    records = _pid_records()
    seed = replace(
        records[-1].payload,
        result_revision=0,
        interval_start_ms=0,
        interval_end_ms=1_000,
        realized_combustion_load=None,
        output_source=OutputSource.SEED,
    )
    seed_record = _record(1_000, ControllerType.PID, TraceEventKind.APPLIED_OUTPUT, seed)
    model_event = _record(
        500,
        ControllerType.PID,
        TraceEventKind.MODEL_EVENT,
        ModelEventPayload(ModelEventType.RESTORE, None, "persisted", "queued"),
    )
    assert validate_records([records[0], model_event, seed_record] + records[1:]).valid

    incomplete = seed_record.model_copy(update={"payload": replace(seed, sample_complete=False)})
    duplicate = seed_record.model_copy(update={"ts_ms": 1_001})
    late = seed_record.model_copy(update={"ts_ms": 5_000})
    for corrupted in (
        [records[0], incomplete] + records[1:],
        [records[0], seed_record, duplicate] + records[1:],
        records + [late],
    ):
        report = validate_records(corrupted)
        assert ReplayIssueCode.INVALID_SEED_OUTPUT in [issue.code for issue in report.issues]
