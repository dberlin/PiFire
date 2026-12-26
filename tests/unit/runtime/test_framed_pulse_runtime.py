from dataclasses import FrozenInstanceError, replace
from typing import cast

import pytest

from common.control_trace import ActuationMode, InhibitReason
from controller.applied_output import FrameFeedbackDisposition, OutputSource
from controller.runtime.actuation_delivery import ActuationDeliveryJournal, DeliveredGrillPlatform
from controller.runtime.framed_pulse import FramedPulseRuntime, FramedPulseSample, PulseControllerState
from controller.runtime.logic.pulse import PulseFrameResult, PulseReason, PulseResetReason
from controller.runtime.state import ControllerState
from grillplat.actuator_capabilities import AugerTiming
from tests.fakes.grill import FakeGrillPlatform


def _runtime(
    *, now: float = 0.0, delivery_journal: ActuationDeliveryJournal | None = None
) -> tuple[FramedPulseRuntime, PulseControllerState]:
    controller = cast(PulseControllerState, ControllerState())
    runtime = FramedPulseRuntime(delivery_journal=delivery_journal)
    runtime.configure(
        ActuationMode.FRAMED_PULSE,
        controller=controller,
        timing=AugerTiming(pulse_s=2, frame_s=20),
        now=now,
        calibration_command_revision=4,
    )
    return runtime, controller


def _sample(
    *,
    temperature: float | None = 212.0,
    role_generation: int = 7,
    acquired_at_s: float | None = 20.0,
) -> FramedPulseSample:
    return FramedPulseSample(
        temperature=temperature,
        setpoint=392.0,
        ambient_c=20.0,
        units="F",
        role_generation=role_generation,
        acquired_at_s=acquired_at_s,
    )


def _frame(
    *,
    start: float = 0.0,
    end: float = 20.0,
    delivered: float = 6.0,
    skipped: bool = False,
    reset_reason: PulseResetReason | None = None,
) -> PulseFrameResult:
    return PulseFrameResult(
        nominal_start_s=start,
        nominal_end_s=start + 20.0,
        ended_at_s=end,
        complete=not skipped and reset_reason is None,
        skipped=skipped,
        latched_request=0.3,
        credit_before_s=0.0,
        credit_after_s=0.0,
        scheduled_on_s=6,
        delivered_on_s=delivered,
        observed_transition_count=2,
        actual_start_on=False,
        actual_end_on=False,
        reset_reason=reset_reason,
    )


def _latch_controller_frame(runtime: FramedPulseRuntime, controller: PulseControllerState) -> None:
    controller.pulse_result_revision = 9
    controller.pulse_requested_duty = 0.3
    controller.pulse_combustion_load = 0.4
    controller.pulse_baseline_combustion_load = 0.25
    controller.pulse_calibration_probe_load = 0.15
    controller.pulse_maximum_duty = 0.5
    controller.pulse_requested_fan_duty = 50.0
    controller.fan_duty = 60.0
    controller.controls_fan = True
    controller.pulse_calibration_command_revision = 12
    controller.pulse_calibration_command_action = "start"
    controller.pulse_calibration_command_generation = 3
    runtime.advance(0.0, True, sample=_sample())


@pytest.mark.parametrize("last_on", [False, True])
def test_observation_gap_does_not_claim_unobserved_delivery(last_on: bool) -> None:
    runtime, controller = _runtime(now=20.0)
    controller.pulse_result_revision = 1
    controller.pulse_requested_duty = 0.35
    runtime.advance(20.0, True, sample=_sample())
    observed = runtime.advance(21.0, last_on, sample=_sample())
    assert observed.delivered_delta_s == 1.0
    assert observed.decision.credit_s == pytest.approx(1.0)
    lost = runtime.invalidate_observation_gap(sample=_sample())
    assert lost.delivered_delta_s == 0.0
    assert lost.decision.delivered_on_s == 1.0
    assert not lost.decision.command_on
    assert lost.decision.credit_s == 0.0
    assert len(lost.completions) == 1
    completion = lost.completions[0]
    assert completion.frame.ended_at_s == 21.0
    assert not completion.frame.complete
    assert completion.inhibit is InhibitReason.SAFETY
    assert completion.frame.reset_reason is PulseResetReason.SAFETY
    assert completion.applied is not None
    assert completion.applied.feedback_disposition is FrameFeedbackDisposition.DISCARDED
    assert not completion.applied.sample_complete
    assert completion.observation is None
    assert lost.feedback is None


def test_observation_gap_retries_preserve_known_delivery_and_feedback_baselines() -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)
    runtime.advance(6.0, False, sample=_sample())
    runtime.advance(20.0, True, sample=_sample())
    runtime.advance(21.0, True, sample=_sample())

    first = runtime.invalidate_observation_gap(sample=_sample())
    repeated = runtime.invalidate_observation_gap(sample=_sample(temperature=300.0))

    assert first.decision.delivered_on_s == 7.0
    assert first.completions[0].frame.delivered_on_s == 1.0
    assert repeated.decision.delivered_on_s == 7.0
    assert repeated.delivered_delta_s == 0.0
    assert repeated.completions == ()
    assert repeated.feedback is None
    assert repeated.decision.command_on is False
    assert repeated.decision.transition is None
    assert repeated.decision.credit_s == 0.0
    assert controller.pulse_metrics_delivered_on_s == 7.0
    assert controller.pulse_feedback_start_s == 20.0
    assert controller.pulse_feedback_delivered_on_s == 6.0


def test_observation_gap_without_active_frame_does_not_create_history() -> None:
    runtime, controller = _runtime(now=35.0)

    result = runtime.invalidate_observation_gap(sample=_sample())

    assert result.completions == ()
    assert result.feedback is None
    assert result.delivered_delta_s == 0.0
    assert result.decision.delivered_on_s == 0.0
    assert result.decision.command_on is False
    assert result.decision.transition is None
    assert result.decision.credit_s == 0.0
    assert runtime.observation_sequence == 0
    assert controller.pulse_feedback_start_s == 35.0


def test_observation_gap_discards_zero_delivery_without_using_resume_temperature() -> None:
    runtime, controller = _runtime(now=20.0)
    controller.pulse_result_revision = 1
    runtime.advance(20.0, False, sample=_sample())
    runtime.advance(21.0, False, sample=_sample())

    result = runtime.invalidate_observation_gap(sample=_sample(temperature=300.0))

    completion = result.completions[0]
    assert completion.frame.ended_at_s == 21.0
    assert completion.frame.delivered_on_s == 0.0
    assert completion.frame.complete is False
    assert completion.observation is None
    assert completion.applied is not None
    assert completion.applied.ratio == 0.0
    assert completion.applied.feedback_disposition is FrameFeedbackDisposition.DISCARDED
    assert completion.applied.sample_complete is False
    assert result.decision.delivered_on_s == 0.0
    assert result.delivered_delta_s == 0.0


def test_observation_gap_at_first_observation_cannot_complete_an_interval() -> None:
    runtime, controller = _runtime(now=20.0)
    controller.pulse_result_revision = 1
    controller.pulse_requested_duty = 0.3
    runtime.advance(20.0, True, sample=_sample())

    result = runtime.invalidate_observation_gap(sample=_sample())

    completion = result.completions[0]
    assert completion.frame.ended_at_s == completion.frame.nominal_start_s == 20.0
    assert completion.frame.complete is False
    assert completion.observation is None
    assert completion.applied is None
    assert result.feedback is None
    assert result.decision.command_on is False
    assert result.decision.delivered_on_s == 0.0
    assert result.delivered_delta_s == 0.0


def test_observation_gap_cancels_latched_calibration_without_relatching_new_result() -> None:
    runtime, controller = _runtime()
    controller.pulse_calibration_status = "active"
    _latch_controller_frame(runtime, controller)
    runtime.advance(1.0, True, sample=_sample())
    controller.pulse_result_revision = 10
    controller.pulse_calibration_command_revision = 13

    result = runtime.invalidate_observation_gap(sample=_sample(role_generation=8))

    completion = result.completions[0]
    assert completion.result_revision == 9
    assert completion.applied is not None
    assert completion.applied.producing_calibration_revision == 12
    assert completion.applied.producing_calibration_generation == 3
    assert completion.observation is None
    assert controller.pulse_frame_calibration_status == "cancelled"
    assert controller.pulse_frame_calibration_cancellation_reason == "safety"
    assert controller.pulse_frame_cancellation_command_action == "safety-cancel"


def test_scheduler_is_absent_until_framed_configuration() -> None:
    runtime = FramedPulseRuntime()

    assert runtime.scheduler is None
    assert runtime.frame_seconds == 0.0
    with pytest.raises(RuntimeError, match="pulse scheduler"):
        runtime.advance(0.0, False, sample=_sample())


def test_configure_initializes_scheduler_and_pulse_controller_state() -> None:
    runtime, controller = _runtime(now=5.0)

    assert runtime.scheduler is not None
    assert runtime.frame_seconds == 20.0
    assert runtime.actuation_mode is ActuationMode.FRAMED_PULSE
    assert controller.pulse_result_revision == -1
    assert controller.pulse_feedback_start_s == 5.0
    assert controller.calibration_command_revision == 4


def test_advance_latches_request_and_returns_immutable_transition_before_dispatch() -> None:
    runtime, controller = _runtime()
    controller.pulse_result_revision = 2
    controller.pulse_requested_duty = 0.9

    result = runtime.advance(2.0, False, sample=_sample())

    assert result.decision.reason is PulseReason.FRAME_STARTED
    assert result.decision.transition is not None
    assert result.decision.transition.command_on is True
    assert result.completions == ()
    assert result.feedback is not None
    assert result.feedback.applied.producing_result_revision == 2
    with pytest.raises(FrozenInstanceError):
        result.delivered_delta_s = 1.0  # type: ignore[misc]


def test_completed_frame_uses_latched_maximum_duty_realized_duty_and_role_generation() -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)
    runtime.advance(6.0, False, sample=_sample())
    controller.pulse_result_revision = 10
    controller.pulse_requested_duty = 0.9
    controller.pulse_maximum_duty = 1.0

    result = runtime.advance(20.0, False, sample=_sample(role_generation=8))

    assert len(result.completions) == 1
    completion = result.completions[0]
    assert completion.applied is not None
    assert completion.applied.ratio == pytest.approx(6.0 / 20.0)
    assert completion.applied.requested == 0.3
    assert completion.realized_combustion_load == pytest.approx((6.0 / 20.0) / 0.5)
    assert completion.observation is not None
    assert completion.observation.realized_auger_duty == pytest.approx(6.0 / 20.0)
    assert completion.observation.realized_q == pytest.approx((6.0 / 20.0) / 0.5)
    assert completion.observation.temp_c == pytest.approx(100.0)
    assert completion.observation.setpoint_c == pytest.approx(200.0)
    assert completion.observation.role_generation == 7


def test_completed_frame_preserves_result_and_calibration_identity() -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)
    runtime.advance(6.0, False, sample=_sample())

    completion = runtime.advance(20.0, False, sample=_sample()).completions[0]

    assert completion.applied is not None
    assert completion.applied.producing_result_revision == 9
    assert completion.applied.producing_calibration_revision == 12
    assert completion.applied.producing_calibration_action == "start"
    assert completion.applied.producing_calibration_generation == 3
    assert completion.observation is not None
    assert completion.observation.result_revision == 9
    assert completion.observation.calibration_command_revision == 12
    assert completion.observation.calibration_command_action == "start"


def test_complete_frame_suppresses_duplicate_observation_identity() -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)
    frame = _frame()

    first = runtime.complete_frame(frame, sample=_sample(), inhibit=InhibitReason.NONE)
    duplicate = runtime.complete_frame(frame, sample=_sample(), inhibit=InhibitReason.NONE)

    assert first.observation is not None
    assert first.frame_key == (0, 20_000)
    assert duplicate.observation is None
    assert duplicate.duplicate is True


def test_reset_keeps_running_interval_latch_when_current_request_changes() -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)
    runtime.advance(6.0, False, sample=_sample())
    controller.pulse_result_revision = 10
    controller.pulse_requested_duty = 0.8
    controller.pulse_combustion_load = 0.9
    controller.pulse_baseline_combustion_load = 0.7

    result = runtime.reset(
        PulseResetReason.SAFETY,
        10.0,
        InhibitReason.SAFETY,
        actual_auger_on=False,
        sample=_sample(),
        terminal_feedback=True,
    )

    assert len(result.completions) == 1
    completion = result.completions[0]
    assert completion.result_revision == 9
    assert completion.requested_combustion_load == pytest.approx(0.4)
    assert completion.frame.latched_request == pytest.approx(0.3)
    assert completion.observation is not None
    assert completion.observation.result_revision == 9
    assert completion.observation.requested_q == pytest.approx(0.4)
    assert completion.observation.requested_auger_duty == pytest.approx(0.3)


def test_reset_at_frame_boundary_keeps_prior_credit_with_prior_identity() -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)
    runtime.advance(6.0, False, sample=_sample())
    controller.pulse_result_revision = 10
    controller.pulse_requested_duty = 0.8
    controller.pulse_combustion_load = 0.9
    controller.pulse_baseline_combustion_load = 0.7

    result = runtime.reset(
        PulseResetReason.SAFETY,
        20.0,
        InhibitReason.SAFETY,
        actual_auger_on=False,
        sample=_sample(),
        terminal_feedback=True,
        cancellation_reason="stale_result",
    )

    assert len(result.completions) == 2
    completed, boundary_reset = result.completions
    assert completed.result_revision == 9
    assert completed.frame.delivered_on_s == pytest.approx(6.0)
    assert completed.requested_combustion_load == pytest.approx(0.4)
    assert completed.observation is not None
    assert completed.observation.requested_q == pytest.approx(0.4)
    assert completed.observation.requested_auger_duty == pytest.approx(0.3)
    assert boundary_reset.result_revision == 10
    assert boundary_reset.observation is None
    assert boundary_reset.frame.delivered_on_s == 0.0


@pytest.mark.parametrize("temperature", [float("nan"), float("inf"), -float("inf")])
@pytest.mark.parametrize("reset", [False, True])
def test_nonfinite_samples_preserve_feedback_but_never_train(temperature: float, reset: bool) -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)
    runtime.advance(6.0, False, sample=_sample())
    sample = _sample(temperature=temperature)
    if reset:
        result = runtime.reset(
            PulseResetReason.SAFETY,
            10.0,
            InhibitReason.SAFETY,
            actual_auger_on=False,
            sample=sample,
            terminal_feedback=True,
        )
    else:
        result = runtime.advance(20.0, False, sample=sample)
    (completion,) = result.completions
    assert completion.observation is None and completion.missing_observation_reason == "missing-temperature"
    assert completion.applied is not None and completion.frame.delivered_on_s == 6
    assert completion.frame.complete is not reset


@pytest.mark.parametrize("terminal_feedback", [False, True])
def test_reset_returns_interrupted_observation_with_optional_terminal_feedback(terminal_feedback: bool) -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)
    runtime.advance(6.0, False, sample=_sample())

    result = runtime.reset(
        PulseResetReason.SAFETY,
        10.0,
        InhibitReason.SAFETY,
        actual_auger_on=True,
        sample=_sample(),
        terminal_feedback=terminal_feedback,
        cancellation_reason="stale_result",
    )

    interrupted = result.completions[-1]
    assert interrupted.frame.reset_reason is PulseResetReason.SAFETY
    assert interrupted.observation is not None
    assert interrupted.observation.reset is True
    assert (interrupted.applied is not None) is terminal_feedback
    if interrupted.applied is not None:
        assert interrupted.applied.feedback_disposition is FrameFeedbackDisposition.DISCARDED
        assert interrupted.applied.producing_calibration_revision == 12
    assert runtime.scheduler is not None
    assert runtime.scheduler.advance(0.3, 11.0, False).reset_reason is PulseResetReason.SAFETY


@pytest.mark.parametrize(
    ("inhibit", "reset_reason", "stale", "expected_source", "lid", "manual", "safety"),
    [
        (InhibitReason.LID_OPEN, PulseResetReason.LID, False, "lid_open", True, False, False),
        (
            InhibitReason.MANUAL_OVERRIDE,
            PulseResetReason.MANUAL,
            False,
            "manual_override",
            False,
            True,
            False,
        ),
        (InhibitReason.SAFETY, PulseResetReason.SAFETY, False, "unknown", False, False, True),
        (InhibitReason.STALE_COMMAND, None, True, "controller", False, False, False),
    ],
)
def test_completed_frame_encodes_inhibit_source_and_disposition(
    inhibit: InhibitReason,
    reset_reason: PulseResetReason | None,
    stale: bool,
    expected_source: str,
    lid: bool,
    manual: bool,
    safety: bool,
) -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)
    controller.pulse_frame_stale_command = stale

    completion = runtime.complete_frame(
        _frame(reset_reason=reset_reason),
        sample=_sample(),
        inhibit=inhibit,
        terminal_feedback=reset_reason is not None,
        feedback_source=(
            OutputSource.LID_OPEN if lid else OutputSource.MANUAL_OVERRIDE if manual else OutputSource.CONTROLLER
        ),
    )

    assert completion.observation is not None
    assert completion.observation.output_source == expected_source
    assert completion.observation.lid_open is lid
    assert completion.observation.manual_override is manual
    assert completion.observation.safety_inhibited is safety
    assert completion.observation.stale is stale
    assert completion.observation.continuous is False
    if reset_reason is not None:
        assert completion.applied is not None
        assert completion.applied.feedback_disposition is FrameFeedbackDisposition.DISCARDED


def _live_regime_runtime() -> tuple[FramedPulseRuntime, PulseControllerState]:
    """A framed pulse runtime carrying ordinary, uninhibited controller output."""
    runtime, controller = _runtime()
    controller.pulse_result_revision = 9
    controller.pulse_requested_duty = 0.3
    controller.pulse_combustion_load = 0.3
    controller.pulse_baseline_combustion_load = 0.3
    controller.pulse_maximum_duty = 1.0
    return runtime, controller


# Real 20-second frame boundaries with the control loop's measured ~5.01-second
# tick, so every frame closes on the first tick past its boundary.
_LIVE_TICKS_S = (
    0.0,
    5.001,
    10.006,
    15.014,
    20.243,
    25.255,
    30.259,
    35.268,
    40.271,
    45.284,
    50.293,
    55.307,
    60.319,
)


def test_live_regime_completed_frames_are_continuous_repository_observations() -> None:
    runtime, _controller = _live_regime_runtime()

    observations = [
        completion.observation
        for tick in _LIVE_TICKS_S
        for completion in runtime.advance(tick, False, sample=_sample(acquired_at_s=tick)).completions
        if completion.observation is not None
    ]

    assert len(observations) == 3
    for observation in observations:
        assert observation.output_source == "controller"
        assert not observation.lid_open
        assert not observation.manual_override
        assert not observation.safety_inhibited
        assert not observation.stale
        assert not observation.skipped
        assert not observation.reset
        assert observation.continuous is True


def test_crossed_boundaries_keep_contiguous_learning_without_delaying_feedback() -> None:
    runtime, controller = _live_regime_runtime()
    controller.pulse_requested_duty = 0.0
    runtime.advance(0.0, False, sample=_sample(acquired_at_s=0.0))
    observations = []
    for end in range(20, 201, 20):
        completed = runtime.advance(end + 0.1, False, sample=_sample(acquired_at_s=end - 0.01))
        completion = completed.completions[0]
        assert completion.observation is None
        assert completion.applied is not None
        assert completion.applied.timestamp == end
        assert completion.applied.sample_complete is True
        assert completion.frame.ended_at_s == end
        waiting = runtime.advance(end + 0.15, False, sample=_sample(acquired_at_s=end - 0.01))
        assert waiting.observations == ()
        ready = runtime.advance(end + 0.2, False, sample=_sample(temperature=230.0, acquired_at_s=end + 0.15))
        observations.extend(ready.observations)
        assert ready.completions == ()
        again = runtime.advance(end + 0.3, False, sample=_sample(acquired_at_s=end + 0.25))
        assert again.observations == ()
    assert [(item.frame_start_s, item.frame_end_s) for item in observations] == [
        (0.0, 20.0),
        (20.0, 40.0),
        (40.0, 60.0),
        (60.0, 80.0),
        (80.0, 100.0),
        (100.0, 120.0),
        (120.0, 140.0),
        (140.0, 160.0),
        (160.0, 180.0),
        (180.0, 200.0),
    ]
    assert [item.observation_sequence for item in observations] == list(range(1, 11))
    assert all(item.continuous and item.temp_c == 110.0 for item in observations)
    assert all(item.delivered_on_s == 0.0 for item in observations)


@pytest.mark.parametrize(
    "sample, now",
    [
        (_sample(temperature=None, acquired_at_s=20.2), 20.3),
        (_sample(temperature=float("nan"), acquired_at_s=20.2), 20.3),
        (_sample(acquired_at_s=None), 20.3),
        (_sample(acquired_at_s=float("nan")), 20.3),
        (_sample(acquired_at_s=21.0), 20.3),
        (_sample(acquired_at_s=40.0), 40.0),
        (_sample(acquired_at_s=20.2), 40.0),
        (_sample(role_generation=8, acquired_at_s=20.2), 20.3),
        (replace(_sample(acquired_at_s=20.2), units="C"), 20.3),
        (replace(_sample(acquired_at_s=20.2), setpoint=300.0), 20.3),
        (replace(_sample(acquired_at_s=20.2), ambient_c=30.0), 20.3),
    ],
)
def test_pending_observation_rejects_missing_late_or_incompatible_samples(sample, now) -> None:
    runtime, controller = _live_regime_runtime()
    controller.pulse_requested_duty = 0.0
    runtime.advance(0.0, False, sample=_sample(acquired_at_s=0.0))
    runtime.advance(20.1, False, sample=_sample(acquired_at_s=19.9))
    result = runtime.advance(now, False, sample=sample)
    assert len(result.observations) == 1
    assert result.observations[0].frame_end_s == 20.0
    assert result.observations[0].continuous is False
    assert result.observations[0].temp_c == 100.0
    later = runtime.advance(now + 0.1, False, sample=_sample(acquired_at_s=now + 0.1))
    assert all(item.frame_end_s != 20.0 for item in later.observations)


@pytest.mark.parametrize("gap", [False, True])
def test_pending_observation_cannot_cross_reset_or_unknown_interval(gap) -> None:
    runtime, controller = _live_regime_runtime()
    controller.pulse_requested_duty = 0.0
    runtime.advance(0.0, False, sample=_sample(acquired_at_s=0.0))
    runtime.advance(20.1, False, sample=_sample(acquired_at_s=19.9))
    sample = _sample(acquired_at_s=20.2)
    if gap:
        result = runtime.invalidate_observation_gap(sample=sample)
    else:
        result = runtime.reset(
            PulseResetReason.MODE_CHANGE,
            20.2,
            InhibitReason.NONE,
            actual_auger_on=False,
            sample=sample,
            terminal_feedback=True,
        )
    assert result.observations[0].frame_end_s == 20.0
    assert result.observations[0].continuous is False
    resumed = runtime.advance(20.3, False, sample=_sample(acquired_at_s=20.3))
    assert resumed.observations == ()


@pytest.mark.parametrize("acquired_at_s, continuous", [(9.9, False), (10.05, True), (None, False)])
@pytest.mark.parametrize("reset", [False, True])
def test_frame_boundary_uses_acquisition_not_scheduler_time(acquired_at_s, continuous, reset):
    controller = cast(PulseControllerState, ControllerState())
    runtime = FramedPulseRuntime()
    runtime.configure(
        ActuationMode.FRAMED_PULSE,
        controller=controller,
        timing=AugerTiming(pulse_s=2, frame_s=10),
        now=0.0,
    )
    controller.pulse_result_revision = 1
    controller.pulse_requested_duty = 0.0
    controller.pulse_combustion_load = 0.3
    runtime.advance(0.0, False, sample=_sample(acquired_at_s=0.0))
    sample = _sample(acquired_at_s=acquired_at_s)
    if reset:
        result = runtime.reset(
            PulseResetReason.MODE_CHANGE,
            10.1,
            InhibitReason.NONE,
            actual_auger_on=False,
            sample=sample,
            terminal_feedback=True,
        )
    else:
        result = runtime.advance(10.1, False, sample=sample)
    if not reset and acquired_at_s == 9.9:
        assert result.completions[0].observation is None
        ready = runtime.advance(10.2, False, sample=_sample(temperature=230.0, acquired_at_s=10.15))
        assert ready.observations[0].continuous is True
        assert ready.observations[0].temp_c == 110.0
        assert ready.observations[0].frame_end_s == 10.0
        return
    observation = result.completions[0].observation
    assert observation is not None
    assert observation.frame_end_s == 10.0
    assert observation.continuous is continuous


def test_a_sample_taken_before_the_frame_ended_is_discontinuous() -> None:
    runtime, controller = _live_regime_runtime()
    _latch_controller_frame(runtime, controller)

    completion = runtime.complete_frame(
        _frame(),
        sample=_sample(acquired_at_s=19.5),
        inhibit=InhibitReason.NONE,
    )

    assert completion.observation is not None
    assert completion.observation.continuous is False


def test_a_sample_a_whole_frame_late_is_discontinuous() -> None:
    runtime, controller = _live_regime_runtime()
    _latch_controller_frame(runtime, controller)

    completion = runtime.complete_frame(
        _frame(),
        sample=_sample(acquired_at_s=40.0),
        inhibit=InhibitReason.NONE,
    )

    assert completion.observation is not None
    assert completion.observation.continuous is False


def test_report_feedback_tracks_realized_duty_without_dispatching() -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)

    feedback = runtime.report_feedback(
        10.0,
        4.0,
        source=OutputSource.CONTROLLER,
        disposition=FrameFeedbackDisposition.PROGRESS,
    )

    assert feedback is not None
    assert feedback.applied.ratio == pytest.approx(0.4)
    assert feedback.applied.requested == 0.3
    assert feedback.realized_combustion_load == pytest.approx(0.8)
    assert controller.pulse_feedback_start_s == 10.0
    assert controller.pulse_feedback_delivered_on_s == 4.0


def test_runtime_error_and_edge_branches() -> None:
    runtime = FramedPulseRuntime()
    with pytest.raises(RuntimeError):
        _ = runtime.actuation_mode
    with pytest.raises(RuntimeError):
        runtime.latch(0)
    with pytest.raises(ValueError):
        runtime.configure(
            cast(ActuationMode, "continuous"),
            controller=cast(PulseControllerState, ControllerState()),
            timing=AugerTiming(pulse_s=2, frame_s=20),
            now=0.0,
        )

    runtime, controller = _runtime()
    assert runtime.actuation_mode is ActuationMode.FRAMED_PULSE
    runtime.latch(4)
    assert runtime.observation_sequence == 0
    assert runtime.report_feedback(0.0, 0.0, source=OutputSource.CONTROLLER) is None

    controller.pulse_feedback_start_s = None
    assert runtime.report_feedback(12.0, 0.0, source=OutputSource.CONTROLLER) is None
    assert runtime.report_feedback(12.0, 0.0, source=OutputSource.CONTROLLER) is None


def test_reset_and_completion_edge_branches() -> None:
    runtime, controller = _runtime()
    no_frame = runtime.reset(
        PulseResetReason.SAFETY,
        0.0,
        InhibitReason.SAFETY,
        actual_auger_on=False,
        sample=_sample(),
        terminal_feedback=False,
        report_feedback=True,
    )
    assert len(no_frame.completions) == 1

    controller.pulse_result_revision = 1
    controller.pulse_requested_duty = 0.3
    runtime.advance(0.0, False, sample=_sample())
    runtime.advance(20.0, False, sample=_sample())
    completed = runtime.reset(
        PulseResetReason.SAFETY,
        20.0,
        InhibitReason.SAFETY,
        actual_auger_on=False,
        sample=_sample(),
        terminal_feedback=False,
        report_feedback=True,
    )
    assert completed.completions

    missing_frame = replace(_frame(), nominal_start_s=40.0, nominal_end_s=60.0, ended_at_s=60.0)
    missing = runtime.complete_frame(
        missing_frame,
        sample=replace(_sample(), temperature=None),
        inhibit=InhibitReason.NONE,
    )
    duplicate_gap = runtime.complete_frame(
        missing_frame,
        sample=replace(_sample(), temperature=None),
        inhibit=InhibitReason.NONE,
    )
    assert missing.missing_observation_reason == "missing-temperature"
    assert missing.duplicate is False
    assert duplicate_gap.duplicate is True
    controller.pulse_result_revision = -1
    runtime.latch(0)
    missing_revision = runtime.complete_frame(
        replace(_frame(), nominal_start_s=20.0, nominal_end_s=40.0, ended_at_s=40.0),
        sample=_sample(),
        inhibit=InhibitReason.NONE,
    )
    assert missing_revision.observation is None
    assert missing_revision.missing_observation_reason == "missing-result-revision"


def test_reset_cancels_active_calibration_and_missing_revision_gap_is_deduplicated() -> None:
    runtime, controller = _runtime()
    controller.pulse_result_revision = 2
    controller.pulse_calibration_status = "active"
    controller.pulse_calibration_probe_load = 0.1
    runtime.latch(0)

    runtime.reset(
        PulseResetReason.SAFETY,
        10.0,
        InhibitReason.SAFETY,
        actual_auger_on=False,
        terminal_feedback=False,
        sample=_sample(),
        cancellation_reason="safety",
        cancellation_command_revision=9,
        cancellation_command_action="safety-cancel",
    )

    assert controller.pulse_frame_calibration_cancellation_reason == "safety"

    controller.pulse_result_revision = -1
    controller.pulse_combustion_load = None
    runtime.latch(0)
    gap_frame = replace(_frame(), nominal_start_s=80.0, nominal_end_s=100.0, ended_at_s=100.0)
    missing = runtime.complete_frame(
        gap_frame,
        sample=_sample(),
        inhibit=InhibitReason.NONE,
    )
    duplicate = runtime.complete_frame(
        gap_frame,
        sample=_sample(),
        inhibit=InhibitReason.NONE,
    )
    assert missing.missing_observation_reason == "missing-result-revision"
    assert missing.duplicate is False
    assert duplicate.duplicate is True


@pytest.mark.parametrize(
    ("readback", "stop_ms", "verified"), [(True, 6000, 0.3), (False, 6000, None), (True, 5000, None)]
)
def test_only_independent_matching_auger_delivery_can_inform_the_coast_forecast(readback, stop_ms, verified):
    now_ms = [0]
    journal = ActuationDeliveryJournal(monotonic_clock=lambda: now_ms[0], wall_clock=lambda: now_ms[0])
    grill = DeliveredGrillPlatform(FakeGrillPlatform(), journal=journal, readback_authoritative=readback)
    grill.auger_on()
    runtime, controller = _runtime(delivery_journal=journal)
    _latch_controller_frame(runtime, controller)
    now_ms[0] = stop_ms
    grill.auger_off()
    runtime.advance(6.0, False, sample=_sample())
    applied = runtime.advance(20.0, False, sample=_sample()).completions[0].applied
    assert applied is not None
    assert applied.ratio == 0.3
    assert applied.verified_auger_duty == verified


def test_frame_integrates_programmed_fan_changes_instead_of_latching_request() -> None:
    now_ms = [0]
    journal = ActuationDeliveryJournal(monotonic_clock=lambda: now_ms[0], wall_clock=lambda: now_ms[0])
    grill = DeliveredGrillPlatform(FakeGrillPlatform(dc_fan=True), journal=journal, readback_authoritative=True)
    grill.fan_on()
    runtime, controller = _runtime(delivery_journal=journal)
    _latch_controller_frame(runtime, controller)
    now_ms[0] = 5_000
    grill.set_duty_cycle(179 / 255 * 100)
    runtime.advance(6.0, False, sample=_sample())
    now_ms[0] = 15_000
    grill.set_duty_cycle(127 / 255 * 100)
    controller.fan_duty = 40.0
    completion = runtime.advance(20.0, False, sample=_sample()).completions[0]
    expected = (5 + 10 * 179 / 255 + 5 * 127 / 255) / 20
    assert completion.applied_fan_duty == pytest.approx(expected * 100)
    assert completion.observation is not None
    assert completion.observation.actual_fan_duty == pytest.approx(expected)


def test_unobserved_fan_request_does_not_become_delivered_evidence() -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)
    runtime.advance(6.0, False, sample=_sample())
    completion = runtime.advance(20.0, False, sample=_sample()).completions[0]
    assert completion.applied_fan_duty is None
    assert completion.observation is not None
    assert completion.observation.actual_fan_duty is None


def test_terminal_feedback_keeps_whole_frame_and_unreported_suffix_distinct() -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)
    runtime.advance(6.0, False, sample=_sample())
    runtime.report_feedback(10.0, 6.0, source=OutputSource.CONTROLLER)
    completion = runtime.advance(20.0, False, sample=_sample()).completions[0]
    assert completion.applied is not None
    assert completion.applied.ratio == pytest.approx(0.3)
    assert completion.terminal_interval_start_s == 10.0
    assert completion.terminal_auger_duty == 0.0
    assert completion.terminal_combustion_load == 0.0


def test_all_on_progress_and_terminal_suffix_share_millisecond_boundaries() -> None:
    start = 0.0004
    runtime, controller = _runtime(now=start)
    controller.pulse_result_revision = 9
    controller.pulse_requested_duty = 1.0
    controller.pulse_combustion_load = 1.0
    runtime.advance(start, True, sample=_sample())

    zero_width = runtime.advance(0.00049, True, sample=_sample())
    assert runtime.report_feedback(0.00049, zero_width.decision.delivered_on_s, source=OutputSource.CONTROLLER) is None
    assert controller.pulse_feedback_start_s == start
    progress = runtime.advance(0.00051, True, sample=_sample())
    feedback = runtime.report_feedback(0.00051, progress.decision.delivered_on_s, source=OutputSource.CONTROLLER)
    assert feedback is not None
    assert feedback.applied.ratio == 1.0
    assert progress.delivered_delta_s == 0.001

    full = runtime.advance(start + 20, True, sample=_sample(acquired_at_s=start + 20)).completions[0]
    assert full.applied.ratio == 1.0
    assert full.terminal_interval_start_s == 0.001
    assert full.terminal_auger_duty == 1.0
    assert full.observation.frame_start_s == 0.0
    assert full.observation.frame_end_s == 20.0
    assert full.observation.delivered_on_s == 20.0
    assert full.observation.realized_auger_duty == 1.0

    second = runtime.advance(20.00051, True, sample=_sample())
    feedback = runtime.report_feedback(20.00051, second.decision.delivered_on_s, source=OutputSource.CONTROLLER)
    assert feedback.applied.ratio == 1.0
    partial = runtime.reset(
        PulseResetReason.SAFETY,
        20.00151,
        InhibitReason.SAFETY,
        actual_auger_on=True,
        sample=_sample(acquired_at_s=20.00151),
        terminal_feedback=True,
    ).completions[0]
    assert partial.applied.ratio == 1.0
    assert partial.terminal_interval_start_s == 20.001
    assert partial.terminal_auger_duty == 1.0
    assert partial.observation.frame_start_s == 20.0
    assert partial.observation.frame_end_s == 20.002
    assert partial.observation.delivered_on_s == 0.002
    assert partial.observation.realized_auger_duty == 1.0


def test_zero_grid_width_completion_emits_no_evidence_or_consumes_sequence() -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)
    completion = runtime.complete_frame(
        _frame(start=0.0001, end=0.0004, delivered=0.0),
        sample=_sample(),
        inhibit=InhibitReason.NONE,
        terminal_feedback=True,
    )
    assert completion.observation is None
    assert completion.applied is None
    assert completion.frame_key is None
    assert completion.terminal_auger_duty is None
    assert runtime.observation_sequence == 0
    assert controller.pulse_feedback_start_s == 0.0
    assert controller.pulse_feedback_delivered_on_s == 0.0


def test_quantized_observation_keeps_raw_sample_freshness_comparison() -> None:
    runtime, controller = _runtime()
    _latch_controller_frame(runtime, controller)
    completion = runtime.complete_frame(
        _frame(start=0.0004, end=20.0004),
        sample=_sample(acquired_at_s=20.00039),
        inhibit=InhibitReason.NONE,
    )
    assert completion.observation.frame_end_s == 20.0
    assert completion.observation.continuous is False
