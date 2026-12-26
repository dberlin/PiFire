import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import IntEnum
from hashlib import sha256
from math import ceil, inf, isfinite
from typing import TYPE_CHECKING, Literal, Protocol, cast, runtime_checkable

import controller.runtime.runner as _runner_mod
from common.control_trace import (
    ActuationMode,
    AllocationClampReason,
    ControllerType,
    InhibitReason,
    RecorderGapPayload,
    ResultStaleState,
    SafetyEventType,
    TraceEventKind,
)
from common.controller_model_state import ControllerModelStore
from common.learning_trajectory import TrajectoryBreakReason
from common.modes import Mode
from common.persistence.learning_trajectory import LearningTrajectoryRepository
from common.persistence.model_evidence import read_model_evidence
from common.persistence.protocols import JsonValue
from common.sear import sear_active, sear_shutdown, sear_target
from controller.applied_output import (
    AppliedOutput,
    FrameFeedbackDisposition,
    OutputSource,
    classify_output_source,
    seed_output,
)
from controller.base import MpcTraceDiagnostics
from controller.model_learning.grey_runtime import GreyLearningProcessOwner
from controller.model_learning.migration import migrate_mpc_learning_authority
from controller.model_promotion import ReachabilityState
from controller.mpc_allocator import normalized_load_from_auger_duty
from controller.mpc_calibration import CalibrationCommand
from controller.runtime.actuation_delivery import ActuationDeliveryJournal, ActuatorChannel
from controller.runtime.control_trace_recorder import ControlTraceRecorder
from controller.runtime.control_trace_session import (
    ControlTraceSession,
    TraceAppliedIntervalContext,
    TraceFrameContext,
    TraceModelAuthority,
    TraceOutputContext,
    TraceSafetyContext,
    TraceSessionContext,
    TraceSessionIdentity,
    TraceUpdateContext,
)
from controller.runtime.framed_pulse import (
    FramedPulseCompletion,
    FramedPulseFeedback,
    FramedPulseResult,
    FramedPulseRuntime,
    FramedPulseSample,
    PulseControllerState,
)
from controller.runtime.learning_trajectory import LearningTrajectoryRuntime
from controller.runtime.logic.fan import (
    clamp_duty,
    controller_fan_authority,
    hybrid_controller_config,
    pwm_matches_request,
    start_fan,
)
from controller.runtime.logic.pulse import PulseResetReason
from controller.runtime.logic.pwm import hold_duty_cycle
from controller.runtime.model_persistence import ModelPersistenceWorker
from controller.runtime.modes.base import ControlMode
from controller.runtime.modes.hold_learning import (
    CalibrationHandoff,
    HoldLearningRuntime,
    parse_model_lifecycle_payload,
)
from controller.runtime.passive_learning import PassiveLearning

if TYPE_CHECKING:
    from controller.model_learning.contracts import FrameObservation
    from controller.mpc_model import EstimatorSeed


@runtime_checkable
class _EstimatorSeedSource(Protocol):
    def estimator_seed_anchor(self) -> tuple[int, float] | None: ...

    def seed_for(
        self,
        theta: float,
        n_delay: int,
        at_ms: int,
        measured_temp_c: float,
    ) -> "EstimatorSeed": ...  # noqa: UP037


@dataclass(frozen=True, slots=True)
class _HoldOutputStatus:
    auger: bool
    fan: bool
    pwm: int | float | None

    def __getitem__(self, name: str) -> bool | int | float | None:
        return getattr(self, name)


@dataclass(frozen=True, slots=True)
class _HoldTickContext:
    wall_time: float
    monotonic_s: float
    ptemp: float
    acquired_at_s: float | None
    output_status: _HoldOutputStatus
    trace: ControlTraceSession | None
    active_calibration_reset: bool
    runner_adopted: bool
    calibration_handled: bool


@dataclass(frozen=True, slots=True)
class _HoldRunnerResult:
    result: _runner_mod.ControllerUpdateResult | None
    controller_interval: float
    cancellation_reason: str | None
    calibration: CalibrationHandoff | None
    calibration_handled: bool
    calibration_pending: bool


@dataclass(frozen=True, slots=True)
class _CalibrationCancellation:
    reason: str
    reset_reason: PulseResetReason
    inhibit_reason: InhibitReason
    cancellation_command_revision: int
    cancellation_command_action: Literal[
        "pause",
        "stop",
        "reset-progress",
        "safety-cancel",
    ]
    notify_runner: bool
    terminal_feedback: bool
    report_feedback: bool
    safety_event: SafetyEventType | None
    safety_detail: str
    safety_result_revision: int | None
    calibration_command_revision: int
    calibration_command_action: str
    calibration_command_generation: int
    calibration_stage: str | None
    calibration_completed_stages: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _HoldInhibitionDecision:
    lid_will_open: bool
    permit_framed_pulse: bool
    framed_feedback_due: bool


@dataclass(frozen=True, slots=True)
class _HoldFramedPulse:
    result: FramedPulseResult | None
    lid_will_open: bool
    report_feedback: bool
    observed_at_s: float | None


class _TeardownPhase(IntEnum):
    ACTIVE = 0
    HARDWARE_OFF = 1
    FRAMED_FINALIZED = 2
    FINISHED = 3


@dataclass(slots=True)
class _FramedDispatchState:
    result: FramedPulseResult
    record_terminal_trace: bool
    scheduler_reset: (
        tuple[
            PulseResetReason,
            float,
            float,
            InhibitReason,
            int,
            tuple[SafetyEventType, str, int | None] | None,
        ]
        | None
    ) = None
    delivered_recorded: bool = False
    completion_delivery_index: int = 0
    observation_delivery_index: int = 0
    scheduler_reset_recorded: bool = False
    completion_trace_index: int = 0
    feedback_dispatched: bool = False


@dataclass(slots=True)
class _HoldTeardownState:
    phase: _TeardownPhase = _TeardownPhase.ACTIVE
    wall_time: float | None = None
    monotonic_s: float | None = None
    ptemp: float | None = None
    acquired_at_s: float | None = None
    auger_on: bool = False
    prior_output_source: OutputSource | None = None
    advance_dispatch: _FramedDispatchState | None = None
    feedback_prepared: bool = False
    feedback: FramedPulseFeedback | None = None
    feedback_dispatched: bool = False
    reset_dispatch: _FramedDispatchState | None = None
    discontinuity_reason: str | None = None
    discontinuity_boundary_recorded: bool = False
    calibration_cancelled: bool = False


class HoldMode(ControlMode):
    """Hold mode: fan+power on at setup (shared branch with Startup/Reignite/
    Smoke/Shutdown -- Hold always takes the plain `start_fan(grill, settings)`
    path, never the Startup/Reignite dc_fan pwm_duty_cycle special case);
    auger ON at setup (shared with Startup/Reignite/Smoke/Prime); sets up
    Recipe-mode triggers (shared with Smoke, reproduced UNCONDITIONALLY in
    base.run()'s shared pre-loop section -- not duplicated here). Hold is the
    most intricate mode: it owns a ControllerRunner (PID/MPC) built at setup
    and reconfigured on `control['controller_update']`, its own auger-cycle
    timing driven by the controller's cycle_ratio output (not the plain
    elapsed-time toggle used by other cycling modes), a hardware-gated fan-ownership
    capability (`self.state.controller.controls_fan`, from the runner's
    `commands_fan()`), lid-open detection, and PWM-duty-from-temp-profile fan
    control paths.
    The pre-loop and in-loop flameout checks are DECLARATIVE guard edges
    (GUARDS["Hold"] in transitions.py, fired by evaluate_phase at base.run's
    pre_loop/pre_act points). setup_safety() survives only to abort to 'Inactive'
    if the runner failed to build (controller module load error); there is no
    check_safety override.
    Per tick, on_tick() visibly sequences configuration/session adoption,
    expired manual-authority release, safety/calibration publication, runner
    submission/result retrieval,
    safety/manual/lid inhibition, framed-pulse scheduling, Hold-owned hardware
    commands, and trace/feedback/reconciliation/flush. The runner result phase
    retains controller cadence and optional fan authority; the framed runtime
    retains frame transitions and accounting; Hold retains all grill commands,
    control persistence, safety/lid/manual decisions, and lifecycle ordering.
    Hold-only fan work uses the same fresh ptemp for the target-temperature
    latch, lid-open detect/clear, PWM-duty-from-temperature-profile (gated by
    `not self.state.controller.controls_fan`), and the shared
    `_smoke_plus_fan_tick` behavior.

    status_fragment() adds the Hold-only primary_setpoint/lid_open_detected/
    lid_open_endtime status fields. No mode-specific teardown (Hold is not in
    the Shutdown/Monitor/Manual/Prime power-off teardown gate, nor the
    Startup/Reignite afterstarttemp-write teardown gate)."""

    _control_trace: ControlTraceSession | None = None
    _runner_configuration_revision: int = 0
    _framed_pulse: FramedPulseRuntime | None = None
    _last_ptemp: float | None = None
    _last_ptemp_monotonic_s: float | None = None
    _hold_learning: HoldLearningRuntime | None = None
    _passive_learning: PassiveLearning | None = None
    _teardown: _HoldTeardownState
    _last_solve_monotonic_s: float = 0.0
    _lid_open_end_wall_time: float = 0.0
    _calibration_command_high_water: int = 0
    _last_target: float | None = None
    _safety_ceiling_fault: str | None = None
    _estimator_seeded: bool = False
    _estimator_seed_status: str | None = None
    _estimator_seed_digest: str | None = None
    _estimator_seed_pre_roll_frames: int = 0
    _estimator_seed_required_frames: int = 0
    _first_solve_temperature: float | None = None
    _coast_air_interrupted: bool = False
    _initial_seed_output_pending: bool = False
    _seed_output_start_time: float | None = None
    _manual_seed_output_start_time: float | None = None
    _deferred_seed_output: AppliedOutput | None = None
    _deferred_seed_output_dispatch: bool = True
    _deferred_seed_output_revision: int = 0
    _first_solve_pending: bool = False

    def _observe_reachability_advisory(self, diagnostics: MpcTraceDiagnostics) -> None:
        report = diagnostics.feasibility
        if report is None:
            return
        if report.state is not ReachabilityState.UNREACHABLE_HIGH:
            self._reachability_advisory_key = None
            return
        key = (report.target_temperature, report.model_revision, report.model_provenance)
        if key == self._reachability_advisory_key:
            return
        self._reachability_advisory_key = key
        self.ctx.event_log.warning(
            "MPC learned model predicts the target cannot be reached at maximum safe combustion authority "
            f"(target {report.target_temperature:.1f}, model {report.model_provenance} r{report.model_revision})."
        )

    def _runner_status(self) -> Mapping[str, object]:
        runner = self._runner
        if runner is None:
            return {}
        try:
            status = runner.controller_state()
        except Exception:
            return {}
        return status if isinstance(status, Mapping) else {}

    def _model_role_generation(self, status: Mapping[str, object]) -> int:
        activation = status.get("activation")
        if isinstance(activation, Mapping):
            generation = activation.get("role_generation")
            if isinstance(generation, int) and not isinstance(generation, bool) and generation >= 0:
                return generation
        adaptation = status.get("adaptation")
        source = adaptation if isinstance(adaptation, Mapping) else status
        generation = source.get("role_generation", 0)
        return generation if isinstance(generation, int) and not isinstance(generation, bool) and generation >= 0 else 0

    def _controller_ambient_c(self, config) -> float:
        if self._controller_name == ControllerType.ADAPTIVE_HYBRID.value:
            from controller.adaptive_hybrid import AMBIENT_C

            return AMBIENT_C
        return float(config.get("T_amb", 0.0)) if isinstance(config, Mapping) else 0.0

    def _framed_sample(self, ptemp: float | None, *, acquired_at_s: float | None) -> FramedPulseSample:
        control = self.control
        if control is None:
            raise RuntimeError("Hold framed pulse runtime requires control state")
        controller_settings = self.settings.get("controller", {})
        config = controller_settings.get("config", {}) if isinstance(controller_settings, Mapping) else {}
        selected = config.get(self._controller_name, {}) if isinstance(config, Mapping) else {}
        globals_settings = self.settings.get("globals", {})
        units = globals_settings.get("units", "F") if isinstance(globals_settings, Mapping) else "F"
        ambient_c = self._controller_ambient_c(selected)
        return FramedPulseSample(
            temperature=ptemp,
            setpoint=float(control["primary_setpoint"]),
            ambient_c=ambient_c,
            units=str(units),
            role_generation=self._model_role_generation(self._runner_status()),
            acquired_at_s=acquired_at_s,
        )

    def _record_framed_delivery(self, delivered_delta_s: float) -> None:
        if delivered_delta_s <= 0.0:
            return
        self.state.metrics["augerontime"] = self.state.metrics.get("augerontime", 0.0) + delivered_delta_s
        self.ctx.store.update_metrics(self.state.metrics)

    def _dispatch_framed_feedback(self, feedback: FramedPulseFeedback) -> None:
        applied = feedback.applied
        self._set_output(
            applied,
            self.ctx.clock.wall_time(),
            producing_revision=applied.producing_result_revision,
            producing_calibration_revision=applied.producing_calibration_revision,
            producing_calibration_action=applied.producing_calibration_action,
            producing_calibration_generation=applied.producing_calibration_generation,
            sample_complete=applied.sample_complete,
            feedback_disposition=applied.feedback_disposition,
            measured_combustion_load=(feedback.realized_combustion_load if feedback.measured_source else None),
            dispatch=feedback.dispatch,
        )

    def _trace_framed_completion(
        self,
        completion: FramedPulseCompletion,
        *,
        record_terminal_trace: bool,
    ) -> None:
        trace = self._control_trace
        if trace is not None and trace.retired_command(completion.result_revision):
            return
        runtime = self._framed_pulse
        scheduler = None if runtime is None else runtime.scheduler
        if trace is not None and scheduler is not None:
            # The frame trace is a record of what the fire already did, never part
            # of driving it. Its payloads are built here, outside the recorder's
            # own guard, so a model the trace refuses would otherwise unwind
            # through the tick and stop the controller mid-cook.
            try:
                trace.record_frame(
                    TraceFrameContext(
                        completion=completion,
                        timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                        pulse_slot_seconds=float(scheduler.timing.pulse_s),
                        frame_seconds=float(scheduler.timing.frame_s),
                    )
                )
                if completion.applied is not None and record_terminal_trace:
                    trace.record_terminal_framed_output(
                        completion,
                        controls_fan=self.state.controller.controls_fan,
                        timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                    )
            except Exception as error:
                self.ctx.event_log.warning(f"Framed pulse trace failed: {error}")
        if completion.missing_observation_reason is not None and completion.result_revision > 0:
            self._trace_missing_frame_observation(completion)

    def _manual_fan_overlaps(self, start_ms: int, end_ms: int) -> bool:
        """Match the physical interval, not the asynchronous publication time."""
        for takeover, release in reversed(self._manual_fan_windows):
            if takeover < end_ms:
                return release is None or release > start_ms
        return False

    def _fan_observation(self, observation: FrameObservation) -> FrameObservation:
        """Only the active Hybrid controller rejects manual air as a native observation."""
        if (
            self._manual_fan_windows
            and self._controller_name == ControllerType.ADAPTIVE_HYBRID.value
            and self._manual_fan_overlaps(
                round(observation.frame_start_s * 1_000), round(observation.frame_end_s * 1_000)
            )
        ):
            return replace(observation, manual_override=True, continuous=False)
        return observation

    def _deliver_framed_completion(self, completion: FramedPulseCompletion) -> None:
        trace = self._control_trace
        if completion.observation is not None and (
            trace is None or not trace.retired_command(completion.result_revision)
        ):
            assert completion.frame_key is not None
            learning = cast(HoldLearningRuntime, self._hold_learning)
            learning.submit_completed_observation(
                completion.frame_key,
                self._fan_observation(completion.observation),
                completion.applied,
            )
        elif completion.applied is not None:
            runner = cast(_runner_mod.ControllerRunner, self._runner)
            runner.set_output(completion.applied)

    def _resume_framed_dispatch(
        self,
        dispatch: _FramedDispatchState,
    ) -> None:
        result = dispatch.result
        if not dispatch.delivered_recorded:
            self._record_framed_delivery(result.delivered_delta_s)
            dispatch.delivered_recorded = True
        while dispatch.observation_delivery_index < len(result.observations):
            observation = result.observations[dispatch.observation_delivery_index]
            trace = self._control_trace
            if trace is None or not trace.retired_command(observation.result_revision):
                learning = cast(HoldLearningRuntime, self._hold_learning)
                learning.submit_completed_observation(
                    (round(observation.frame_start_s * 1_000), round(observation.frame_end_s * 1_000)),
                    self._fan_observation(observation),
                )
            dispatch.observation_delivery_index += 1
        while dispatch.completion_delivery_index < len(result.completions):
            completion = result.completions[dispatch.completion_delivery_index]
            self._deliver_framed_completion(completion)
            dispatch.completion_delivery_index += 1
        scheduler_reset = dispatch.scheduler_reset
        if scheduler_reset is not None and not dispatch.scheduler_reset_recorded:
            reason, now, monotonic_s, inhibit, result_revision, safety_trace = scheduler_reset
            trace = self._control_trace
            if trace is not None:
                if safety_trace is not None:
                    event, detail, safety_revision = safety_trace
                    trace.record_safety(
                        TraceSafetyContext(
                            event=event,
                            inhibit_reason=inhibit,
                            result_revision=safety_revision,
                            detail=detail,
                            timestamp_ms=int(now * 1_000),
                            monotonic_ms=round(monotonic_s * 1_000),
                        )
                    )
                trace.record_safety(
                    TraceSafetyContext(
                        event=SafetyEventType.SCHEDULER_RESET,
                        inhibit_reason=inhibit,
                        result_revision=result_revision,
                        detail=(f"framed pulse scheduler reset: {reason.value}"),
                        timestamp_ms=int(now * 1_000),
                        monotonic_ms=round(monotonic_s * 1_000),
                    )
                )
            dispatch.scheduler_reset_recorded = True
        while dispatch.completion_trace_index < len(result.completions):
            completion = result.completions[dispatch.completion_trace_index]
            self._trace_framed_completion(
                completion,
                record_terminal_trace=dispatch.record_terminal_trace,
            )
            dispatch.completion_trace_index += 1
        if result.feedback is not None and not dispatch.feedback_dispatched:
            self._dispatch_framed_feedback(result.feedback)
            dispatch.feedback_dispatched = True

    def _dispatch_framed_result(
        self,
        result: FramedPulseResult,
        *,
        record_terminal_trace: bool,
        scheduler_reset: tuple[
            PulseResetReason,
            float,
            float,
            InhibitReason,
            int,
            tuple[SafetyEventType, str, int | None] | None,
        ]
        | None = None,
    ) -> None:
        self._resume_framed_dispatch(
            _FramedDispatchState(
                result=result,
                record_terminal_trace=record_terminal_trace,
                scheduler_reset=scheduler_reset,
            )
        )

    def _inhibit_framed_pulse(
        self,
        reason: PulseResetReason,
        now: float,
        inhibit: InhibitReason,
        *,
        ptemp: float | None,
        terminal_feedback: bool,
        report_feedback: bool = False,
        cancellation_reason: str | None = None,
        cancellation_command_revision: int = 0,
        cancellation_command_action: str = "safety-cancel",
        safety_event: SafetyEventType | None = None,
        safety_detail: str = "",
        safety_result_revision: int | None = None,
    ) -> None:
        runtime = self._framed_pulse
        if runtime is None or runtime.scheduler is None:
            return
        stamp = self._admit_clock()
        if stamp is None:
            return
        source = classify_output_source(
            lid_open=self.state.lid.open_detected or inhibit is InhibitReason.LID_OPEN,
            manual_override_active=(
                self.state.manual_override["auger"] >= now or inhibit is InhibitReason.MANUAL_OVERRIDE
            ),
        )
        monotonic_s = stamp.observed_monotonic_s
        result = runtime.reset(
            reason,
            monotonic_s,
            inhibit,
            actual_auger_on=self.grill.get_output_status()["auger"],
            sample=self._framed_sample(ptemp, acquired_at_s=self._last_ptemp_monotonic_s),
            terminal_feedback=terminal_feedback,
            report_feedback=report_feedback,
            cancellation_reason=cancellation_reason,
            cancellation_command_revision=cancellation_command_revision,
            cancellation_command_action=cancellation_command_action,
            feedback_source=source,
            prior_output_source=(
                None if self._control_trace is None else self._control_trace.applied_state.output_source
            ),
        )
        self.grill.auger_off()
        self._dispatch_framed_result(
            result,
            record_terminal_trace=(
                cancellation_reason is not None or inhibit in (InhibitReason.SAFETY, InhibitReason.STALE_COMMAND)
            ),
            scheduler_reset=(
                reason,
                self.ctx.clock.wall_time(),
                monotonic_s,
                inhibit,
                self.state.controller.pulse_frame_result_revision,
                None if safety_event is None else (safety_event, safety_detail, safety_result_revision),
            ),
        )

    def _trace_missing_frame_observation(self, completion: FramedPulseCompletion) -> None:
        frame = completion.frame
        reason = completion.missing_observation_reason
        sequence = completion.observation_sequence
        if reason is None or sequence is None:
            return
        trace = self._control_trace
        if trace is not None:
            trace.record(
                TraceEventKind.RECORDER_GAP,
                RecorderGapPayload(
                    lost_record_count=1,
                    gap_start_ms=round(frame.nominal_start_s * 1_000),
                    gap_end_ms=round(frame.ended_at_s * 1_000),
                    reason=reason,
                    frame_start_ms=round(frame.nominal_start_s * 1_000),
                    frame_end_ms=round(frame.ended_at_s * 1_000),
                    result_revision=completion.result_revision,
                    observation_sequence=sequence,
                ),
                int(self.ctx.clock.wall_time() * 1_000),
            )

    def _trace_warning(self, message: str) -> None:
        self.ctx.control_log.warning(message)

    def _close_passive_learning(self, *, durable: bool) -> None:
        passive = self._passive_learning
        self._passive_learning = None
        if passive is None:
            return
        trajectory = self.ctx.learning_trajectory
        if isinstance(trajectory, LearningTrajectoryRuntime):
            trajectory.passive = None
            trajectory.manual_fan_overlaps = None
        try:
            passive.close(durable=durable)
        except Exception as error:
            self._trace_warning(f"Background learning shutdown failed: {error}")

    def _bind_passive_learning(self, trajectory: LearningTrajectoryRuntime, identity: TraceSessionIdentity) -> None:
        event = self._trajectory_active_event
        if event is None or self._trajectory_repository is None or self._persistence_worker is None:
            return
        if (
            event.configuration_provenance.get("physical_evidence_version") != 1
            or event.configuration_provenance.get("controller") != identity.controller.value
            or event.cook_id != identity.cook_id
        ):
            self._close_passive_learning(durable=False)
            return
        previous = self._passive_learning
        if previous is not None and previous.session_id == identity.session_id and self._passive_event is event:
            return
        self._close_passive_learning(durable=False)
        self._passive_event = event
        try:
            self._passive_learning = PassiveLearning(
                controller=identity.controller.value,
                settings=self.settings,
                repository=self._trajectory_repository,
                persistence=self._persistence_worker,
                partition=event.fit_partition_digest,
                session_id=identity.session_id,
                cook_id=identity.cook_id,
                logger=self.ctx.event_log,
            )
            trajectory.passive = self._passive_learning
            trajectory.manual_fan_overlaps = self._manual_fan_overlaps
        except Exception as error:
            self._trace_warning(f"Background learning unavailable: {error}")

    def _bind_trajectory_trace(
        self,
        identity: TraceSessionIdentity | None,
    ) -> bool:
        trajectory = self.ctx.learning_trajectory
        if trajectory is None or self._controller_name not in (
            ControllerType.PID.value,
            ControllerType.MPC.value,
            ControllerType.PID_SP.value,
            ControllerType.ADAPTIVE_HYBRID.value,
        ):
            return True
        if (
            self._controller_name == ControllerType.ADAPTIVE_HYBRID.value
            and self._hold_learning is not None
            and self._hold_learning.submitted_restore_authority is not None
        ):
            return False
        trace = self._control_trace
        if identity is None or trace is None:
            self._close_passive_learning(durable=False)
            trajectory.mark_trace_unavailable("control-trace-session-unavailable")
            if self._hold_learning is not None:
                self._hold_learning.mark_evidence_unavailable()
            return False
        try:
            publish_segment = trace.trajectory_segment_publisher(identity)
            if isinstance(trajectory, LearningTrajectoryRuntime):
                self._bind_passive_learning(trajectory, identity)

            def learning_failed(_reason: str) -> None:
                self._close_passive_learning(durable=False)
                if self._hold_learning is not None:
                    self._hold_learning.mark_evidence_unavailable()

            bound = bool(
                trajectory.bind_trace_session(
                    identity.session_id,
                    identity.cook_id,
                    publish_segment,
                    failure_handler=learning_failed,
                )
            )
        except Exception as error:
            self._trace_warning(f"Learning trajectory trace binding failed: {error}")
            bound = False
        if not bound:
            self._close_passive_learning(durable=False)
            trajectory.mark_trace_unavailable("control-trace-session-binding-failed")
            if self._hold_learning is not None:
                self._hold_learning.mark_evidence_unavailable()
        return bound

    def _trace_type(self) -> ControllerType | None:
        try:
            return ControllerType(self._controller_name)
        except TypeError, ValueError:
            return None

    @staticmethod
    def _actual_fan_duty(status: _HoldOutputStatus) -> float:
        if not status.fan:
            return 0.0
        return 100.0 if status.pwm is None else float(status.pwm)

    def on_settings_reload(self) -> None:
        """A shared fan curve change must rebuild Hybrid even on a settings-only save."""
        control = self.control
        if self._hybrid_config is None or control is None or control["controller_update"]:
            return
        try:
            updated = hybrid_controller_config(self.settings, control)
        except TypeError, ValueError:
            # Route rejected settings through the normal guarded runner rebuild.
            control["controller_update"] = True
        else:
            control["controller_update"] = updated != self._hybrid_config

    def _configure_fan_authority(self) -> None:
        """Bind fan capability and trace settings to the installed generation."""
        self._hybrid_config = (
            hybrid_controller_config(self.settings, self.control)
            if self._controller_name == ControllerType.ADAPTIVE_HYBRID.value and self._runner is not None
            else None
        )
        self._controller_wants_fan = self._runner is not None and self._runner.commands_fan()
        self._refresh_fan_authority()
        self._coast_air_interrupted = False
        if self._controller_wants_fan and not self.state.controller.controls_fan:
            self.ctx.event_log.error(
                f"Controller '{self.settings['controller']['selected']}' is configured to command "
                "the fan, but its duty cannot reach the hardware (PWM Control is off, or this is "
                "not a DC-fan build). Enable Settings > PWM Fan > PWM Control. Fan commands from "
                "the controller will be ignored; the non-controller fan paths stay active."
            )
        if not self.state.controller.controls_fan:
            self.state.controller.fan_duty = self._actual_fan_duty(
                self._hold_output_status(self.grill.get_output_status())
            )

    def _refresh_fan_authority(self) -> None:
        assert self.control is not None
        controller = self.state.controller
        owns_fan = self._controller_wants_fan and controller_fan_authority(self.settings, self.control)
        if self._hybrid_config is not None and owns_fan != (self._hybrid_config["coast_fan"] is not None):
            # Retire the old forecast and its pulse at the normal generation boundary.
            self.control["controller_update"] = True
        if controller.controls_fan != owns_fan:
            self._coast_air_interrupted = True
        if controller.controls_fan and not owns_fan:
            # Do not carry the retired controller duty through a profile interval.
            self.state.fan.update_time = -inf
        controller.controls_fan = owns_fan

    def on_cook_identity_rotated(self, previous_cook_id, cook_id, now) -> None:
        """Close old cook evidence authority before opening the replacement session."""
        del previous_cook_id, cook_id
        trace = self._control_trace
        runner = self._runner
        learning = self._hold_learning
        if trace is None or runner is None or learning is None:
            return
        generation = self._runner_configuration_revision
        remaining = learning.retire_generation(generation)
        for reserved_generation in remaining:
            if reserved_generation != generation:
                learning.retire_generation(reserved_generation)
        trace.rotate_cook(
            controller=self._trace_type(),
            runner_snapshot_fallback_safe=not runner.runs_async(),
            latched_revision=self.state.controller.pulse_frame_result_revision,
        )
        context = self._trace_session_context()
        identity = (
            None
            if context is None
            else trace.ensure_open(context, timestamp_ms=int(self.ctx.clock.wall_time() * 1_000))
        )
        self._bind_trajectory_trace(identity)
        if identity is not None:
            learning.bind_generation(generation)
        learning.reconcile_outcomes(self.ctx.clock.wall_time())

    def _trace_session_context(self) -> TraceSessionContext | None:
        trace = self._control_trace
        runner = self._runner
        runtime = self._framed_pulse
        learning = self._hold_learning
        scheduler = None if runtime is None else runtime.scheduler
        controller = self._trace_type()
        cook_id = self.control.get("cook_id")
        if (
            trace is None
            or runner is None
            or scheduler is None
            or controller is None
            or not isinstance(cook_id, str)
            or not cook_id
            or cook_id != cook_id.strip()
        ):
            return None
        controller_settings = self.settings.get("controller", {})
        configs = controller_settings.get("config", {}) if isinstance(controller_settings, Mapping) else {}
        config = self._hybrid_config
        if config is None:
            config = configs.get(self._controller_name, {}) if isinstance(configs, Mapping) else {}
            if not isinstance(config, Mapping):
                config = {}
        globals_settings = self.settings.get("globals", {})
        temperature_unit = str(globals_settings.get("units", "F")) if isinstance(globals_settings, Mapping) else "F"
        ambient_celsius = self._controller_ambient_c(config)
        ambient = ambient_celsius * 9.0 / 5.0 + 32.0 if temperature_unit == "F" else ambient_celsius
        fallback_safe = not runner.runs_async()
        submitted_model = None if learning is None else learning.submitted_restore_authority
        fallback_model: TraceModelAuthority | None = None
        if trace.model_authority is None and fallback_safe and controller is not ControllerType.ADAPTIVE_HYBRID:
            snapshot = runner.get_model_snapshot()
            if isinstance(snapshot, Mapping):
                fallback_model = TraceModelAuthority(
                    cast(Mapping[str, JsonValue], snapshot),
                    "persisted",
                )
        versions = self.settings.get("versions", {})
        platform = self.settings.get("platform", {})
        return TraceSessionContext(
            controller=controller,
            controller_config=cast(Mapping[str, JsonValue], config),
            temperature_unit=temperature_unit,
            control_period_seconds=float(runner.control_period() or scheduler.timing.frame_s),
            fallback_model=fallback_model,
            submitted_model=submitted_model,
            runner_snapshot_fallback_safe=fallback_safe,
            pulse_slot_seconds=float(scheduler.timing.pulse_s),
            pulse_frame_seconds=float(scheduler.timing.frame_s),
            fan_authority=self.state.controller.controls_fan,
            fan_pwm_capable=bool(platform.get("dc_fan", False)) if isinstance(platform, Mapping) else False,
            fan_min_duty=float(config.get("fan_min_pct", 0.0)),
            fan_max_duty=float(config.get("fan_max_pct", 100.0)),
            setpoint=float(self.control["primary_setpoint"]),
            ambient_temperature=ambient,
            software_version=(str(versions.get("server", "unknown")) if isinstance(versions, Mapping) else "unknown"),
            build_version=(str(versions.get("build", "unknown")) if isinstance(versions, Mapping) else "unknown"),
            cook_id=cook_id,
            runner_generation=self._runner_configuration_revision,
        )

    def _rotate_evidence_sessions_for_reserved_runner_generations(
        self,
        now: float,
    ) -> None:
        """Release every reserved generation before teardown closes evidence sinks."""
        runner = self._runner
        learning = self._hold_learning
        if runner is None or learning is None:
            return
        current_generation = self._runner_configuration_revision
        learning.reconcile_outcomes(now)
        remaining_generations = learning.retire_generation(current_generation)
        installed_generation = runner.configuration_revision()
        generations = sorted({installed_generation, *remaining_generations})
        for generation in generations:
            if generation == current_generation:
                continue
            trace = self._control_trace
            if trace is not None:
                trace.rotate_identity(runner_snapshot_fallback_safe=not runner.runs_async())
            actual_type = runner.controller_type()
            if isinstance(actual_type, ControllerType):
                self._controller_name = actual_type.value
            self._runner_configuration_revision = generation
            context = self._trace_session_context()
            identity = (
                None
                if trace is None or context is None
                else trace.ensure_open(
                    context,
                    timestamp_ms=int(now * 1_000),
                )
            )
            if identity is not None:
                learning.bind_generation(generation)
            learning.reconcile_outcomes(now)

    def _set_output(
        self,
        applied: AppliedOutput,
        now: float,
        *,
        producing_revision: int | None = None,
        producing_calibration_revision: int | None = None,
        producing_calibration_action: str | None = None,
        producing_calibration_generation: int | None = None,
        sample_complete: bool = False,
        feedback_disposition: FrameFeedbackDisposition = FrameFeedbackDisposition.PROGRESS,
        measured_combustion_load: float | None = None,
        dispatch: bool = True,
    ) -> AppliedOutput:
        controller = self.state.controller
        trace = self._control_trace
        if trace is None:
            raise RuntimeError("Hold control trace session is unavailable")
        prepared = trace.prepare_applied_output(
            applied,
            TraceOutputContext(
                timestamp_ms=int(now * 1_000),
                monotonic_ms=round(applied.timestamp * 1_000),
                pulse_frame_result_revision=controller.pulse_frame_result_revision,
                controls_fan=controller.controls_fan,
                producing_revision=producing_revision,
                producing_calibration_revision=(
                    getattr(controller, "pulse_frame_calibration_command_revision", 0)
                    if producing_calibration_revision is None
                    else producing_calibration_revision
                ),
                producing_calibration_action=(
                    getattr(controller, "pulse_frame_calibration_command_action", "none")
                    if producing_calibration_action is None
                    else producing_calibration_action
                ),
                producing_calibration_generation=(
                    getattr(controller, "pulse_frame_calibration_command_generation", 0)
                    if producing_calibration_generation is None
                    else producing_calibration_generation
                ),
                sample_complete=sample_complete,
                feedback_disposition=feedback_disposition,
                measured_combustion_load=measured_combustion_load,
            ),
        )
        # Every applied output in Hold funnels through here, so this is the one
        # place the measured duty has to be captured. `prepared.ratio` is by
        # definition the duty that reached the auger -- whatever caused it, a
        # controller frame, a lid-open pause or a manual override -- which is
        # exactly what the history chart plots against the commanded ratio.
        self.state.cycle.realized_ratio = prepared.ratio
        if dispatch:
            self._runner.set_output(prepared)
        return prepared

    def realized_cycle_ratio(self):
        """Hold measures delivered on-time, so it has a real answer here."""
        return self.state.cycle.realized_ratio

    name = Mode.HOLD

    def _resolve_fit_partition_digest(self) -> str | None:
        """Resolve and retain the current segment's compatible corpus partition."""
        # Reconfiguration constructs the incoming core before it retires the old one.
        selected = self.settings["controller"]["selected"]
        if selected in (ControllerType.ADAPTIVE_HYBRID.value, ControllerType.MPC.value):
            from common.probe_map import pit_inputs

            # Restore happens before a new cook has produced a segment. Never
            # infer the current hardware from an older segment in the same cook.
            if pit_inputs(self.settings["probe_settings"]["probe_map"]) is None:
                return None
            return self._trajectory_mode_event(*self._trajectory_clock_pair()).fit_partition_digest
        repository = getattr(self, "_trajectory_repository", None)
        trajectory = getattr(self.ctx, "learning_trajectory", None)
        if repository is None or trajectory is None:
            return self._fit_partition_digest_cache
        try:
            segment_id = trajectory.status().segment_id
            if segment_id is not None:
                self._fit_segment_id_cache = segment_id
            cached_segment_id = self._fit_segment_id_cache
            segment = None if cached_segment_id is None else repository.read_segment(cached_segment_id)
            if segment is None:
                cook_id = self.control.get("cook_id")
                if isinstance(cook_id, str) and cook_id:
                    segment = next(
                        (
                            candidate
                            for candidate in reversed(repository.read_cook_segments(cook_id))
                            if candidate.scored_hold_frames
                        ),
                        None,
                    )
                    if segment is not None:
                        self._fit_segment_id_cache = segment.segment_id
            if segment is not None:
                self._fit_partition_digest_cache = segment.fit_partition_digest
        except Exception:
            return self._fit_partition_digest_cache
        return self._fit_partition_digest_cache

    _model_store = None

    def setup(self):
        self._teardown = _HoldTeardownState()
        self._manual_fan_windows: list[tuple[int, int | None]] = []
        self._manual_fan_trace_identity: TraceSessionIdentity | None = None
        self._fan_readback_unavailable = False
        self._lid_open_end_wall_time = 0.0
        self._sear_duty: float | None = None
        self._hybrid_inhibited_revision = 0

        self._control_trace = None
        self._hold_learning = None
        self._runner = None
        self._persistence_worker = None
        self._trajectory_repository = None
        self._fit_partition_digest_cache = None
        self._fit_segment_id_cache = None
        learning_evidence_available = True
        self._reachability_advisory_key = None
        delivery_journal = getattr(self.grill, "journal", None)
        self._framed_pulse = FramedPulseRuntime(
            wall_clock_ms=lambda: int(self.ctx.clock.wall_time() * 1_000),
            delivery_journal=delivery_journal,
        )
        self._last_ptemp = None
        self._last_ptemp_monotonic_s = None
        self._last_target = None
        self._estimator_seeded = False
        self._estimator_seed_status = None
        self._estimator_seed_digest = None
        self._estimator_seed_pre_roll_frames = 0
        self._estimator_seed_required_frames = 0
        self._first_solve_temperature = None
        self._initial_seed_output_pending = False
        self._seed_output_start_time = None
        self._manual_seed_output_start_time = None
        self._deferred_seed_output = None
        self._deferred_seed_output_dispatch = True
        self._deferred_seed_output_revision = 0
        self._first_solve_pending = False
        recorder: ControlTraceRecorder | None = None
        try:
            recorder = ControlTraceRecorder(warning=self._trace_warning)
        except Exception as error:
            learning_evidence_available = False
            self._trace_warning(f"Control trace recorder unavailable: {error}")
        self._control_trace = ControlTraceSession(
            recorder, warning=self._trace_warning, delivery_journal=delivery_journal
        )

        start_fan(self.grill, self.settings)
        self.grill.power_on()
        self.ctx.event_log.debug("Power ON, Fan ON, Igniter OFF, Auger OFF")
        # Initialize cycle to minimum ratio.
        self.state.cycle.ratio = self.state.cycle.raw_ratio = 0.0

        self.state.lid.open_detected = False
        self.state.lid.expires = 0
        self.state.target_temp_achieved = False
        model_store = self._model_store or ControllerModelStore(
            reader=self.ctx.store.read_generic_key,
            writer=self.ctx.store.write_generic_key,
            conditional_writer=self.ctx.store.save_model_checkpoint,
        )
        self._model_store = None
        trajectory_repository = getattr(self.ctx, "trajectory_repository", None)
        persistence_worker = getattr(self.ctx, "model_persistence", None)
        grey_learning_process = getattr(
            self.ctx,
            "grey_learning_process",
            None,
        )
        if grey_learning_process is None:
            grey_learning_process = GreyLearningProcessOwner()
            self.ctx.grey_learning_process = grey_learning_process
        try:
            if trajectory_repository is None:
                trajectory_repository = LearningTrajectoryRepository()
                self.ctx.trajectory_repository = trajectory_repository
            if persistence_worker is None:
                persistence_worker = ModelPersistenceWorker(
                    model_store,
                    self.ctx.event_log,
                    trajectory_repository=trajectory_repository,
                )
                bind_evidence_reader = getattr(
                    persistence_worker,
                    "bind_evidence_reader",
                    None,
                )
                if callable(bind_evidence_reader):
                    bind_evidence_reader(read_model_evidence)
                self.ctx.model_persistence = persistence_worker
            self._persistence_worker = persistence_worker
        except Exception as error:
            learning_evidence_available = False
            persistence_worker = None
            trajectory_repository = None
            self._trace_warning(f"Model persistence unavailable: {error}")
        self._trajectory_repository = trajectory_repository
        self._controller_name = self.settings["controller"]["selected"]

        # Load Controller Module (i.e. PID)
        self._runner, self._controller_status = _runner_mod.build_runner(
            self.settings,
            self.control,
            logger=self.ctx.control_log,
            event_logger=self.ctx.event_log,
            model_persistence=persistence_worker,
            trajectory_repository=trajectory_repository,
            fit_partition_digest=self._resolve_fit_partition_digest,
            grey_learning_process=grey_learning_process,
            clock=self.ctx.clock,
        )
        actual_type = getattr(self._runner, "controller_type", lambda: None)() if self._runner is not None else None
        if isinstance(actual_type, ControllerType):
            self._controller_name = actual_type.value
        self._runner_configuration_revision = getattr(self._runner, "configuration_revision", lambda: 0)()
        self._hold_learning = HoldLearningRuntime(
            runner=self._runner,
            model_store=model_store,
            persistence=persistence_worker,
            trajectory_repository=trajectory_repository,
            trace=self._control_trace,
            controller_name=self._controller_name,
            logger=self.ctx.event_log,
            initial_generation=self._runner_configuration_revision,
            learning_trajectory=self.ctx.learning_trajectory,
            clock=self.ctx.clock,
        )
        if not learning_evidence_available:
            self._hold_learning.mark_evidence_unavailable()

        self._configure_fan_authority()
        if self._runner is not None:
            self._framed_pulse.configure(
                self._runner.actuation_mode(),
                controller=cast(PulseControllerState, self.state.controller),
                timing=self.grill.auger_timing(),
                now=self.ctx.clock.monotonic(),
                calibration_command_revision=self._calibration_command_high_water,
            )
            self.state.cycle.ratio = self.state.cycle.raw_ratio = 0.0
            self.state.cycle.on_time = self.state.cycle.off_time = self.state.cycle.cycle_time = 0.0
            self.grill.auger_off()
            if self._controller_name == "mpc":
                try:
                    from controller.mpc_config import DEFAULT_MPC_CONFIG

                    selected_config = self.settings.get("controller", {}).get("config", {}).get("mpc", {})
                    defaults = dict(DEFAULT_MPC_CONFIG)
                    if isinstance(selected_config, Mapping):
                        defaults.update(selected_config)
                    migrate_mpc_learning_authority(defaults=defaults)
                except Exception as error:
                    self._hold_learning.mark_evidence_unavailable()
                    self._trace_warning(f"Model authority migration failed: {error}")
            self._hold_learning.restore_model(timestamp_ms=int(self.ctx.clock.wall_time() * 1_000))
            self._hold_learning.reconcile_activation()

        self.ctx.event_log.debug(
            "On Time = "
            + str(self.state.cycle.on_time)
            + ", OffTime = "
            + str(self.state.cycle.off_time)
            + ", CycleTime = "
            + str(self.state.cycle.cycle_time)
            + ", CycleRatio = "
            + str(self.state.cycle.ratio)
        )

        # The controller cadence starts after its own setup, independently of
        # the physical mode origin captured before setup begins.
        self.state.controller.cycle_start = self.ctx.clock.monotonic()
        self._last_solve_monotonic_s = self.ctx.clock.monotonic()
        self._seed_output_start_time = max(
            0.0,
            self._last_solve_monotonic_s,
        )
        if self._runner is not None and self._controller_name != ControllerType.MPC.value:
            initial_output = seed_output(
                self.state.cycle.ratio,
                self._last_solve_monotonic_s,
                lid_open=False,
                manual_override_active=False,
                auger_output=self.grill.get_output_status()["auger"],
            )
            self._set_output(initial_output, self.ctx.clock.wall_time())

    def setup_safety(self, ptemp) -> str:
        # Flameout is now a declarative pre_loop guard (GUARDS["Hold"], fired by
        # evaluate_phase in base.run before the loop). This override survives only
        # for the Hold-specific controller-build-failure abort: if the runner
        # failed to build (controller module load error), skip the work loop.
        return "Inactive" if self._controller_status == "Inactive" else "Active"

    def _hold_temperature_c(self, temperature: float) -> float:
        units = self.settings.get("globals", {}).get("units", "C")
        measured = float(temperature)
        if units == "C":
            return measured
        if units == "F":
            return (measured - 32.0) * 5.0 / 9.0
        raise ValueError("grill temperature units must be Celsius or Fahrenheit")

    def _estimator_seed_requirements(
        self,
        runner: _runner_mod.ControllerRunner,
    ) -> tuple[float, int]:
        requirements = runner.estimator_seed_requirements()
        if (
            isinstance(requirements, tuple)
            and len(requirements) == 2
            and isinstance(requirements[0], (int, float))
            and not isinstance(requirements[0], bool)
            and isfinite(float(requirements[0]))
            and float(requirements[0]) > 0.0
            and isinstance(requirements[1], int)
            and not isinstance(requirements[1], bool)
            and requirements[1] >= 0
        ):
            return float(requirements[0]), requirements[1]

        from controller.mpc_config import DEFAULT_MPC_CONFIG

        configured = self.settings.get("controller", {}).get("config", {}).get("mpc", {})
        values = dict(DEFAULT_MPC_CONFIG)
        if isinstance(configured, Mapping):
            values.update(configured)
        return float(values["theta"]), int(values["n_delay"])

    def _estimator_seed_generations(
        self,
        runner: _runner_mod.ControllerRunner,
    ) -> tuple[int, int]:
        status = self._runner_status()
        role_generation = self._model_role_generation(status)
        candidate_generation = 0
        for source in (
            status.get("activation"),
            status.get("adaptation"),
            status,
        ):
            if not isinstance(source, Mapping):
                continue
            value = source.get("candidate_generation")
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                candidate_generation = value
                break
        try:
            snapshot = runner.get_model_snapshot()
        except Exception:
            snapshot = None
        active_pair = snapshot.get("active_pair") if isinstance(snapshot, Mapping) else None
        if isinstance(active_pair, Mapping):
            active_role = active_pair.get("role_generation")
            active_candidate = active_pair.get("candidate_generation")
            if isinstance(active_role, int) and not isinstance(active_role, bool) and active_role >= 0:
                role_generation = active_role
            if isinstance(active_candidate, int) and not isinstance(active_candidate, bool) and active_candidate >= 0:
                candidate_generation = active_candidate
        return role_generation, candidate_generation

    def _seed_runner_before_first_solve(
        self,
        context: _HoldTickContext,
        source: _EstimatorSeedSource | None,
    ) -> None:
        if self._estimator_seeded or self._runner is None:
            return
        if self._controller_name != ControllerType.MPC.value:
            self._estimator_seeded = True
            # Open the observer on the same reading that starts the first
            # pulse, rather than collecting an uncommanded seed frame.
            self._first_solve_pending = self._controller_name == ControllerType.ADAPTIVE_HYBRID.value
            return

        from controller.mpc_model import EstimatorSeed

        runner = cast(_runner_mod.ControllerRunner, self._runner)
        theta, n_delay = self._estimator_seed_requirements(runner)
        required = 0 if n_delay == 0 else min(180, ceil((3.0 * theta) / 20.0))
        try:
            measured_c = self._hold_temperature_c(context.ptemp)
        except ValueError as error:
            if self._hold_learning is not None:
                self._hold_learning.mark_evidence_unavailable()
            self._estimator_seed_status = "uncertain"
            self._estimator_seed_digest = None
            self._estimator_seed_pre_roll_frames = 0
            self._estimator_seed_required_frames = required
            self._estimator_seeded = True
            self._trace_warning(f"Trajectory estimator seed unavailable: {error}")
            return
        seed_error: Exception | None = None
        if source is not None:

            def source_anchor() -> tuple[int, float]:
                recorded = source.estimator_seed_anchor()
                if (
                    isinstance(recorded, tuple)
                    and len(recorded) == 2
                    and isinstance(recorded[0], int)
                    and not isinstance(recorded[0], bool)
                    and isinstance(recorded[1], (int, float))
                    and isfinite(float(recorded[1]))
                ):
                    return recorded[0], float(recorded[1])
                return round(context.monotonic_s * 1_000), measured_c

            def candidate_seed(
                candidate_theta: float,
                candidate_n_delay: int,
            ):
                candidate_at_ms, candidate_temperature_c = source_anchor()
                return source.seed_for(
                    theta=candidate_theta,
                    n_delay=candidate_n_delay,
                    at_ms=candidate_at_ms,
                    measured_temp_c=candidate_temperature_c,
                )

            try:
                runner.bind_estimator_seed_source(candidate_seed)
            except Exception as error:
                self._trace_warning(f"Candidate trajectory seed source unavailable: {error}")
            try:
                anchor_ms, anchor_temperature_c = source_anchor()
                seed = source.seed_for(
                    theta=theta,
                    n_delay=n_delay,
                    at_ms=anchor_ms,
                    measured_temp_c=anchor_temperature_c,
                )
                if not isinstance(seed, EstimatorSeed):
                    raise TypeError("trajectory seed source returned an invalid seed")
            except Exception as error:
                seed_error = error
                seed = None
        else:
            seed = None

        if seed is None:
            status: Literal["absent", "uncertain"] = "uncertain" if seed_error is not None else "absent"
            digest = sha256(
                (f"mpc-estimator-seed-v1:{theta!r}:{n_delay}:{status}:no-compatible-pre-roll").encode()
            ).hexdigest()
            seed = EstimatorSeed(
                delay_states=(),
                chamber_temperature_c=measured_c,
                disturbance=0.0,
                segment_id="no-compatible-pre-roll",
                pre_roll_digest=digest,
                pre_roll_frame_count=0,
                required_frame_count=required,
                status=status,
            )
            if seed_error is not None:
                self._trace_warning(f"Trajectory estimator seed unavailable: {seed_error}")

        learning = self._hold_learning
        try:
            runner.seed_operating_state(seed)
        except Exception as error:
            if learning is not None:
                learning.mark_evidence_unavailable()
            self._trace_warning(f"MPC trajectory seed failed; selecting cold start: {error}")
            cold_digest = sha256(f"mpc-estimator-seed-v1:{theta!r}:{n_delay}:absent:cold-start".encode()).hexdigest()
            cold_seed = EstimatorSeed(
                delay_states=(),
                chamber_temperature_c=measured_c,
                disturbance=0.0,
                segment_id="no-compatible-pre-roll",
                pre_roll_digest=cold_digest,
                pre_roll_frame_count=0,
                required_frame_count=required,
                status="absent",
            )
            try:
                runner.seed_operating_state(cold_seed)
            except Exception as cold_error:
                if learning is not None:
                    learning.mark_evidence_unavailable()
                self._trace_warning(f"MPC estimator cold-start seed failed closed: {cold_error}")
                self._estimator_seed_status = "uncertain"
                self._estimator_seed_digest = cold_digest
                self._estimator_seed_pre_roll_frames = 0
                self._estimator_seed_required_frames = required
                return
            seed = cold_seed

        self._estimator_seed_status = seed.status
        self._estimator_seed_digest = seed.pre_roll_digest
        self._estimator_seed_pre_roll_frames = seed.pre_roll_frame_count
        self._estimator_seed_required_frames = seed.required_frame_count
        units = self.settings.get("globals", {}).get("units", "C")
        self._first_solve_temperature = (
            seed.chamber_temperature_c if units == "C" else seed.chamber_temperature_c * 9.0 / 5.0 + 32.0
        )
        self._initial_seed_output_pending = True
        self._first_solve_pending = True
        if learning is not None and seed.status in {"short", "absent", "uncertain"}:
            learning.set_seed_warmup_remaining(seed.required_frame_count - seed.pre_roll_frame_count)
        self._estimator_seeded = True
        role_generation, candidate_generation = self._estimator_seed_generations(runner)
        trace = self._control_trace
        try:
            recorded = trace is not None and trace.record_estimator_seed(
                seed,
                role_generation=role_generation,
                candidate_generation=candidate_generation,
                timestamp_ms=int(context.wall_time * 1_000),
            )
        except Exception as error:
            self._trace_warning(f"Estimator seed trace failed: {error}")
            recorded = False
        if not recorded:
            if learning is not None:
                learning.mark_evidence_unavailable()
            trajectory = self.ctx.learning_trajectory
            if trajectory is not None:
                trajectory.mark_trace_unavailable("estimator-seed-trace-publication-failed")

    def _adopt_runner_configuration(self, now, current_output_status):
        """Adopt one actually installed runner generation exactly once."""
        if self._admit_clock() is None:
            return
        self._close_passive_learning(durable=False)
        self._emit_trajectory_boundary(
            TrajectoryBreakReason.RESET,
            self.ctx.clock.wall_time(),
            "controller-update-reset",
            replacement=True,
        )
        runner = cast(_runner_mod.ControllerRunner, self._runner)

        retiring_generation = self._runner_configuration_revision
        trace = cast(ControlTraceSession, self._control_trace)
        learning = cast(HoldLearningRuntime, self._hold_learning)
        runtime = cast(FramedPulseRuntime, self._framed_pulse)
        if trace is not None:
            trace.record_safety(
                TraceSafetyContext(
                    event=SafetyEventType.CONTROLLER_RECONFIGURE,
                    inhibit_reason=InhibitReason.NONE,
                    result_revision=trace.update_state.result_revision,
                    detail="controller reconfigured",
                    timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                    monotonic_ms=round(self.ctx.clock.monotonic() * 1_000),
                )
            )
            trace.record_applied_interval(
                TraceAppliedIntervalContext(
                    timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                    monotonic_ms=round(self.ctx.clock.monotonic() * 1_000),
                    sample_complete=False,
                    realized_combustion_load=None,
                    controls_fan=self.state.controller.controls_fan,
                )
            )
        controller = self.state.controller
        already_reset = controller.pulse_frame_calibration_status == "cancelled"
        if not already_reset and not self._cancel_active_framed_calibration(
            "reset",
            now=now,
            ptemp=self._last_ptemp,
            reset_reason=PulseResetReason.MODE_CHANGE,
            inhibit_reason=InhibitReason.SAFETY,
            terminal_feedback=False,
            safety_event=None,
            safety_detail="",
            notify_runner=False,
        ):
            self._inhibit_framed_pulse(
                PulseResetReason.MODE_CHANGE,
                now,
                InhibitReason.SAFETY,
                ptemp=self._last_ptemp,
                terminal_feedback=False,
            )
        if self._admit_clock() is None:
            return
        self.ctx.event_log.info("Controller reinitialized with updated settings")
        learning.reconcile_outcomes(self.ctx.clock.wall_time())
        installed_generation = runner.configuration_revision()
        learning.retire_generation(retiring_generation)
        trace.rotate(runner_snapshot_fallback_safe=not runner.runs_async())
        actual_type = runner.controller_type()
        self._controller_name = (
            actual_type.value if isinstance(actual_type, ControllerType) else self.settings["controller"]["selected"]
        )
        if self._admit_clock() is None:
            return
        runtime.configure(
            runner.actuation_mode(),
            controller=cast(PulseControllerState, self.state.controller),
            timing=self.grill.auger_timing(),
            now=self.ctx.clock.monotonic(),
            calibration_command_revision=self._calibration_command_high_water,
        )
        self.state.cycle.ratio = self.state.cycle.raw_ratio = 0.0
        self.state.cycle.on_time = self.state.cycle.off_time = self.state.cycle.cycle_time = 0.0
        self.grill.auger_off()
        learning.restore_model(
            timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
            controller_name=self._controller_name,
        )
        learning.reconcile_activation()
        self._configure_fan_authority()
        self._runner_configuration_revision = installed_generation
        self._hybrid_inhibited_revision = 0
        context = self._trace_session_context()
        identity = (
            None
            if trace is None or context is None
            else trace.ensure_open(context, timestamp_ms=int(self.ctx.clock.wall_time() * 1_000))
        )
        self._bind_trajectory_trace(identity)
        if identity is not None:
            learning.bind_generation(installed_generation)
        learning.reconcile_outcomes(self.ctx.clock.wall_time())
        self._estimator_seeded = False
        self._estimator_seed_status = None
        self._estimator_seed_digest = None
        self._estimator_seed_pre_roll_frames = 0
        self._estimator_seed_required_frames = 0
        self._first_solve_temperature = None
        self._initial_seed_output_pending = False
        self._seed_output_start_time = self.ctx.clock.monotonic()
        self._manual_seed_output_start_time = None
        self._deferred_seed_output = None
        self._deferred_seed_output_dispatch = True
        self._deferred_seed_output_revision = 0
        self._first_solve_pending = False
        self._last_target = None
        if self._controller_name != ControllerType.MPC.value:
            initial_output = seed_output(
                self.state.cycle.ratio,
                self._seed_output_start_time,
                lid_open=self.state.lid.open_detected,
                manual_override_active=self.state.manual_override["auger"] > now,
                auger_output=False,
            )
            self._set_output(initial_output, self.ctx.clock.wall_time())
            self._seed_output_start_time = None

    def _retarget_running_controller(self) -> None:
        """Give a new setpoint to the controller that is already running.

        The alternative -- and what a setpoint change used to do -- is to raise
        control['updated'], break the work cycle and re-enter Hold, which builds
        a new controller core. For a PID that costs the integrator, which
        set_target resets anyway; for the MPC it costs the state estimator, the
        online learner and any calibration run in progress.

        The first tick applies the target after trajectory seeding is complete.
        """
        try:
            target = float(self.control["primary_setpoint"])
        except KeyError, TypeError, ValueError:
            return
        previous, self._last_target = self._last_target, target
        if previous == target or self._runner is None:
            return
        self._runner.set_target(target)

    def _publish_safety_ceiling(self, now: float) -> None:
        """Push the grill's configured maximum down to the controller.

        Match the pre-act safety guard, including the temporary Sear ceiling.
        The stored safety setting is never changed.
        """
        try:
            configured = (
                sear_shutdown(self.settings) if sear_active(self.control) else self.settings["safety"]["maxtemp"]
            )
            units = self.settings["globals"]["units"]
            if isinstance(configured, bool) or not isinstance(configured, (int, float)) or not isfinite(configured):
                raise ValueError("grill maximum temperature is not finite")
            if units == "F":
                ceiling_c = (float(configured) - 32.0) * 5.0 / 9.0
            elif units == "C":
                ceiling_c = float(configured)
            else:
                raise ValueError("grill temperature units must be Celsius or Fahrenheit")
            self._runner.set_safety_ceiling_c(ceiling_c)
        except (KeyError, NotImplementedError, TypeError, ValueError) as error:
            if self._safety_ceiling_fault != str(error):
                self._safety_ceiling_fault = str(error)
                trace = self._control_trace
                if trace is not None:
                    trace.record_safety(
                        TraceSafetyContext(
                            event=SafetyEventType.SCHEDULER_RESET,
                            inhibit_reason=InhibitReason.SAFETY,
                            result_revision=trace.update_state.result_revision,
                            detail=f"cannot read the grill maximum temperature: {error}",
                            timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                            monotonic_ms=round(self.ctx.clock.monotonic() * 1_000),
                        )
                    )
            return
        self._safety_ceiling_fault = None

    def _consume_calibration_command(self, now: float) -> None:
        """Forward each control-plane revision once before its next controller solve."""
        raw = self.control.get("mpc_calibration")
        if not isinstance(raw, dict):
            return
        revision = raw.get("revision")
        if not isinstance(revision, int) or revision <= self._calibration_command_high_water:
            return
        controller = self.state.controller
        try:
            command = CalibrationCommand(
                action=raw["action"],
                command_revision=revision,
                ambient_c=raw["ambient_c"],
                ambient_source=raw["ambient_source"],
                empty_grill_confirmed=raw["empty_grill_confirmed"],
                pellets_confirmed=raw["pellets_confirmed"],
            )
            self._runner.request_calibration(command)
        except (KeyError, NotImplementedError, TypeError, ValueError) as error:
            # Consume the revision anyway. Its content is fixed, so no later
            # tick can build it, and leaving it unconsumed re-attempted the
            # same command every tick for the rest of the cook -- calibration
            # never started, and the only record was a trace event. A operator
            # is told, because "nothing happened" is what they would otherwise
            # see. Re-entering Hold reconsiders it, which is what makes a
            # command rejected for a controller that cannot calibrate usable
            # again once one that can is configured.
            self._calibration_command_high_water = revision
            self.ctx.event_log.error(f"Rejected calibration command revision {revision}: {error}")
            trace = self._control_trace
            if trace is not None:
                trace.record_safety(
                    TraceSafetyContext(
                        event=SafetyEventType.SCHEDULER_RESET,
                        inhibit_reason=InhibitReason.SAFETY,
                        result_revision=trace.update_state.result_revision,
                        detail=f"invalid calibration command: {error}",
                        timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                        monotonic_ms=round(self.ctx.clock.monotonic() * 1_000),
                    )
                )
            return
        self._calibration_command_high_water = revision
        controller.calibration_command_revision = revision

    def _admit_calibration_cancellation(
        self,
        result: _runner_mod.ControllerUpdateResult,
        now: float,
    ) -> _CalibrationCancellation | None:
        calibration = result.calibration
        if calibration is None or not calibration.active or calibration.probe_q == 0.0:
            return None
        raw = self.control.get("mpc_calibration")
        if self.state.lid.open_detected:
            reason = "lid_open"
        elif self.state.manual_override["auger"] >= now or sear_active(self.control):
            reason = "manual_override"
        elif result.stale_state is ResultStaleState.STALE:
            reason = "stale_result"
        elif self.control.get("controller_update"):
            reason = "reset"
        elif self.control.get("mode") != Mode.HOLD:
            reason = "safety"
        elif isinstance(raw, dict):
            revision = raw.get("revision")
            action = raw.get("action")
            if (
                isinstance(revision, int)
                and revision > calibration.command_revision
                and action in {"pause", "stop", "reset-progress"}
            ):
                reason = f"operator_{action}"
            else:
                return None
        else:
            return None
        operator_action = reason.removeprefix("operator_")
        if (
            reason.startswith("operator_")
            and isinstance(raw, dict)
            and isinstance(raw.get("revision"), int)
            and operator_action in {"pause", "stop", "reset-progress"}
        ):
            cancellation_command_revision = raw["revision"]
            cancellation_command_action = cast(
                Literal["pause", "stop", "reset-progress"],
                operator_action,
            )
        else:
            cancellation_command_revision = 0
            cancellation_command_action = "safety-cancel"
        return _CalibrationCancellation(
            reason=reason,
            reset_reason=PulseResetReason.SAFETY,
            inhibit_reason=InhibitReason.SAFETY,
            cancellation_command_revision=cancellation_command_revision,
            cancellation_command_action=cancellation_command_action,
            notify_runner=not reason.startswith("operator_"),
            terminal_feedback=True,
            report_feedback=True,
            safety_event=SafetyEventType.SCHEDULER_RESET,
            safety_detail=f"calibration probe cancelled: {reason}",
            safety_result_revision=result.revision,
            calibration_command_revision=calibration.command_revision,
            calibration_command_action=calibration.command_action,
            calibration_command_generation=calibration.command_generation,
            calibration_stage=calibration.stage,
            calibration_completed_stages=tuple(calibration.completed_stages),
        )

    def _result_matches_cancelled_frame(
        self,
        result: _runner_mod.ControllerUpdateResult,
    ) -> bool:
        calibration = result.calibration
        controller = self.state.controller
        return (
            calibration is not None
            and calibration.active
            and calibration.probe_q != 0.0
            and controller.pulse_frame_calibration_status == "cancelled"
            and controller.pulse_frame_calibration_cancellation_reason is not None
            and controller.pulse_frame_calibration_command_revision == calibration.command_revision
            and controller.pulse_frame_calibration_command_action == calibration.command_action
            and controller.pulse_frame_calibration_command_generation == calibration.command_generation
        )

    def _route_calibration_cancellation(
        self,
        cancellation: _CalibrationCancellation,
        *,
        now: float,
        ptemp: float | None,
    ) -> None:
        self._inhibit_framed_pulse(
            cancellation.reset_reason,
            now,
            cancellation.inhibit_reason,
            ptemp=ptemp,
            terminal_feedback=cancellation.terminal_feedback,
            report_feedback=cancellation.report_feedback,
            cancellation_reason=cancellation.reason,
            cancellation_command_revision=(cancellation.cancellation_command_revision),
            cancellation_command_action=(cancellation.cancellation_command_action),
            safety_event=cancellation.safety_event,
            safety_detail=cancellation.safety_detail,
            safety_result_revision=cancellation.safety_result_revision,
        )
        if cancellation.notify_runner:
            self._runner.cancel_calibration(cancellation.reason)

    def _result_matches_cancelled_projection(
        self,
        result: _runner_mod.ControllerUpdateResult,
    ) -> bool:
        calibration = result.calibration
        controller = self.state.controller
        return (
            calibration is not None
            and calibration.active
            and calibration.probe_q != 0.0
            and controller.pulse_calibration_cancellation_reason is not None
            and controller.pulse_calibration_command_revision == calibration.command_revision
            and controller.pulse_calibration_command_action == calibration.command_action
            and controller.pulse_calibration_command_generation == calibration.command_generation
        )

    def _cancel_active_framed_calibration(
        self,
        reason: str,
        *,
        now: float,
        ptemp: float | None,
        reset_reason: PulseResetReason,
        inhibit_reason: InhibitReason,
        terminal_feedback: bool,
        safety_event: SafetyEventType | None,
        safety_detail: str,
        notify_runner: bool = True,
        cancellation_command_revision: int = 0,
        cancellation_command_action: Literal[
            "pause",
            "stop",
            "reset-progress",
            "safety-cancel",
        ] = "safety-cancel",
    ) -> bool:
        if self._runner is None:
            return False
        controller = self.state.controller
        probe_load = controller.pulse_frame_calibration_probe_load
        if (
            controller.pulse_frame_calibration_status != "active"
            or isinstance(probe_load, bool)
            or not isinstance(probe_load, int | float)
            or probe_load == 0.0
        ):
            return False
        self._route_calibration_cancellation(
            _CalibrationCancellation(
                reason=reason,
                reset_reason=reset_reason,
                inhibit_reason=inhibit_reason,
                cancellation_command_revision=cancellation_command_revision,
                cancellation_command_action=cancellation_command_action,
                notify_runner=notify_runner,
                terminal_feedback=terminal_feedback,
                report_feedback=False,
                safety_event=safety_event,
                safety_detail=safety_detail,
                safety_result_revision=(controller.pulse_frame_result_revision),
                calibration_command_revision=(controller.pulse_frame_calibration_command_revision),
                calibration_command_action=(controller.pulse_frame_calibration_command_action),
                calibration_command_generation=(controller.pulse_frame_calibration_command_generation),
                calibration_stage=controller.pulse_frame_calibration_stage,
                calibration_completed_stages=tuple(controller.pulse_frame_calibration_completed_stages),
            ),
            now=now,
            ptemp=ptemp,
        )
        return True

    def _cancel_newer_operator_command(
        self,
        *,
        now: float,
        ptemp: float,
    ) -> bool:
        controller = self.state.controller
        control = self.control
        if control is None:
            return False
        raw = control.get("mpc_calibration")
        if not isinstance(raw, dict):
            return False
        revision = raw.get("revision")
        action = raw.get("action")
        if (
            not isinstance(revision, int)
            or revision <= controller.pulse_frame_calibration_command_revision
            or action not in {"pause", "stop", "reset-progress"}
        ):
            return False
        if action == "reset-progress":
            self._emit_trajectory_boundary(
                TrajectoryBreakReason.RESET,
                self.ctx.clock.wall_time(),
                "operator-reset-progress",
            )
        return self._cancel_active_framed_calibration(
            f"operator_{action}",
            now=now,
            ptemp=ptemp,
            reset_reason=PulseResetReason.SAFETY,
            inhibit_reason=InhibitReason.SAFETY,
            terminal_feedback=True,
            safety_event=SafetyEventType.SCHEDULER_RESET,
            safety_detail=f"calibration probe cancelled: operator_{action}",
            notify_runner=False,
            cancellation_command_revision=revision,
            cancellation_command_action=cast(
                Literal["pause", "stop", "reset-progress"],
                action,
            ),
        )

    @staticmethod
    def _without_calibration_probe(
        result: _runner_mod.ControllerUpdateResult,
    ) -> _runner_mod.ControllerUpdateResult:
        """Return the same completed result with its exact baseline allocation."""
        baseline = result.baseline_allocation
        calibration = result.calibration
        if calibration is None:
            return result
        if baseline is None:
            return replace(
                result,
                cycle_ratio=0.0,
                fan=None,
                allocation=None,
                calibration=replace(
                    calibration,
                    active=False,
                    probe_q=0.0,
                ),
            )
        return replace(
            result,
            cycle_ratio=baseline.auger_duty,
            fan=None if baseline.fan_duty is None else {"duty": baseline.fan_duty},
            allocation=baseline,
            calibration=replace(calibration, active=False, probe_q=0.0),
        )

    def _cancel_calibration_probe(
        self,
        result: _runner_mod.ControllerUpdateResult,
        cancellation: _CalibrationCancellation,
        now: float,
        ptemp: float,
    ) -> _runner_mod.ControllerUpdateResult:
        """Route one admitted cancellation before restoring the exact baseline."""
        self._route_calibration_cancellation(
            cancellation,
            now=now,
            ptemp=ptemp,
        )
        return self._without_calibration_probe(result)

    def on_tick(
        self,
        now: float,
        ptemp: float,
        current_output_status: Mapping[str, bool | int | float],
    ) -> None:
        if self._teardown.discontinuity_reason is not None:
            return
        self._last_now = now
        seed_source: _EstimatorSeedSource | None = None
        if self._runner is not None:
            trajectory = self.ctx.learning_trajectory
            if trajectory is not None and not isinstance(
                trajectory,
                _EstimatorSeedSource,
            ):
                raise TypeError("learning trajectory is missing the estimator seed capability")
            seed_source = trajectory
        context = self._adopt_tick_configuration_and_session(
            now,
            ptemp,
            current_output_status,
        )
        if self._manual_fan_active(now):
            self._track_manual_fan(True, now)
        if self._admit_clock() is None:
            return
        if (
            self._controller_name == ControllerType.ADAPTIVE_HYBRID.value
            and self._hold_learning is not None
            and self._hold_learning.submitted_restore_authority is not None
        ):
            # A threaded handoff has already shut off the old controller's fuel.
            # Do not latch its cached command while the new model is unverified.
            self._release_expired_manual_auger(context)
            return
        self._seed_runner_before_first_solve(context, seed_source)
        if self._controller_name == ControllerType.MPC.value and not self._estimator_seeded:
            return
        context = self._release_expired_manual_auger(context)
        calibration_handled = self._publish_safety_ceiling_and_consume_calibration(context)
        context = replace(
            context,
            calibration_handled=(context.calibration_handled or calibration_handled),
        )
        runner_result = self._submit_obtain_and_handle_calibration_cancellation(context)
        if self._admit_clock() is None:
            return
        if self._controller_name == ControllerType.ADAPTIVE_HYBRID.value and self._first_solve_pending:
            return
        inhibition = self._decide_safety_manual_lid_inhibition(context, runner_result)
        context = self._update_sear(context, inhibition)
        framed_pulse = self._advance_or_reset_framed_pulse(
            context,
            runner_result,
            inhibition,
        )
        if self._teardown.discontinuity_reason is not None:
            return
        self._command_grill_hardware(framed_pulse)
        if self._teardown.discontinuity_reason is not None:
            return
        if self._deferred_seed_output is not None:
            deferred = self._deferred_seed_output
            self._set_output(
                deferred,
                self.ctx.clock.wall_time(),
                producing_revision=self._deferred_seed_output_revision,
                producing_calibration_revision=0,
                producing_calibration_action="none",
                producing_calibration_generation=0,
                sample_complete=False,
                dispatch=self._deferred_seed_output_dispatch,
            )
            if not self._deferred_seed_output_dispatch and context.trace is not None:
                context.trace.record_applied_interval(
                    TraceAppliedIntervalContext(
                        timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                        monotonic_ms=round(context.monotonic_s * 1_000),
                        sample_complete=True,
                        realized_combustion_load=deferred.ratio,
                        controls_fan=self.state.controller.controls_fan,
                    )
                )
            self._deferred_seed_output = None
            self._deferred_seed_output_dispatch = True
            self._deferred_seed_output_revision = 0
        self._dispatch_framed_trace_and_feedback(context, framed_pulse)
        self._apply_hold_lid_fan_hardware_and_state(context, inhibition.lid_will_open)
        self._flush_tick_trace(context.trace)

    def _hold_output_status(
        self,
        current_output_status: Mapping[str, bool | int | float],
    ) -> _HoldOutputStatus:
        return _HoldOutputStatus(
            auger=bool(current_output_status["auger"]),
            fan=bool(current_output_status["fan"]),
            pwm=(current_output_status["pwm"] if self.settings["platform"]["dc_fan"] else None),
        )

    def _adopt_tick_configuration_and_session(
        self,
        now: float,
        ptemp: float,
        current_output_status: Mapping[str, bool | int | float],
    ) -> _HoldTickContext:
        ctx = self.ctx
        control = self.control
        self._last_ptemp = float(ptemp)
        self._last_ptemp_monotonic_s = self._last_probe_monotonic_s
        runner_adopted = False
        runner_revision = getattr(self._runner, "configuration_revision", lambda: 0)()
        if runner_revision != self._runner_configuration_revision:
            self._adopt_runner_configuration(now, current_output_status)
            runner_adopted = True
            current_output_status = self.grill.get_output_status()
        else:
            self._refresh_fan_authority()
        trace = self._control_trace
        if (
            self._controller_name == ControllerType.ADAPTIVE_HYBRID.value
            and self._hold_learning is not None
            and self._hold_learning.submitted_restore_authority is not None
        ):
            self._hold_learning.reconcile_outcomes(self.ctx.clock.wall_time())
        session_context = self._trace_session_context()
        previous_identity = None if trace is None else trace.identity
        identity = (
            None
            if trace is None or session_context is None
            else trace.ensure_open(session_context, timestamp_ms=int(self.ctx.clock.wall_time() * 1_000))
        )
        self._bind_trajectory_trace(identity)
        learning = self._hold_learning
        if previous_identity is None and identity is not None and learning is not None:
            learning.bind_generation(self._runner_configuration_revision)
        if learning is not None:
            learning.reconcile_activation()
            learning.drain_activation_events()
            controller_status = self._runner_status()
            activation_status = controller_status.get("activation")
            seed_refresh_status = (
                activation_status.get("seed_refresh_status") if isinstance(activation_status, Mapping) else None
            )
            if seed_refresh_status in {"short", "absent", "uncertain"}:
                learning.mark_evidence_unavailable()
        active_calibration_reset = False

        if control["controller_update"]:
            active_calibration_reset = self._cancel_active_framed_calibration(
                "reset",
                now=now,
                ptemp=ptemp,
                reset_reason=PulseResetReason.MODE_CHANGE,
                inhibit_reason=InhibitReason.SAFETY,
                terminal_feedback=False,
                safety_event=None,
                safety_detail="",
            )
            control["controller_update"] = False
            ctx.store.write_control_snapshot(control, origin="control")
            self.settings = ctx.store.read_settings()
            if not active_calibration_reset:
                self._inhibit_framed_pulse(
                    PulseResetReason.MODE_CHANGE,
                    now,
                    InhibitReason.SAFETY,
                    ptemp=ptemp,
                    terminal_feedback=False,
                    report_feedback=False,
                )
            self._controller_status = self._runner.reconfigure(
                self.settings,
                control,
                logger=ctx.control_log,
            )
            if self._controller_status == "Active" and (
                getattr(self._runner, "configuration_revision", lambda: 0)() != self._runner_configuration_revision
            ):
                self._adopt_runner_configuration(now, current_output_status)
                runner_adopted = True
                current_output_status = self.grill.get_output_status()
            elif self._controller_status != "Active" and trace is not None:
                trace.record_safety(
                    TraceSafetyContext(
                        event=SafetyEventType.CONTROLLER_FALLBACK,
                        inhibit_reason=InhibitReason.SAFETY,
                        result_revision=trace.update_state.result_revision,
                        detail="controller reconfigure fell back",
                        timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                        monotonic_ms=round(self.ctx.clock.monotonic() * 1_000),
                    )
                )

        return _HoldTickContext(
            wall_time=self.ctx.clock.wall_time(),
            monotonic_s=now,
            ptemp=ptemp,
            acquired_at_s=self._last_probe_monotonic_s,
            output_status=self._hold_output_status(current_output_status),
            trace=trace,
            active_calibration_reset=active_calibration_reset,
            calibration_handled=(
                self.state.controller.pulse_frame_calibration_status == "cancelled"
                and self.state.controller.pulse_calibration_status != "inactive"
            ),
            runner_adopted=runner_adopted,
        )

    def _release_expired_manual_auger(
        self,
        context: _HoldTickContext,
    ) -> _HoldTickContext:
        manual_auger_until = self.state.manual_override["auger"]
        if manual_auger_until == 0 or manual_auger_until >= context.monotonic_s:
            return context
        self._on_manual_release(
            "auger",
            context.monotonic_s,
            reseed=not context.runner_adopted,
        )
        current_output_status = self.grill.get_output_status()
        return replace(
            context,
            output_status=self._hold_output_status(current_output_status),
        )

    def _publish_safety_ceiling_and_consume_calibration(
        self,
        context: _HoldTickContext,
    ) -> bool:
        self._retarget_running_controller()
        self._publish_safety_ceiling(context.monotonic_s)
        calibration_handled = self._cancel_newer_operator_command(
            now=context.monotonic_s,
            ptemp=context.ptemp,
        )
        self._consume_calibration_command(context.monotonic_s)
        return calibration_handled

    def _submit_obtain_and_handle_calibration_cancellation(
        self,
        context: _HoldTickContext,
    ) -> _HoldRunnerResult:
        # Feed the runner every tick so a threaded core always has a fresh temp
        # to solve; for the synchronous runner this just stores the latest temp,
        # so the value read at the gate below is unchanged.
        runner = cast(_runner_mod.ControllerRunner, self._runner)
        submitted_temperature = (
            context.ptemp if self._first_solve_temperature is None else self._first_solve_temperature
        )
        self._first_solve_temperature = None
        runner.submit(
            submitted_temperature,
            acquired_at_s=None if self._coast_air_interrupted else context.acquired_at_s,
        )
        learning = cast(HoldLearningRuntime, self._hold_learning)
        learning.reconcile_outcomes(self.ctx.clock.wall_time())
        runtime = cast(FramedPulseRuntime, self._framed_pulse)
        controller_interval = runner.control_period() or runtime.frame_seconds
        if (
            not self._first_solve_pending
            and (context.monotonic_s - self._last_solve_monotonic_s) <= controller_interval
        ):
            return _HoldRunnerResult(
                result=None,
                calibration_pending=context.calibration_handled,
                controller_interval=controller_interval,
                cancellation_reason=None,
                calibration=None,
                calibration_handled=context.calibration_handled,
            )
        waiting_for_first_solve = self._first_solve_pending
        result = runner.latest()
        incomplete_first_solve = result is not None and (
            result.revision <= 0
            or result.solve_start_monotonic is None
            or result.solve_end_monotonic is None
            or result.solve_duration_seconds is None
            or result.completed_wall_time is None
        )
        if result is None or (waiting_for_first_solve and incomplete_first_solve):
            return _HoldRunnerResult(
                result=None,
                calibration_pending=context.calibration_handled,
                controller_interval=controller_interval,
                cancellation_reason=None,
                calibration=None,
                calibration_handled=context.calibration_handled,
            )
        if waiting_for_first_solve:
            self._first_solve_pending = False
        if self._initial_seed_output_pending:
            manual_override_active = self.state.manual_override["auger"] > context.monotonic_s
            if manual_override_active:
                applied_state = None if context.trace is None else context.trace.applied_state
                if self._manual_seed_output_start_time is not None:
                    manual_start_ms = int(self._manual_seed_output_start_time * 1_000)
                elif self._seed_output_start_time is not None:
                    manual_start_ms = int(self._seed_output_start_time * 1_000)
                elif (
                    applied_state is not None
                    and applied_state.output_source is OutputSource.MANUAL_OVERRIDE
                    and applied_state.interval_start_ms is not None
                ):
                    manual_start_ms = applied_state.interval_start_ms
                else:
                    manual_start_ms = round(context.monotonic_s * 1_000)
                initial_output = seed_output(
                    1.0 if context.output_status.auger else 0.0,
                    max(0, manual_start_ms) / 1_000,
                    lid_open=self.state.lid.open_detected,
                    manual_override_active=True,
                    auger_output=context.output_status.auger,
                )
                self._deferred_seed_output_dispatch = False
                self._deferred_seed_output_revision = max(1, result.revision)
            else:
                initial_output = seed_output(
                    self.state.cycle.ratio,
                    context.monotonic_s,
                    lid_open=self.state.lid.open_detected,
                    manual_override_active=False,
                    auger_output=context.output_status.auger,
                )
                self._deferred_seed_output_dispatch = True
                self._deferred_seed_output_revision = 0
            self._deferred_seed_output = initial_output
            self._initial_seed_output_pending = False
            self._seed_output_start_time = None
            self._manual_seed_output_start_time = None
        learning.drain_activation_events()
        cancellation: _CalibrationCancellation | None = None
        matched_cancelled_identity = self._result_matches_cancelled_frame(
            result
        ) or self._result_matches_cancelled_projection(result)
        calibration = result.calibration
        inactive_acknowledgement = context.calibration_handled and (calibration is None or not calibration.active)
        calibration_handled = context.active_calibration_reset or inactive_acknowledgement or matched_cancelled_identity
        calibration_pending = matched_cancelled_identity
        if calibration_handled:
            result = self._without_calibration_probe(result)
        else:
            cancellation = self._admit_calibration_cancellation(
                result,
                context.monotonic_s,
            )
            if cancellation is not None:
                result = self._cancel_calibration_probe(
                    result,
                    cancellation,
                    context.monotonic_s,
                    context.ptemp,
                )
        cancellation_reason = None if cancellation is None else cancellation.reason
        calibration = (
            learning.handoff_calibration(
                result.calibration,
                result_revision=result.revision,
                timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
            )
            if learning is not None
            else None
        )
        if isinstance(result.diagnostics, MpcTraceDiagnostics):
            self._observe_reachability_advisory(result.diagnostics)
        return _HoldRunnerResult(
            result=result,
            calibration_pending=calibration_pending,
            controller_interval=controller_interval,
            cancellation_reason=cancellation_reason,
            calibration=calibration,
            calibration_handled=calibration_handled,
        )

    def _decide_safety_manual_lid_inhibition(
        self,
        context: _HoldTickContext,
        runner_result: _HoldRunnerResult,
    ) -> _HoldInhibitionDecision:
        control = self.control
        settings = self.settings
        result = runner_result.result
        calibration = runner_result.calibration
        framed_feedback_due = result is not None
        if result is not None:
            controller = self.state.controller
            controller.cycle_start = context.monotonic_s
            self._last_solve_monotonic_s = context.monotonic_s
            if result.revision > 0 and (
                result.revision > controller.pulse_result_revision
                or runner_result.cancellation_reason is not None
                or runner_result.calibration_handled
            ):
                controller.output = result.cycle_ratio
                controller.pulse_result_revision = result.revision
                controller.pulse_requested_duty = max(0.0, min(1.0, result.cycle_ratio))
                direct_pid = self._controller_name == ControllerType.PID.value and result.allocation is None
                if direct_pid:
                    # PID commands duty directly. Normalize it for the physical
                    # journal without inventing an allocator result or changing duty.
                    controller.pulse_combustion_load = normalized_load_from_auger_duty(
                        controller.pulse_requested_duty, u_max=settings["cycle_data"]["u_max"]
                    )
                else:
                    controller.pulse_combustion_load = (
                        result.allocation.normalized_combustion_load if result.allocation is not None else None
                    )
                controller.pulse_baseline_combustion_load = (
                    result.baseline_allocation.normalized_combustion_load
                    if result.baseline_allocation is not None
                    else controller.pulse_combustion_load or 0.0
                )
                controller.pulse_calibration_probe_load = 0.0 if calibration is None else calibration.probe_load
                controller.pulse_calibration_stage = None if calibration is None else calibration.stage
                controller.pulse_calibration_completed_stages = (
                    () if calibration is None else calibration.completed_stages
                )
                controller.pulse_maximum_duty = result.allocation.u_max if result.allocation is not None else 1.0
                if direct_pid:
                    controller.pulse_maximum_duty = settings["cycle_data"]["u_max"]
                controller.pulse_allocator_revision = (
                    result.allocation.allocator_revision if result.allocation is not None else 0
                )
                controller.pulse_allocation_clamp_reasons = (
                    tuple(
                        reason
                        for reason in (
                            result.allocation.auger_clamp_reason,
                            result.allocation.fan_clamp_reason,
                        )
                        if reason is not AllocationClampReason.NONE
                    )
                    if result.allocation is not None
                    else ()
                )
                controller.pulse_baseline_allocation = result.baseline_allocation
                controller.pulse_combined_allocation = result.allocation
                controller.pulse_calibration_command_revision = (
                    0 if calibration is None else calibration.command_revision
                )
                controller.pulse_calibration_command_action = (
                    "none" if calibration is None else calibration.command_action
                )
                controller.pulse_calibration_command_generation = (
                    0 if calibration is None else calibration.command_generation
                )
                if runner_result.cancellation_reason is not None:
                    controller.pulse_calibration_cancellation_reason = runner_result.cancellation_reason
                elif not runner_result.calibration_handled:
                    controller.pulse_calibration_cancellation_reason = (
                        None if calibration is None else calibration.reason
                    )
                controller.pulse_calibration_status = "inactive" if calibration is None else calibration.status
                controller.pulse_allocation_evidence_checked = not direct_pid
                controller.pulse_allocation_result_revision = result.revision if result.allocation is not None else None
                controller.pulse_requested_fan_duty = result.fan["duty"] if result.fan is not None else None
            controller.pulse_stale_command = result.stale_state is ResultStaleState.STALE

        lid_will_open = (
            self.state.target_temp_achieved
            and settings["cycle_data"]["LidOpenDetectEnabled"]
            and context.ptemp < control["primary_setpoint"] * ((100 - settings["cycle_data"]["LidOpenThreshold"]) / 100)
        )
        permit_framed_pulse = (
            not self.state.controller.pulse_stale_command
            and self.state.manual_override["auger"] < context.monotonic_s
            and not self.state.lid.open_detected
            and not runner_result.calibration_pending
        )
        return _HoldInhibitionDecision(
            lid_will_open=lid_will_open,
            permit_framed_pulse=permit_framed_pulse,
            framed_feedback_due=framed_feedback_due,
        )

    def _update_sear(self, context: _HoldTickContext, inhibition: _HoldInhibitionDecision) -> _HoldTickContext:
        """Switch fuel authority without carrying pulse credit across a takeover."""
        controller = self.state.controller
        duty = None
        if sear_active(self.control) and inhibition.permit_framed_pulse and controller.pulse_result_revision > 0:
            maximum = min(controller.pulse_maximum_duty, self.settings["cycle_data"]["u_max"])
            duty = maximum if context.ptemp < sear_target(self.settings) else 0.0
        if duty == self._sear_duty:
            return context
        previous = self._sear_duty
        self._sear_duty = duty
        if not inhibition.permit_framed_pulse:
            # An existing lid, manual or safety inhibition already owns the outputs.
            return context
        if previous is None:
            self._emit_trajectory_boundary(TrajectoryBreakReason.MANUAL, self.ctx.clock.wall_time(), "sear")
        event = SafetyEventType.MANUAL_RELEASE if duty is None else SafetyEventType.MANUAL_TAKEOVER
        detail = "Sear off" if duty is None else "Sear target reached" if duty == 0 else "Sear on"
        if not self._cancel_active_framed_calibration(
            "manual_override",
            now=context.monotonic_s,
            ptemp=context.ptemp,
            reset_reason=PulseResetReason.MANUAL,
            inhibit_reason=InhibitReason.MANUAL_OVERRIDE,
            terminal_feedback=True,
            safety_event=event,
            safety_detail=detail,
        ):
            self._inhibit_framed_pulse(
                PulseResetReason.MANUAL,
                context.monotonic_s,
                InhibitReason.MANUAL_OVERRIDE,
                ptemp=context.ptemp,
                terminal_feedback=True,
                safety_event=event,
                safety_detail=detail,
            )
        return replace(context, output_status=self._hold_output_status(self.grill.get_output_status()))

    def _advance_or_reset_framed_pulse(
        self,
        context: _HoldTickContext,
        runner_result: _HoldRunnerResult,
        inhibition: _HoldInhibitionDecision,
    ) -> _HoldFramedPulse:
        result = runner_result.result
        controller = self.state.controller
        if not controller.controls_fan:
            controller.fan_duty = self._actual_fan_duty(context.output_status)
        learning = self._hold_learning
        hybrid = self._controller_name == ControllerType.ADAPTIVE_HYBRID.value
        if hybrid and (not inhibition.permit_framed_pulse or self._sear_duty is not None):
            self._hybrid_inhibited_revision = controller.pulse_result_revision
        if result is not None:
            control = self.control
            if (
                controller.pulse_stale_command
                and runner_result.cancellation_reason is None
                and not runner_result.calibration_handled
            ):
                self._inhibit_framed_pulse(
                    PulseResetReason.SAFETY,
                    context.monotonic_s,
                    InhibitReason.STALE_COMMAND,
                    ptemp=context.ptemp,
                    terminal_feedback=True,
                    report_feedback=True,
                )
            self.state.cycle.ratio = self.state.cycle.raw_ratio = controller.pulse_requested_duty
            self.state.cycle.on_time = self.state.cycle.off_time = self.state.cycle.cycle_time = 0.0
            trace = context.trace
            if trace is not None:
                applied_state = trace.applied_state
                lifecycle = (
                    parse_model_lifecycle_payload(result.diagnostics.model_lifecycle)
                    if isinstance(result.diagnostics, MpcTraceDiagnostics)
                    else None
                )
                trace.record_update(
                    TraceUpdateContext(
                        result=result,
                        timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                        controller_interval_seconds=float(runner_result.controller_interval),
                        setpoint=float(control["primary_setpoint"]),
                        prior_requested_auger_duty=applied_state.requested_auger_duty,
                        prior_realized_auger_duty=applied_state.realized_auger_duty,
                        prior_fan_duty=applied_state.fan_duty,
                        controls_fan=controller.controls_fan,
                        lid_open=self.state.lid.open_detected,
                        manual_override_active=self._sear_duty is not None
                        or self.state.manual_override["auger"] >= context.monotonic_s,
                        lifecycle_event=lifecycle,
                    )
                )
            # Hybrid checkpoints are published only by the qualified Stop fit.
            if not hybrid:
                snapshot = self._runner.get_model_snapshot()
                if isinstance(snapshot, dict) and learning is not None:
                    learning.submit_online_checkpoint(snapshot)
        # After manual, Sear or lid control, wait for an uninhibited command.
        if not inhibition.permit_framed_pulse or (
            hybrid and self._sear_duty is None and controller.pulse_result_revision <= self._hybrid_inhibited_revision
        ):
            return _HoldFramedPulse(
                result=None,
                lid_will_open=inhibition.lid_will_open,
                report_feedback=inhibition.framed_feedback_due,
                observed_at_s=None,
            )
        runtime = self._framed_pulse
        if runtime is None:
            raise RuntimeError("Hold framed pulse runtime is unavailable")
        prior_output_source = None if context.trace is None else context.trace.applied_state.output_source
        stamp = self._admit_clock()
        if stamp is None:
            return _HoldFramedPulse(
                result=None,
                lid_will_open=inhibition.lid_will_open,
                report_feedback=False,
                observed_at_s=None,
            )
        observed_at_s = stamp.observed_monotonic_s
        result = runtime.advance(
            observed_at_s,
            context.output_status.auger,
            sample=self._framed_sample(context.ptemp, acquired_at_s=context.acquired_at_s),
            prior_output_source=prior_output_source,
            manual_duty=self._sear_duty,
        )
        self.state.cycle.ratio = self.state.cycle.raw_ratio = (
            controller.pulse_requested_duty if self._sear_duty is None else result.decision.latched_request
        )
        return _HoldFramedPulse(
            result=result,
            lid_will_open=inhibition.lid_will_open,
            report_feedback=inhibition.framed_feedback_due,
            observed_at_s=observed_at_s,
        )

    def _command_grill_hardware(self, framed_pulse: _HoldFramedPulse) -> None:
        if self._admit_clock() is None:
            return
        result = framed_pulse.result
        if result is None:
            return
        transition = result.decision.transition
        if not framed_pulse.lid_will_open and transition is not None:
            # A status-only driver may echo the write immediately. Preserve
            # poll-based feedback unless a distinct hardware readback witnessed
            # the edge; never advance the scheduler on a command echo.
            readback = getattr(self.grill, "get_output_readback", None)
            journal = getattr(self.grill, "journal", None) if callable(readback) else None
            previous = journal.latest_edge if isinstance(journal, ActuationDeliveryJournal) else None
            if transition.command_on:
                self.grill.auger_on()
            else:
                self.grill.auger_off()
            # Only a freshly witnessed edge can advance delivery accounting.
            # A request or an unchanged output is not proof of a transition.
            if isinstance(journal, ActuationDeliveryJournal) and self._framed_pulse is not None:
                edge = journal.latest_edge
                scheduler = self._framed_pulse.scheduler
                if (
                    scheduler is not None
                    and edge is not None
                    and edge is not previous
                    and edge.channel is ActuatorChannel.AUGER
                    and edge.current_value is transition.command_on
                ):
                    scheduler.observe_delivery_edge(edge.monotonic_ms, transition.command_on)
        if framed_pulse.lid_will_open:
            self.grill.auger_off()
        if result.completions:
            observe_outputs = getattr(self.grill, "observe_outputs", None)
            if callable(observe_outputs):
                # Recover stable readback after startup even at unchanged duty.
                # This observes the next interval, never repairs the past frame.
                observe_outputs()

    def _dispatch_framed_trace_and_feedback(
        self,
        context: _HoldTickContext,
        framed_pulse: _HoldFramedPulse,
    ) -> None:
        now = context.monotonic_s
        trace = context.trace
        pulse_result = framed_pulse.result
        if pulse_result is not None:
            runtime = self._framed_pulse
            if runtime is None:
                raise RuntimeError("Hold framed pulse runtime is unavailable")
            self._dispatch_framed_result(
                pulse_result,
                record_terminal_trace=False,
            )
            if trace is not None and self.state.controller.pulse_frame_result_revision > 0:
                trace.promote_seed_interval(
                    self.state.controller.pulse_frame_result_revision,
                    self.state.controller.pulse_frame_output_source,
                )
            if framed_pulse.report_feedback:
                assert framed_pulse.observed_at_s is not None
                feedback = runtime.report_feedback(
                    framed_pulse.observed_at_s,
                    pulse_result.decision.delivered_on_s,
                    source=classify_output_source(
                        lid_open=self.state.lid.open_detected,
                        manual_override_active=self._sear_duty is not None
                        or self.state.manual_override["auger"] >= now,
                    ),
                    prior_output_source=(None if trace is None else trace.applied_state.output_source),
                )
                if feedback is not None:
                    self._dispatch_framed_feedback(feedback)

    def _manual_fan_active(self, now: float) -> bool:
        deadline = max(self.state.manual_override["fan"], self.state.manual_override["pwm"])
        return deadline > 0 and deadline >= now

    def _track_manual_fan(self, active: bool, now: float) -> None:
        if active:
            self._coast_air_interrupted = True
        windows = self._manual_fan_windows
        was_active = bool(windows and windows[-1][1] is None)
        if not active and not was_active:
            return
        # Foreign controllers retain their own telemetry and causal history.
        # Only passive Hybrid readback attestation consults these windows.
        trace = self._control_trace if self._controller_name == ControllerType.ADAPTIVE_HYBRID.value else None
        identity = None if trace is None else trace.identity
        if was_active and active and self._manual_fan_trace_identity == identity:
            return
        now_ms = round(now * 1_000)
        if not was_active:
            windows.append((now_ms, None))
        elif not active:
            windows[-1] = (windows[-1][0], now_ms)
        # A takeover can precede the first session or outlive a cook rotation.
        # Never publish a release without a matching takeover in that session.
        announced = self._manual_fan_trace_identity == identity
        self._manual_fan_trace_identity = identity if active else None
        if trace is not None and identity is not None and (active or announced):
            trace.record_safety(
                TraceSafetyContext(
                    event=SafetyEventType.MANUAL_TAKEOVER if active else SafetyEventType.MANUAL_RELEASE,
                    inhibit_reason=InhibitReason.MANUAL_OVERRIDE if active else InhibitReason.NONE,
                    result_revision=trace.update_state.result_revision,
                    detail="manual fan or PWM override applied" if active else "manual fan or PWM override expired",
                    timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                    monotonic_ms=now_ms,
                    manual_fan=True,
                )
            )

    def _controller_fan_status(self, status: _HoldOutputStatus, duty: float) -> _HoldOutputStatus:
        """A matching command cache cannot prove a PWM write reached the device."""
        readback = getattr(self.grill, "get_output_readback", None)
        if not callable(readback) or not status.fan or status.pwm != duty:
            return status
        try:
            observed = readback()
        except Exception as error:
            # An optional vendor read can fail independently of command I/O.
            # Never mask a write failure or infer a stopped fan from a failed read.
            if not self._fan_readback_unavailable:
                self.ctx.event_log.warning(f"Fan readback unavailable: {error}")
            observed = None
        fan = observed.get("fan") if isinstance(observed, Mapping) else None
        pwm = observed.get("pwm") if isinstance(observed, Mapping) else None
        if fan is False:
            return replace(status, fan=False)
        if not isinstance(pwm, (int, float)) or isinstance(pwm, bool) or not 0 <= pwm <= 100:
            journal = getattr(self.grill, "journal", None)
            if isinstance(journal, ActuationDeliveryJournal) and not self._fan_readback_unavailable:
                journal.mark_uncertain(
                    "PWM readback unavailable",
                    round(self.ctx.clock.monotonic() * 1_000),
                    channel=ActuatorChannel.FAN_PWM,
                )
            self._fan_readback_unavailable = True
            return status
        if self._fan_readback_unavailable:
            self._fan_readback_unavailable = False
            observe_outputs = getattr(self.grill, "observe_outputs", None)
            if callable(observe_outputs):
                observe_outputs()
        return status if pwm_matches_request(self.grill, duty, pwm) else replace(status, pwm=pwm)

    def _apply_hold_lid_fan_hardware_and_state(
        self,
        context: _HoldTickContext,
        lid_will_open: bool,
    ) -> None:
        if self._admit_clock() is None:
            return
        now = context.monotonic_s
        ptemp = context.ptemp
        trace = context.trace
        control = self.control
        assert control is not None
        settings = self.settings

        grill_platform = self.grill
        if ptemp >= control["primary_setpoint"] and not self.state.target_temp_achieved:
            self.state.target_temp_achieved = True

        if lid_will_open:
            self._emit_trajectory_boundary(
                TrajectoryBreakReason.LID_OPEN,
                self.ctx.clock.wall_time(),
                "lid-open-detected",
            )
            self.state.lid.open_detected = True
            if trace is not None:
                trace.record_applied_interval(
                    TraceAppliedIntervalContext(
                        timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                        monotonic_ms=round(self.ctx.clock.monotonic() * 1_000),
                        sample_complete=False,
                        realized_combustion_load=None,
                        controls_fan=self.state.controller.controls_fan,
                    )
                )
            if not self._cancel_active_framed_calibration(
                "lid_open",
                now=now,
                ptemp=ptemp,
                reset_reason=PulseResetReason.LID,
                inhibit_reason=InhibitReason.LID_OPEN,
                terminal_feedback=True,
                safety_event=SafetyEventType.LID_DETECTED,
                safety_detail="lid open detected",
            ):
                self._inhibit_framed_pulse(
                    PulseResetReason.LID,
                    now,
                    InhibitReason.LID_OPEN,
                    ptemp=ptemp,
                    terminal_feedback=True,
                    safety_event=SafetyEventType.LID_DETECTED,
                    safety_detail="lid open detected",
                )
            self._set_output(
                AppliedOutput(
                    ratio=0.0,
                    source=classify_output_source(
                        lid_open=True,
                        manual_override_active=self.state.manual_override["auger"] >= now,
                    ),
                    timestamp=self.ctx.clock.monotonic(),
                    requested=self.state.controller.output,
                ),
                self.ctx.clock.wall_time(),
            )
            grill_platform.fan_off()
            self.state.timers.auger_toggle = now
            self.state.lid.expires = now + settings["cycle_data"]["LidOpenPauseTime"]
            self._lid_open_end_wall_time = self.ctx.clock.wall_time() + settings["cycle_data"]["LidOpenPauseTime"]
            self.state.target_temp_achieved = False

        fan_overridden = self._manual_fan_active(now)
        if self.state.lid.open_detected and now > self.state.lid.expires:
            self.state.lid.open_detected = False
            if trace is not None:
                trace.record_safety(
                    TraceSafetyContext(
                        event=SafetyEventType.LID_CLEARED,
                        inhibit_reason=InhibitReason.NONE,
                        result_revision=trace.update_state.result_revision,
                        detail="lid open pause elapsed",
                        timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                        monotonic_ms=round(self.ctx.clock.monotonic() * 1_000),
                    )
                )
            if not fan_overridden:
                start_fan(grill_platform, settings, control["duty_cycle"])
        if control["lid_open_toggle"]:
            control["lid_open_toggle"] = False
            self.ctx.store.write_control_snapshot(control, origin="control")
            if self.state.lid.open_detected:
                self.state.lid.open_detected = False
                if trace is not None:
                    trace.record_safety(
                        TraceSafetyContext(
                            event=SafetyEventType.LID_CLEARED,
                            inhibit_reason=InhibitReason.NONE,
                            result_revision=trace.update_state.result_revision,
                            detail="lid open cleared by operator",
                            timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                            monotonic_ms=round(self.ctx.clock.monotonic() * 1_000),
                        )
                    )
            else:
                self.state.lid.open_detected = True
                if trace is not None:
                    trace.record_applied_interval(
                        TraceAppliedIntervalContext(
                            timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                            monotonic_ms=round(self.ctx.clock.monotonic() * 1_000),
                            sample_complete=False,
                            realized_combustion_load=None,
                            controls_fan=self.state.controller.controls_fan,
                        )
                    )
                if not self._cancel_active_framed_calibration(
                    "lid_open",
                    now=now,
                    ptemp=ptemp,
                    reset_reason=PulseResetReason.LID,
                    inhibit_reason=InhibitReason.LID_OPEN,
                    terminal_feedback=True,
                    safety_event=SafetyEventType.LID_DETECTED,
                    safety_detail="lid open set by operator",
                ):
                    self._inhibit_framed_pulse(
                        PulseResetReason.LID,
                        now,
                        InhibitReason.LID_OPEN,
                        ptemp=ptemp,
                        terminal_feedback=True,
                        safety_event=SafetyEventType.LID_DETECTED,
                        safety_detail="lid open set by operator",
                    )
                self._set_output(
                    AppliedOutput(
                        ratio=0.0,
                        source=classify_output_source(
                            lid_open=True,
                            manual_override_active=self.state.manual_override["auger"] >= now,
                        ),
                        timestamp=self.ctx.clock.monotonic(),
                        requested=self.state.controller.output,
                    ),
                    self.ctx.clock.wall_time(),
                )
                grill_platform.fan_off()
                self.state.timers.auger_toggle = now
                self.state.lid.expires = now + settings["cycle_data"]["LidOpenPauseTime"]
                self._lid_open_end_wall_time = self.ctx.clock.wall_time() + settings["cycle_data"]["LidOpenPauseTime"]

        if self.state.lid.open_detected or fan_overridden:
            return
        self._track_manual_fan(False, now)
        if sear_active(control):
            status = grill_platform.get_output_status()
            if not status["fan"]:
                start_fan(grill_platform, settings)
            elif settings["platform"]["dc_fan"] and status["pwm"] != settings["pwm"]["max_duty_cycle"]:
                grill_platform.set_duty_cycle(settings["pwm"]["max_duty_cycle"])
            return

        controller = self.state.controller
        fan_status = context.output_status
        if controller.controls_fan:
            # Refresh between solves as well: a manual PWM change or a lost
            # write must not displace the command until the next revision.
            duty = controller.pulse_requested_fan_duty
            if controller.pulse_stale_command:
                duty = settings["pwm"]["max_duty_cycle"]
            if duty is not None:
                controller.fan_duty = clamp_duty(duty, settings["pwm"])
                if control["duty_cycle"] != controller.fan_duty:
                    control["duty_cycle"] = controller.fan_duty
                    self.ctx.store.write_control_snapshot(control, origin="control")
                fan_status = self._controller_fan_status(fan_status, controller.fan_duty)
                if controller.pulse_stale_command:
                    # A stale solve inhibits fuel and requires maximum air, even
                    # during the off portion of a Smoke Plus cycle.
                    if not fan_status.fan:
                        start_fan(grill_platform, settings)
                    elif fan_status.pwm != controller.fan_duty:
                        grill_platform.set_duty_cycle(controller.fan_duty)
                    return
        elif (
            settings["platform"]["dc_fan"]
            and control["pwm_control"]
            and (now - self.state.fan.update_time) > settings["pwm"]["update_time"]
        ):
            self.state.fan.update_time = now
            duty = hold_duty_cycle(control["primary_setpoint"], ptemp, settings["pwm"])
            if duty is not None:
                control["duty_cycle"] = duty
                self.ctx.store.write_control_snapshot(control, origin="control")

        self._smoke_plus_fan_tick(now, ptemp, fan_status)

    def _flush_tick_trace(self, trace: ControlTraceSession | None) -> None:
        if trace is not None:
            trace.flush_due(time.monotonic_ns() // 1_000_000)

    def _on_control_discontinuity(self, last_observed_monotonic: float, reason: str) -> None:
        """Retire this control generation without accounting for unknown time."""
        teardown = self._teardown
        if teardown.phase >= _TeardownPhase.FINISHED:
            return
        if teardown.discontinuity_reason is None:
            teardown.discontinuity_reason = reason
            if teardown.wall_time is None:
                teardown.wall_time = self.ctx.clock.wall_time()
                teardown.monotonic_s = last_observed_monotonic
                teardown.ptemp = None
            self._estimator_seeded = False
            self._estimator_seed_status = "uncertain"
            self._estimator_seed_digest = None
            self._estimator_seed_pre_roll_frames = 0
            self._first_solve_temperature = None
            self._initial_seed_output_pending = False
            self._deferred_seed_output = None
            self._manual_seed_output_start_time = None
            for name in self.state.manual_override:
                self.state.manual_override[name] = 0
        self.teardown(None, acquired_at_s=None)

    def _apply_manual_overrides(self, control, now, current_output_status):
        if self._teardown.discontinuity_reason is not None:
            if control["manual"]["change"]:
                control["manual"]["change"] = False
                control["manual"]["output"] = False
                self.ctx.store.write_control_snapshot(control, origin="control")
            return
        super()._apply_manual_overrides(control, now, current_output_status)

    def _on_manual_output(self, name, output):
        if self._teardown.discontinuity_reason is not None:
            return
        if name in ("fan", "pwm"):
            self._track_manual_fan(True, self._last_now)
            return
        if name != "auger" or self._runner is None:
            return
        if (
            not self._estimator_seeded or self._initial_seed_output_pending
        ) and self._manual_seed_output_start_time is None:
            self._manual_seed_output_start_time = max(0.0, self.ctx.clock.monotonic())
        trace = self._control_trace
        if trace is not None:
            trace.record_applied_interval(
                TraceAppliedIntervalContext(
                    timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                    monotonic_ms=round(self.ctx.clock.monotonic() * 1_000),
                    sample_complete=False,
                    realized_combustion_load=None,
                    controls_fan=self.state.controller.controls_fan,
                )
            )
        if not self._cancel_active_framed_calibration(
            "manual_override",
            now=self._last_now,
            ptemp=self._last_ptemp,
            reset_reason=PulseResetReason.MANUAL,
            inhibit_reason=InhibitReason.MANUAL_OVERRIDE,
            terminal_feedback=False,
            safety_event=SafetyEventType.MANUAL_TAKEOVER,
            safety_detail="manual auger output applied",
        ):
            self._inhibit_framed_pulse(
                PulseResetReason.MANUAL,
                self._last_now,
                InhibitReason.MANUAL_OVERRIDE,
                ptemp=self._last_ptemp,
                terminal_feedback=False,
                safety_event=SafetyEventType.MANUAL_TAKEOVER,
                safety_detail="manual auger output applied",
            )
        if self._admit_clock() is None:
            return
        if output and not self.grill.get_output_status()["auger"]:
            self.grill.auger_on()
        elif not output and self.grill.get_output_status()["auger"]:
            self.grill.auger_off()
        self._set_output(
            AppliedOutput(
                ratio=1.0 if output else 0.0,
                source=classify_output_source(
                    lid_open=False,
                    manual_override_active=True,
                ),
                timestamp=self.ctx.clock.monotonic(),
            ),
            self.ctx.clock.wall_time(),
        )

    def _on_manual_release(
        self,
        name: str,
        now: float,
        *,
        reseed: bool = True,
    ) -> None:
        if self._teardown.discontinuity_reason is not None:
            return
        if name != "auger":
            return
        calibration_cancelled = self._runner is not None and self._cancel_active_framed_calibration(
            "manual_override",
            now=now,
            ptemp=self._last_ptemp,
            reset_reason=PulseResetReason.MANUAL,
            inhibit_reason=InhibitReason.MANUAL_OVERRIDE,
            terminal_feedback=False,
            safety_event=SafetyEventType.MANUAL_RELEASE,
            safety_detail="manual auger override expired",
        )
        if self.grill.get_output_status()["auger"]:
            self.grill.auger_off()
        self.state.manual_override["auger"] = 0
        trace = self._control_trace
        if trace is not None and not calibration_cancelled:
            trace.record_safety(
                TraceSafetyContext(
                    event=SafetyEventType.MANUAL_RELEASE,
                    inhibit_reason=InhibitReason.NONE,
                    result_revision=trace.update_state.result_revision,
                    detail="manual auger override expired",
                    timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                    monotonic_ms=round(self.ctx.clock.monotonic() * 1_000),
                )
            )
        if self._runner is None or not reseed:
            return
        auger_on = self.grill.get_output_status()["auger"]
        seeded = seed_output(
            self.state.cycle.ratio,
            self.ctx.clock.monotonic(),
            lid_open=self.state.lid.open_detected,
            manual_override_active=False,
            auger_output=auger_on,
        )
        if trace is None:
            self._runner.set_output(seeded)
        else:
            self._set_output(seeded, self.ctx.clock.wall_time())

    def _on_safety_event(self, event, now):
        if self._teardown.discontinuity_reason is not None:
            return
        events = {
            "stop": SafetyEventType.STOP,
            "error": SafetyEventType.ERROR,
            "temperature_guard": SafetyEventType.TEMPERATURE_GUARD,
            "thermocouple_fault": SafetyEventType.ERROR,
        }
        event_type = events.get(event)
        if event_type is not None:
            trace = self._control_trace
            context = self._trace_session_context()
            previous_identity = None if trace is None else trace.identity
            identity = (
                None
                if trace is None or context is None
                else trace.ensure_open(context, timestamp_ms=int(self.ctx.clock.wall_time() * 1_000))
            )
            self._bind_trajectory_trace(identity)
            learning = self._hold_learning
            if previous_identity is None and identity is not None and learning is not None:
                learning.bind_generation(self._runner_configuration_revision)
            if not self._cancel_active_framed_calibration(
                "safety",
                now=now,
                ptemp=self._last_ptemp,
                reset_reason=PulseResetReason.SAFETY,
                inhibit_reason=InhibitReason.SAFETY,
                terminal_feedback=True,
                safety_event=event_type,
                safety_detail=event.replace("_", " "),
            ):
                self._inhibit_framed_pulse(
                    PulseResetReason.SAFETY,
                    now,
                    InhibitReason.SAFETY,
                    ptemp=self._last_ptemp,
                    terminal_feedback=True,
                    safety_event=event_type,
                    safety_detail=event.replace("_", " "),
                )

    # check_safety is now a declarative pre_act guard (GUARDS["Hold"]); the base
    # ControlMode default (return False) applies here.

    def status_fragment(self) -> dict:
        stamp = self._last_clock_stamp
        now = self.ctx.clock.monotonic() if stamp is None else stamp.observed_monotonic_s
        status = {
            "lid_open_detected": self.state.lid.open_detected,
            "lid_open_endtime": self._lid_open_end_wall_time,
            "lid_open_remaining_seconds": (
                max(0.0, self.state.lid.expires - now) if self.state.lid.open_detected else 0.0
            ),
            "actuation_mode": ActuationMode.FRAMED_PULSE.value,
        }
        learning_runtime = self._hold_learning
        if learning_runtime is not None:
            status.update(learning_runtime.status_fragment())
        if self._estimator_seed_status is not None:
            status["estimator_seed"] = {
                "status": self._estimator_seed_status,
                "pre_roll_digest": self._estimator_seed_digest,
                "pre_roll_frame_count": self._estimator_seed_pre_roll_frames,
                "required_frame_count": self._estimator_seed_required_frames,
                "warmup_remaining": (0 if learning_runtime is None else learning_runtime.seed_warmup_remaining),
            }
        runtime = self._framed_pulse
        scheduler = None if runtime is None else runtime.scheduler
        if scheduler is not None:
            status["pulse"] = {
                "slot_seconds": scheduler.timing.pulse_s,
                "frame_seconds": scheduler.timing.frame_s,
                "result_revision": self.state.controller.pulse_result_revision,
                "stale_command": self.state.controller.pulse_stale_command,
            }
        return status

    def teardown(self, ptemp, *, acquired_at_s: float | None = None):
        teardown = self._teardown
        if teardown.phase >= _TeardownPhase.FINISHED:
            return
        trace = self._control_trace
        if teardown.wall_time is None:
            teardown.wall_time = self.ctx.clock.wall_time()
            teardown.monotonic_s = (
                self.ctx.clock.monotonic() if self._terminal_monotonic_s is None else self._terminal_monotonic_s
            )
            teardown.ptemp = ptemp
            teardown.acquired_at_s = acquired_at_s
        now = teardown.wall_time
        monotonic_s = teardown.monotonic_s
        assert monotonic_s is not None
        runtime = self._framed_pulse
        runner = self._runner
        learning = self._hold_learning
        if teardown.phase < _TeardownPhase.HARDWARE_OFF:
            teardown.auger_on = bool(self.grill.get_output_status()["auger"])
            self.grill.auger_off()
            self.grill.fan_off()
            self.grill.igniter_off()
            self.grill.power_off()
            teardown.phase = _TeardownPhase.HARDWARE_OFF
            if self.control is not None and self.control.get("sear") is True:
                self.control["sear"] = False
                self.ctx.store.write_control_snapshot(self.control, origin="control")
        if teardown.discontinuity_reason is not None and not teardown.discontinuity_boundary_recorded:
            self.control["manual"]["change"] = False
            self.control["manual"]["output"] = False
            self.ctx.store.write_control_snapshot(self.control, origin="control")
            self._emit_trajectory_boundary(
                TrajectoryBreakReason.CLOCK_DISCONTINUITY,
                self.ctx.clock.wall_time(),
                teardown.discontinuity_reason,
                monotonic_ms=round(monotonic_s * 1_000),
            )
            teardown.discontinuity_boundary_recorded = True
        if teardown.phase < _TeardownPhase.FRAMED_FINALIZED:
            if (
                teardown.discontinuity_reason is None
                and runtime is not None
                and runtime.scheduler is not None
                and runner is not None
            ):
                advance_dispatch = teardown.advance_dispatch
                if advance_dispatch is None:
                    teardown.prior_output_source = None if trace is None else trace.applied_state.output_source
                    advance_dispatch = _FramedDispatchState(
                        result=runtime.advance(
                            monotonic_s,
                            teardown.auger_on,
                            sample=self._framed_sample(teardown.ptemp, acquired_at_s=teardown.acquired_at_s),
                            prior_output_source=(teardown.prior_output_source),
                        ),
                        record_terminal_trace=False,
                    )
                    teardown.advance_dispatch = advance_dispatch
                self._resume_framed_dispatch(advance_dispatch)
                pulse_result = advance_dispatch.result
                if not teardown.feedback_prepared:
                    teardown.feedback = runtime.report_feedback(
                        monotonic_s,
                        pulse_result.decision.delivered_on_s,
                        source=classify_output_source(
                            lid_open=self.state.lid.open_detected,
                            manual_override_active=(
                                self._sear_duty is not None or self.state.manual_override["auger"] >= monotonic_s
                            ),
                        ),
                        prior_output_source=(teardown.prior_output_source),
                        dispatch=not bool(pulse_result.decision.completed_frames),
                    )
                    teardown.feedback_prepared = True
                feedback = teardown.feedback
                if feedback is not None and not teardown.feedback_dispatched:
                    self._dispatch_framed_feedback(feedback)
                    teardown.feedback_dispatched = True
            if runtime is not None and runtime.scheduler is not None:
                reset_dispatch = teardown.reset_dispatch
                if reset_dispatch is None:
                    if teardown.discontinuity_reason is not None:
                        reset_dispatch = _FramedDispatchState(
                            result=runtime.invalidate_observation_gap(
                                sample=self._framed_sample(None, acquired_at_s=None)
                            ),
                            record_terminal_trace=True,
                            scheduler_reset=(
                                PulseResetReason.SAFETY,
                                now,
                                monotonic_s,
                                InhibitReason.SAFETY,
                                self.state.controller.pulse_frame_result_revision,
                                (SafetyEventType.STOP, teardown.discontinuity_reason, None),
                            ),
                        )
                    else:
                        prior_output_source = (
                            teardown.prior_output_source
                            if teardown.advance_dispatch is not None
                            else (None if trace is None else trace.applied_state.output_source)
                        )
                        source = classify_output_source(
                            lid_open=self.state.lid.open_detected,
                            manual_override_active=(
                                self._sear_duty is not None or self.state.manual_override["auger"] >= monotonic_s
                            ),
                        )
                        reset_dispatch = _FramedDispatchState(
                            result=runtime.reset(
                                PulseResetReason.MODE_CHANGE,
                                monotonic_s,
                                InhibitReason.SAFETY,
                                actual_auger_on=self.grill.get_output_status()["auger"],
                                sample=self._framed_sample(teardown.ptemp, acquired_at_s=teardown.acquired_at_s),
                                terminal_feedback=True,
                                feedback_source=source,
                                prior_output_source=prior_output_source,
                            ),
                            record_terminal_trace=True,
                            scheduler_reset=(
                                PulseResetReason.MODE_CHANGE,
                                now,
                                monotonic_s,
                                InhibitReason.SAFETY,
                                self.state.controller.pulse_frame_result_revision,
                                None,
                            ),
                        )
                    teardown.reset_dispatch = reset_dispatch
                self._resume_framed_dispatch(reset_dispatch)
            if teardown.discontinuity_reason is not None and runner is not None and not teardown.calibration_cancelled:
                runner.cancel_calibration("safety")
                teardown.calibration_cancelled = True
            teardown.phase = _TeardownPhase.FRAMED_FINALIZED
        stop_error: Exception | None = None
        stopped: bool | None = None
        try:
            if runner is not None:
                try:
                    stopped = runner.stop_and_retain_for_teardown()
                except Exception as error:
                    stop_error = error
                if stop_error is None:
                    if stopped is False:
                        self._trace_warning("Controller worker did not stop; corpus fit was not scheduled")
                    self._rotate_evidence_sessions_for_reserved_runner_generations(self.ctx.clock.wall_time())
            # Only segment-based learners need to retain the partition across Stop.
            cache_partition = learning is not None and self._controller_name != ControllerType.ADAPTIVE_HYBRID.value
            if cache_partition:
                self._resolve_fit_partition_digest()
            self._emit_trajectory_boundary(
                TrajectoryBreakReason.STOP,
                now,
                "hold-stop",
                monotonic_ms=round(monotonic_s * 1_000),
            )
            drained = (
                True
                if learning is None
                else learning.barrier_for_teardown(generation=self._runner_configuration_revision)
            )
            if drained and cache_partition:
                self._resolve_fit_partition_digest()
            if stop_error is None and stopped is not False and drained and learning is not None:
                self._close_passive_learning(
                    durable=learning.evidence_available and teardown.discontinuity_reason is None
                )
                learning.schedule_stop_fit(cast(Mapping[str, JsonValue], self.settings))
            elif stop_error is None and stopped is not False and not drained and learning is not None:
                learning.record_stop_fit_failure(
                    cast(Mapping[str, JsonValue], self.settings),
                    "corpus-barrier-failed: teardown persistence barrier did not become durable",
                )
        finally:
            self._close_passive_learning(durable=False)
            try:
                if trace is not None and not trace.status.closed:
                    trace.record_applied_interval(
                        TraceAppliedIntervalContext(
                            timestamp_ms=int(self.ctx.clock.wall_time() * 1_000),
                            monotonic_ms=round(monotonic_s * 1_000),
                            sample_complete=False,
                            realized_combustion_load=None,
                            controls_fan=self.state.controller.controls_fan,
                        )
                    )
            finally:
                if learning is not None:
                    learning.finish_teardown(generation=self._runner_configuration_revision)
                else:
                    if runner is not None:
                        try:
                            runner.finish_teardown()
                        except Exception as error:
                            self._trace_warning(f"Controller teardown close failed: {error}")
                    persistence = self._persistence_worker
                    if persistence is not None:
                        try:
                            persistence.barrier(timeout=2.0)
                        except Exception as error:
                            self._trace_warning(f"Model persistence barrier failed: {error}")
                    if trace is not None:
                        trace.close()
                teardown.phase = _TeardownPhase.FINISHED
        if stop_error is not None:
            raise stop_error
