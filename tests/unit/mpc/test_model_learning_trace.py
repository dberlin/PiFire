"""Canonical conversion of typed MPC learning traces."""

from __future__ import annotations

from dataclasses import replace

import pytest

from common.control_trace import (
    ActuationMode,
    AllocationClampReason,
    AllocationPayload,
    AmbientSource,
    AmbientUncertainty,
    AppliedOutputPayload,
    ControllerType,
    ControlTraceRecord,
    FramedPulseFramePayload,
    InhibitReason,
    ModelObservationPayload,
    MpcCoastReference,
    MpcFailureState,
    MpcUpdatePayload,
    ResultStaleState,
    SessionPayload,
    TraceEventKind,
    TraceSetting,
)
from common.persistence.control_trace import append_control_trace
from controller.applied_output import OutputSource
from controller.model_learning.trace import TraceSelectionError, calibration_samples, learning_observations
from controller.mpc_allocator import AllocationResult
from controller.mpc_config import DEFAULT_MPC_CONFIG
from controller.update_mpc import _load_trace_calibration, trace_fit_job

_SESSION_ID = "learning-session"


def _session(unit: str = "C") -> ControlTraceRecord:
    return ControlTraceRecord(
        ts_ms=0,
        session_id=_SESSION_ID,
        cook_id="cook",
        controller=ControllerType.MPC,
        event_kind=TraceEventKind.SESSION,
        payload=SessionPayload(
            controller=ControllerType.MPC,
            controller_config=(TraceSetting(key="policy", value="linear-mpc"),),
            temperature_unit=unit,
            control_period_seconds=5.0,
            model_revision=1,
            model_provenance="configured",
            pulse_slot_seconds=2.0,
            pulse_frame_seconds=20.0,
            fan_authority=False,
            fan_pwm_capable=True,
            fan_min_duty=0.0,
            fan_max_duty=1.0,
            setpoint=248.0 if unit == "F" else 120.0,
            ambient_temperature=68.0 if unit == "F" else 20.0,
            software_version="test",
            build_version="test",
        ),
    )


def _update(revision: int = 1, *, temperature: float = 212.0, unit: str = "F") -> ControlTraceRecord:
    return ControlTraceRecord(
        ts_ms=20_000,
        session_id=_SESSION_ID,
        cook_id="cook",
        controller=ControllerType.MPC,
        event_kind=TraceEventKind.CONTROL_UPDATE,
        payload=MpcUpdatePayload(
            monotonic_ms=20_000,
            wall_ms=20_000,
            result_revision=revision,
            result_age_ms=0,
            control_period_seconds=5.0,
            observed_dt_seconds=5.0,
            setpoint=248.0 if unit == "F" else 120.0,
            measured_temperature=temperature,
            raw_output=0.4,
            requested_output=0.4,
            actuation_mode=ActuationMode.FRAMED_PULSE,
            prior_requested_auger_duty=0.2,
            prior_realized_auger_duty=0.2,
            requested_fan_duty=None,
            applied_fan_duty=None,
            output_source=OutputSource.CONTROLLER,
            inhibit_reason=InhibitReason.NONE,
            state_names=("temperature",),
            state_values=(temperature,),
            disturbance_estimate=0.0,
            model_revision=1,
            model_provenance="configured",
            raw_policy_firing_load=0.4,
            equilibrium_feed_forward=0.4,
            residual_move=0.0,
            bounded_firing_load=0.4,
            policy_kind="linear-mpc",
            failure_state=MpcFailureState.SUCCESS,
            solve_start_ms=20_000,
            solve_end_ms=20_000,
            deadline_miss_count=0,
            stale=False,
            recovered=False,
            predicted_feasible=True,
            predicted_steady_load=0.4,
            solve_duration_ms=0,
            consecutive_deadline_miss_count=0,
            stale_state=ResultStaleState.FRESH,
        ),
    )


def _frame(revision: int = 1) -> ControlTraceRecord:
    return ControlTraceRecord(
        ts_ms=20_000,
        session_id=_SESSION_ID,
        cook_id="cook",
        controller=ControllerType.MPC,
        event_kind=TraceEventKind.ACTUATION_FRAME,
        payload=FramedPulseFramePayload(
            result_revision=revision,
            pulse_slot_seconds=2.0,
            frame_seconds=20.0,
            frame_start_ms=0,
            frame_end_ms=20_000,
            wall_start_ms=0,
            wall_end_ms=20_000,
            requested_combustion_load=0.4,
            requested_auger_duty=0.4,
            credit_before_seconds=0.0,
            credit_after_seconds=0.0,
            scheduled_on_seconds=8.0,
            delivered_on_seconds=7.0,
            transition_count=2,
            actual_start_active=False,
            actual_end_active=False,
            requested_fan_duty=None,
            applied_fan_duty=None,
            skipped=False,
            stale_command=False,
            inhibit_reason=InhibitReason.NONE,
            reset_reason=None,
        ),
    )


def _observation(*, temp_c: float = 100.0, ambient_c: float = 20.0) -> ControlTraceRecord:
    return ControlTraceRecord(
        ts_ms=20_000,
        session_id=_SESSION_ID,
        cook_id="cook",
        controller=ControllerType.MPC,
        event_kind=TraceEventKind.MODEL_OBSERVATION,
        payload=ModelObservationPayload(
            frame_start_ms=0,
            frame_end_ms=20_000,
            wall_start_ms=0,
            wall_end_ms=20_000,
            temp_c=temp_c,
            setpoint_c=120.0,
            ambient_c=ambient_c,
            observation_sequence=1,
            probe_valid=True,
            probe_source=None,
            ambient_source=AmbientSource.CONFIGURED,
            ambient_uncertainty=AmbientUncertainty.UNMEASURED,
            baseline_combustion_load=0.4,
            calibration_probe_load=0.0,
            requested_combustion_load=0.4,
            allocated_combustion_load=0.4,
            realized_combustion_load=0.35,
            requested_auger_duty=0.4,
            scheduled_on_seconds=8.0,
            delivered_on_seconds=7.0,
            realized_auger_duty=0.35,
            allocator_revision=0,
            allocation_clamp_reasons=(),
            calibration_stage=None,
            calibration_fit=False,
            result_revision=1,
            eligible=True,
            rejection_reasons=(),
            input_variance=0.01,
            input_levels=3,
            effective_updates=21,
            role_generation=0,
            model_digest="a" * 64,
            output_source=OutputSource.CONTROLLER,
            lid_open=False,
            safety_inhibited=False,
            manual_override=False,
            stale=False,
            skipped=False,
            reset=False,
            continuous=True,
        ),
    )


def _allocation_record(observation: ControlTraceRecord) -> ControlTraceRecord:
    payload = observation.payload
    assert isinstance(payload, ModelObservationPayload)
    return ControlTraceRecord(
        ts_ms=payload.frame_end_ms,
        session_id=_SESSION_ID,
        cook_id="cook",
        controller=ControllerType.MPC,
        event_kind=TraceEventKind.ALLOCATION,
        payload=AllocationPayload(
            result_revision=payload.result_revision,
            u_max=(
                payload.delivered_on_seconds / 20.0 / payload.realized_combustion_load
                if payload.realized_combustion_load > 0.0
                else 1.0
            ),
            normalized_combustion_load=payload.allocated_combustion_load,
            requested_auger_duty=payload.requested_auger_duty,
            requested_fan_duty=payload.requested_fan_duty,
            fan_min_pct=0.0,
            fan_max_pct=1.0,
            fan_enabled=False,
            mpc_has_fan_authority=False,
            auger_clamp_reason=AllocationClampReason.NONE,
            fan_clamp_reason=AllocationClampReason.NONE,
            allocator_revision=payload.allocator_revision,
        ),
    )


def test_exact_observation_requires_one_same_result_allocation() -> None:
    observation = _observation()

    with pytest.raises(TraceSelectionError, match="missing-allocation"):
        learning_observations((_session(), observation))
    with pytest.raises(TraceSelectionError, match="ambiguous-allocation"):
        learning_observations(
            (_session(), _allocation_record(observation), _allocation_record(observation), observation)
        )


def test_calibration_replay_requires_one_same_result_allocation() -> None:
    observation = _observation()
    allocation = _allocation_record(observation)

    samples = calibration_samples((_session(), allocation, observation))

    assert samples[0].combustion_load == pytest.approx(0.35)
    with pytest.raises(TraceSelectionError, match="missing-allocation"):
        calibration_samples((_session(), observation))
    with pytest.raises(TraceSelectionError, match="ambiguous-allocation"):
        calibration_samples((_session(), allocation, allocation, observation))


def test_exact_calibration_scores_each_delivery_at_its_own_endpoint(ds) -> None:
    records = [_session()]
    for revision, delivered_s in enumerate((7.0, 2.0, 8.0, 4.0), start=1):
        observation = _observation(temp_c=90.0 + revision)
        payload = observation.payload
        assert isinstance(payload, ModelObservationPayload)
        start_ms = (revision - 1) * 20_000
        end_ms = revision * 20_000
        observation = observation.model_copy(
            update={
                "ts_ms": end_ms,
                "payload": replace(
                    payload,
                    frame_start_ms=start_ms,
                    frame_end_ms=end_ms,
                    wall_start_ms=start_ms,
                    wall_end_ms=end_ms,
                    observation_sequence=revision,
                    result_revision=revision,
                    delivered_on_seconds=delivered_s,
                    realized_auger_duty=delivered_s / 20.0,
                    realized_combustion_load=delivered_s / 20.0,
                ),
            }
        )
        records.extend((_allocation_record(observation), observation))
    append_control_trace(records)

    times, temperatures, loads, ambient_c, load_precedes_sample = _load_trace_calibration(
        session_id=_SESSION_ID, database_path=ds.DB_PATH
    )
    job = trace_fit_job(
        times,
        temperatures,
        loads,
        T_amb=ambient_c,
        init=DEFAULT_MPC_CONFIG,
        sigma=DEFAULT_MPC_CONFIG["sigma"],
        n_delay=DEFAULT_MPC_CONFIG["n_delay"],
        load_precedes_sample=load_precedes_sample,
    )

    segment = job.segments[0]
    assert segment.hold_anchor_c == 91.0
    assert segment.initial_load == pytest.approx(0.35)
    assert segment.scored_temperature_c.tolist() == [92.0, 93.0, 94.0]
    assert segment.scored_load.tolist() == pytest.approx([0.1, 0.4, 0.2])


def test_exact_observation_rejects_a_coast_reference_above_the_recorded_target() -> None:
    update = _update(unit="F")
    assert isinstance(update.payload, MpcUpdatePayload)
    payload = replace(update.payload, coast_reference=MpcCoastReference(reference_c=120.1))
    observation = _observation()
    records = (
        _session("F"),
        update.model_copy(update={"payload": payload}),
        _allocation_record(observation),
        observation,
    )
    with pytest.raises(TraceSelectionError, match="coast"):
        learning_observations(records)


def test_exact_observation_is_canonical_over_fallback_records() -> None:
    frames = learning_observations(
        (_session("F"), _frame(), _update(), _allocation_record(_observation()), _observation())
    )

    assert len(frames) == 1
    assert frames[0].temp_c == pytest.approx(100.0)
    assert frames[0].ambient_c == pytest.approx(20.0)
    assert frames[0].realized_q == pytest.approx(0.35)


def test_eligible_probe_frame_is_preserved_for_fit_records_with_exact_allocation_join() -> None:
    source = _observation()
    assert isinstance(source.payload, ModelObservationPayload)
    probe = source.model_copy(
        update={
            "payload": replace(
                source.payload,
                probe_source="operator-calibration",
                calibration_probe_load=0.05,
                requested_combustion_load=0.45,
                allocated_combustion_load=0.45,
                realized_combustion_load=0.40,
                calibration_stage="middle",
                calibration_fit=True,
            )
        }
    )

    fit_frames = learning_observations((_session(), _allocation_record(probe), probe))

    assert len(fit_frames) == 1
    assert fit_frames[0].calibration_fit is True
    assert fit_frames[0].calibration_stage == "middle"
    assert fit_frames[0].probe_source == "operator-calibration"
    assert fit_frames[0].realized_q == pytest.approx(0.40)


def test_exact_observation_preserves_calibration_attribution_and_immutable_allocations() -> None:
    source = _observation()
    assert isinstance(source.payload, ModelObservationPayload)
    baseline = AllocationPayload(
        result_revision=1,
        normalized_combustion_load=0.3,
        requested_auger_duty=0.24,
        requested_fan_duty=0.41,
        u_max=0.8,
        fan_min_pct=0.2,
        fan_max_pct=0.9,
        fan_enabled=True,
        mpc_has_fan_authority=True,
        auger_clamp_reason=AllocationClampReason.NONE,
        fan_clamp_reason=AllocationClampReason.FAN_MIN,
        allocator_revision=7,
    )
    combined = replace(
        baseline,
        normalized_combustion_load=0.4,
        requested_auger_duty=0.32,
        requested_fan_duty=0.48,
        auger_clamp_reason=AllocationClampReason.AUGER_MAX,
        fan_clamp_reason=AllocationClampReason.NONE,
        allocator_revision=8,
    )
    attributed = source.model_copy(
        update={
            "payload": replace(
                source.payload,
                baseline_combustion_load=0.3,
                calibration_probe_load=0.1,
                calibration_command_revision=11,
                calibration_command_action="start",
                calibration_cancellation_reason="lid-open",
                baseline_allocation=baseline,
                combined_allocation=combined,
                calibration_status="cancelled",
                cancellation_command_revision=12,
                cancellation_command_action="safety-cancel",
            )
        }
    )

    frame = learning_observations((_session(), _allocation_record(attributed), attributed))[0]

    assert frame.calibration_command_revision == 11
    assert frame.calibration_command_action == "start"
    assert frame.calibration_cancellation_reason == "lid-open"
    assert frame.calibration_status == "cancelled"
    assert frame.cancellation_command_revision == 12
    assert frame.cancellation_command_action == "safety-cancel"
    assert frame.baseline_allocation == AllocationResult(
        normalized_combustion_load=0.3,
        auger_duty=0.24,
        fan_duty=0.41,
        u_max=0.8,
        fan_min_pct=0.2,
        fan_max_pct=0.9,
        fan_enabled=True,
        auger_clamp_reason=AllocationClampReason.NONE,
        fan_clamp_reason=AllocationClampReason.FAN_MIN,
        allocator_revision=7,
    )
    assert frame.combined_allocation == AllocationResult(
        normalized_combustion_load=0.4,
        auger_duty=0.32,
        fan_duty=0.48,
        u_max=0.8,
        fan_min_pct=0.2,
        fan_max_pct=0.9,
        fan_enabled=True,
        auger_clamp_reason=AllocationClampReason.AUGER_MAX,
        fan_clamp_reason=AllocationClampReason.NONE,
        allocator_revision=8,
    )


def test_fahrenheit_and_celsius_fallback_sessions_are_equivalent() -> None:
    fahrenheit = learning_observations((_session("F"), _frame(), _update(temperature=212.0)))
    celsius = learning_observations((_session("C"), _frame(), _update(temperature=100.0, unit="C")))

    assert fahrenheit == celsius


def test_fallback_normalizes_legacy_framed_delivery_to_canonical_q() -> None:
    legacy_frame = _frame().model_copy(
        update={
            "payload": replace(
                _frame().payload,
                requested_combustion_load=0.4,
                requested_auger_duty=0.36,
                scheduled_on_seconds=7.2,
                delivered_on_seconds=3.6,
            )
        }
    )
    canonical_observation = _observation().model_copy(
        update={
            "payload": replace(
                _observation().payload,
                baseline_combustion_load=0.4,
                requested_combustion_load=0.4,
                allocated_combustion_load=0.4,
                realized_combustion_load=0.2,
                scheduled_on_seconds=3.6,
                delivered_on_seconds=3.6,
                requested_auger_duty=0.36,
                realized_auger_duty=0.18,
            )
        }
    )

    replayed = learning_observations((_session("F"), legacy_frame, _update()))
    canonical = learning_observations((_session("F"), _allocation_record(canonical_observation), canonical_observation))

    assert replayed == canonical
    assert replayed[0].realized_q == pytest.approx(0.2)


def test_fallback_replays_measured_delivery_for_zero_requested_frame_after_scale_is_identified() -> None:
    identified_frame = _frame().model_copy(
        update={
            "payload": replace(
                _frame().payload,
                requested_combustion_load=0.4,
                requested_auger_duty=0.36,
                scheduled_on_seconds=3.6,
                delivered_on_seconds=3.6,
            )
        }
    )
    zero_requested_frame = _frame(2).model_copy(
        update={
            "ts_ms": 40_000,
            "payload": replace(
                _frame(2).payload,
                frame_start_ms=20_000,
                frame_end_ms=40_000,
                wall_start_ms=20_000,
                wall_end_ms=40_000,
                requested_combustion_load=0.0,
                requested_auger_duty=0.0,
                scheduled_on_seconds=0.0,
                delivered_on_seconds=1.8,
            ),
        }
    )
    second_update = _update(2).model_copy(
        update={
            "ts_ms": 40_000,
            "payload": replace(
                _update(2).payload,
                monotonic_ms=40_000,
                wall_ms=40_000,
            ),
        }
    )
    canonical_first = _observation().model_copy(
        update={
            "payload": replace(
                _observation().payload,
                baseline_combustion_load=0.4,
                requested_combustion_load=0.4,
                allocated_combustion_load=0.4,
                realized_combustion_load=0.2,
                scheduled_on_seconds=3.6,
                delivered_on_seconds=3.6,
                requested_auger_duty=0.36,
                realized_auger_duty=0.18,
            )
        }
    )
    canonical_second = _observation().model_copy(
        update={
            "ts_ms": 40_000,
            "payload": replace(
                _observation().payload,
                frame_start_ms=20_000,
                frame_end_ms=40_000,
                wall_start_ms=20_000,
                wall_end_ms=40_000,
                baseline_combustion_load=0.0,
                requested_combustion_load=0.0,
                allocated_combustion_load=0.0,
                realized_combustion_load=0.1,
                scheduled_on_seconds=1.8,
                delivered_on_seconds=1.8,
                requested_auger_duty=0.0,
                realized_auger_duty=0.09,
                result_revision=2,
                observation_sequence=2,
            ),
        }
    )

    replayed = learning_observations((_session("F"), identified_frame, _update(), zero_requested_frame, second_update))
    canonical = learning_observations(
        (
            _session("F"),
            _allocation_record(canonical_first),
            canonical_first,
            _allocation_record(canonical_second),
            canonical_second,
        )
    )

    assert replayed == canonical
    assert replayed[1].realized_q == pytest.approx(0.1)


def test_fallback_clamps_legacy_measured_delivery_above_latched_u_max() -> None:
    overdelivered_frame = _frame().model_copy(
        update={
            "payload": replace(
                _frame().payload,
                requested_combustion_load=0.4,
                requested_auger_duty=0.36,
                scheduled_on_seconds=7.2,
                delivered_on_seconds=18.000_002,
            )
        }
    )
    canonical_observation = _observation().model_copy(
        update={
            "payload": replace(
                _observation().payload,
                requested_combustion_load=0.4,
                allocated_combustion_load=0.4,
                realized_combustion_load=1.0,
                scheduled_on_seconds=18.000_002,
                delivered_on_seconds=18.000_002,
                requested_auger_duty=0.36,
                realized_auger_duty=0.9000001,
            )
        }
    )

    replayed = learning_observations((_session("F"), overdelivered_frame, _update()))
    canonical = learning_observations((_session("F"), _allocation_record(canonical_observation), canonical_observation))

    assert replayed == canonical
    assert replayed[0].realized_q == 1.0


@pytest.mark.parametrize(
    ("requested_q", "requested_duty", "delivered_on_s"),
    [
        (0.0, 0.0, 3.6),
        (0.4, 0.5, 3.6),
    ],
    ids=("unidentifiable-zero-request-with-delivery", "inconsistent-u-max"),
)
def test_fallback_rejects_legacy_frames_without_a_valid_input_scale(
    requested_q: float, requested_duty: float, delivered_on_s: float
) -> None:
    frame = _frame().model_copy(
        update={
            "payload": replace(
                _frame().payload,
                requested_combustion_load=requested_q,
                requested_auger_duty=requested_duty,
                scheduled_on_seconds=delivered_on_s,
                delivered_on_seconds=delivered_on_s,
            )
        }
    )

    with pytest.raises(TraceSelectionError):
        learning_observations((_session(), frame, _update()))


def test_fallback_preserves_zero_requested_and_delivered_input() -> None:
    legacy_frame = _frame().model_copy(
        update={
            "payload": replace(
                _frame().payload,
                requested_combustion_load=0.0,
                requested_auger_duty=0.0,
                scheduled_on_seconds=0.0,
                delivered_on_seconds=0.0,
            )
        }
    )
    canonical_observation = _observation().model_copy(
        update={
            "payload": replace(
                _observation().payload,
                baseline_combustion_load=0.0,
                requested_combustion_load=0.0,
                allocated_combustion_load=0.0,
                realized_combustion_load=0.0,
                scheduled_on_seconds=0.0,
                delivered_on_seconds=0.0,
                requested_auger_duty=0.0,
                realized_auger_duty=0.0,
            )
        }
    )

    replayed = learning_observations((_session("F"), legacy_frame, _update()))
    canonical = learning_observations((_session("F"), _allocation_record(canonical_observation), canonical_observation))

    assert replayed == canonical


@pytest.mark.parametrize(
    "records",
    [
        lambda: (_session(), _frame(), _update(), _frame()),
        lambda: (
            _session(),
            _frame(),
            _update().model_copy(
                update={"payload": replace(_update().payload, output_source=OutputSource.MANUAL_OVERRIDE)}
            ),
        ),
        lambda: (
            _session(),
            _frame().model_copy(update={"payload": replace(_frame().payload, frame_end_ms=10_000)}),
            _update(),
        ),
        lambda: (
            _session(),
            _frame(),
            _update(),
            ControlTraceRecord(
                ts_ms=20_001,
                session_id=_SESSION_ID,
                cook_id="cook",
                controller=ControllerType.MPC,
                event_kind=TraceEventKind.APPLIED_OUTPUT,
                payload=AppliedOutputPayload(
                    result_revision=1,
                    interval_start_ms=0,
                    interval_end_ms=20_000,
                    realized_auger_duty=0.4,
                    realized_combustion_load=None,
                    actual_fan_duty=None,
                    sample_complete=False,
                    output_source=OutputSource.CONTROLLER,
                ),
            ),
        ),
        lambda: (_session(), _frame(), _update(), _update()),
        lambda: (
            _session(),
            _frame(),
            _update(),
            _frame().model_copy(
                update={
                    "ts_ms": 60_000,
                    "payload": replace(
                        _frame().payload,
                        result_revision=2,
                        frame_start_ms=40_000,
                        frame_end_ms=60_000,
                        wall_start_ms=40_000,
                        wall_end_ms=60_000,
                    ),
                }
            ),
            _update(2).model_copy(
                update={"ts_ms": 60_000, "payload": replace(_update(2).payload, wall_ms=60_000, monotonic_ms=60_000)}
            ),
        ),
    ],
)
def test_fallback_rejects_ambiguous_or_incomplete_evidence(records) -> None:
    values = records()
    normalized = tuple(
        value
        if isinstance(value, ControlTraceRecord)
        else ControlTraceRecord(
            ts_ms=20_000,
            session_id=_SESSION_ID,
            cook_id="cook",
            controller=ControllerType.MPC,
            event_kind=TraceEventKind.ACTUATION_FRAME,
            payload=value,
        )
        for value in values
    )
    with pytest.raises(TraceSelectionError):
        learning_observations(normalized)


def test_exact_observation_rejects_omitted_gate_or_actuation_evidence() -> None:
    record = _observation().model_copy(update={"payload": replace(_observation().payload, output_source=None)})
    with pytest.raises(TraceSelectionError, match="omits required"):
        learning_observations((_session(), _allocation_record(record), record))


@pytest.mark.parametrize("start_ms", (10_000, 40_000))
def test_exact_observation_sequences_reject_overlap_and_gaps(start_ms: int) -> None:
    first = _observation()
    second = _observation().model_copy(
        update={
            "ts_ms": start_ms + 20_000,
            "payload": replace(
                _observation().payload,
                frame_start_ms=start_ms,
                frame_end_ms=start_ms + 20_000,
                wall_start_ms=start_ms,
                wall_end_ms=start_ms + 20_000,
                result_revision=2,
            ),
        }
    )
    with pytest.raises(TraceSelectionError, match="not contiguous"):
        learning_observations((_session(), _allocation_record(first), first, _allocation_record(second), second))


@pytest.mark.parametrize(
    "replacement",
    [
        {"eligible": False, "rejection_reasons": ("stale",)},
        {"output_source": OutputSource.MANUAL_OVERRIDE},
        {"lid_open": True},
        {"safety_inhibited": True},
        {"manual_override": True},
        {"stale": True},
        {"skipped": True},
        {"reset": True},
        {"continuous": False},
    ],
)
def test_calibration_rejects_exact_observation_gate_evidence(replacement) -> None:
    record = _observation().model_copy(update={"payload": replace(_observation().payload, **replacement)})
    with pytest.raises(TraceSelectionError, match="not eligible"):
        calibration_samples((_session(), record))


def test_learning_replay_preserves_rejected_exact_observations() -> None:
    record = _observation().model_copy(
        update={"payload": replace(_observation().payload, eligible=False, rejection_reasons=("stale",), stale=True)}
    )
    frames = learning_observations((_session(), _allocation_record(record), record))
    assert len(frames) == 1
    assert frames[0].stale is True


def test_exact_observation_rejects_out_of_order_observation_sequence() -> None:
    first = _observation().model_copy(update={"payload": replace(_observation().payload, observation_sequence=1)})
    second = _observation().model_copy(
        update={
            "ts_ms": 40_000,
            "payload": replace(
                _observation().payload,
                frame_start_ms=20_000,
                frame_end_ms=40_000,
                wall_start_ms=20_000,
                wall_end_ms=40_000,
                result_revision=2,
                observation_sequence=0,
            ),
        }
    )

    with pytest.raises(TraceSelectionError, match="sequence"):
        learning_observations((_session(), _allocation_record(first), first, _allocation_record(second), second))
