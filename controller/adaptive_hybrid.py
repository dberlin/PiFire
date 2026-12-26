"""Adaptive Hybrid for Hold: forecast often, advance the fire model once per delivered frame."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING

from controller.applied_output import AppliedOutput, FrameFeedbackDisposition, OutputSource
from controller.base import ControllerBase, ControllerLearningDiagnostics
from controller.hybrid_control import HybridMPC, TrimmedHybridMPC, default_profiles
from controller.model_learning.contracts import FrameObservation
from controller.model_learning.evaluation import frame_rejection
from controller.model_learning.hybrid_runtime import HybridLearner
from controller.mpc_allocator import AllocationResult, allocate
from controller.mpc_config import normalize_config
from controller.runtime.clock import Clock

if TYPE_CHECKING:
    from common.persistence.learning_trajectory import LearningTrajectoryRepository
    from controller.runtime.model_persistence import ModelPersistenceWorker

AMBIENT_C = 20.0


class Controller(ControllerBase):
    def __init__(
        self,
        config,
        units,
        cycle_data,
        *,
        logger=None,
        clock: Clock | None = None,
        trajectory_repository: LearningTrajectoryRepository | None = None,
        model_persistence: ModelPersistenceWorker | None = None,
        fit_partition_digest: Callable[[], str | None] | None = None,
    ) -> None:
        super().__init__(config, units, cycle_data, logger=logger, clock=clock)
        if units not in ("F", "C"):
            raise ValueError("Adaptive Hybrid requires Fahrenheit or Celsius")
        self._maximum = float(cycle_data["u_max"])
        if not 0 < self._maximum <= 1:
            raise ValueError("invalid maximum auger duty")
        fan = normalize_config(config)
        self._enable_fan = fan["enable_fan_input"]
        self._fan_min = fan["fan_min_pct"] if self._enable_fan else 0.0
        self._fan_max = fan["fan_max_pct"] if self._enable_fan else 0.0
        self._coast_fan = config.get("coast_fan", self._fan_min / 100) if self._enable_fan else None
        if not 0 <= self._fan_min <= self._fan_max <= 100:
            raise ValueError("invalid Hybrid fan curve")
        self._policy = TrimmedHybridMPC if config.get("plateau_trim") is True else HybridMPC
        self.learner = HybridLearner(
            trajectory_repository=trajectory_repository,
            model_persistence=model_persistence,
            fit_partition_digest=fit_partition_digest,
            logger=self._logger,
        )
        self._duties: deque[float] = deque(maxlen=30)
        self._model: HybridMPC | None = None
        self._last_end = -math.inf
        self._delivered: float | None = None
        self._ceiling_c = math.inf
        self._allocation: AllocationResult | None = None
        self.set_target(0.0)

    def commands_fan(self) -> bool:
        return self._enable_fan

    def get_control_period(self) -> float:
        # Hold latches a request only at the next physical pulse boundary.
        # Refresh it between boundaries without inventing delivery samples.
        return 1.0

    def set_safety_ceiling_c(self, ceiling_c: float) -> None:
        self._ceiling_c = ceiling_c if math.isfinite(ceiling_c) else -math.inf

    def _celsius(self, value: float) -> float:
        return (value - 32.0) / 1.8 if self.units == "F" else value

    def update(self, current: float) -> float:
        measured = self._celsius(current)
        target = self._celsius(self.set_point)
        duty = 0.0
        if math.isfinite(measured) and math.isfinite(target) and measured < self._ceiling_c:
            target = min(target, self._ceiling_c)
            if self._model is None:
                profile = self.learner.profile
                self._model = (
                    self._policy(default_profiles(), ambient_c=AMBIENT_C, maximum=self._maximum)
                    if profile is None
                    else self._policy.from_profile(
                        profile,
                        maximum=self._maximum,
                        coast_fan=self._coast_fan,
                    )
                )
            model = self._model
            if model.temperature is None:
                duty = model.request(measured, target)
            else:
                duty = model.refresh(measured, target)
        else:
            self._model = None
        self._allocation = allocate(
            duty / self._maximum,
            u_max=self._maximum,
            fan_min_pct=self._fan_min,
            fan_max_pct=self._fan_max,
            enable_fan=self._enable_fan,
        )
        return self._allocation.auger_duty

    def trace_allocation(self) -> AllocationResult | None:
        return self._allocation

    def set_output(self, applied: AppliedOutput) -> None:
        if applied.timestamp <= self._last_end:
            return
        if (
            applied.source is OutputSource.CONTROLLER
            and applied.feedback_disposition is FrameFeedbackDisposition.PROGRESS
        ):
            return
        self._last_end = applied.timestamp
        if (
            applied.source is not OutputSource.CONTROLLER
            or applied.feedback_disposition is not FrameFeedbackDisposition.COMPLETE
            or not applied.sample_complete
            or not 0 <= applied.ratio <= 1
            or (applied.actual_fan_duty is None and self._model is not None and self._model.fan_sensitive)
            or (applied.actual_fan_duty is not None and not 0 <= applied.actual_fan_duty <= 1)
        ):
            # A takeover, lid pause or interrupted pulse is not a zero-duty frame.
            self._model = None
            self._delivered = None
            self._duties.clear()
            return
        if self._model is not None and self._model.temperature is not None:
            self._model.observe_delivery(applied.ratio, fan=applied.actual_fan_duty)
            self._delivered = applied.ratio

    def observe_frame(self, observation: FrameObservation) -> dict[str, object]:
        """Publish paired temperature/delivery evidence. Only set_output advances the fire."""
        reason = frame_rejection(observation, self.learner.generation)
        if reason is None and (observation.calibration_fit or observation.calibration_stage or observation.probe_q):
            reason = "calibration"
        if reason is None and observation.probe_source is None:
            reason = "invalid-probe"
        requested = observation.requested_fan_duty
        if reason is None and (observation.result_revision <= 0 or (requested is not None and not 0 <= requested <= 1)):
            reason = "unknown-actuation"
        if reason is None and (observation.actual_fan_duty is None or not 0 < observation.actual_fan_duty <= 1):
            reason = "fan-delivery-unconfirmed"
        if reason is not None:
            return self._rejected(observation, reason)
        duty = observation.realized_auger_duty
        assert duty is not None
        self._duties.append(duty)
        mean = sum(self._duties) / len(self._duties)
        return {
            "eligible": True,
            "rejection_reasons": (),
            "input_variance": sum((value - mean) ** 2 for value in self._duties) / len(self._duties),
            "input_levels": len(set(self._duties)),
            "effective_updates": 1,
            "role_generation": self.learner.generation,
            "model_digest": self.learner.model_digest,
        }

    def _rejected(self, observation: FrameObservation, reason: str) -> dict[str, object]:
        self._duties.clear()
        return {
            "eligible": False,
            "rejection_reasons": (reason,),
            "input_variance": 0.0,
            "input_levels": 0,
            "effective_updates": 0,
            "role_generation": observation.role_generation,
            "model_digest": None,
        }

    def observation_failure(self, observation: FrameObservation, error: BaseException) -> dict[str, object]:
        self._logger.warning(f"Adaptive Hybrid observation rejected: {error}")
        return self._rejected(observation, "observation-failed")

    def get_model_snapshot(self) -> dict[str, object] | None:
        return self.learner.snapshot()

    def restore_model(self, snapshot) -> bool:
        if not self.learner.restore(snapshot):
            return False
        self._model = None
        self._delivered = None
        self._duties.clear()
        return True

    def get_learning_diagnostics(self) -> ControllerLearningDiagnostics:
        return self.learner.get_learning_diagnostics()

    def close(self) -> None:
        self.learner.close()

    def _build_status(self, learning: ControllerLearningDiagnostics | None):
        assert learning is not None
        return {
            "set_point": self.set_point,
            "role_generation": self.learner.generation,
            "learning": learning.as_json(),
            "delivered_duty": self._delivered,
            "trim_c": float(self._model.trim_c) if isinstance(self._model, TrimmedHybridMPC) else 0.0,
        }
