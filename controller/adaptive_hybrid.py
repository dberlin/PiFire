"""Adaptive Hybrid for Hold: forecast often, advance the fire model once per delivered frame."""

import math

from controller.applied_output import AppliedOutput, FrameFeedbackDisposition, OutputSource
from controller.base import ControllerBase
from controller.hybrid_control import HybridMPC, TrimmedHybridMPC, default_profiles
from controller.mpc_allocator import AllocationResult, allocate
from controller.runtime.clock import Clock

AMBIENT_C = 20.0


class Controller(ControllerBase):
    def __init__(self, config, units, cycle_data, *, logger=None, clock: Clock | None = None) -> None:
        super().__init__(config, units, cycle_data, logger=logger, clock=clock)
        if units not in ("F", "C"):
            raise ValueError("Adaptive Hybrid requires Fahrenheit or Celsius")
        self._maximum = float(cycle_data["u_max"])
        if not 0 < self._maximum <= 1:
            raise ValueError("invalid maximum auger duty")
        self._policy = TrimmedHybridMPC if config.get("plateau_trim") is True else HybridMPC
        self._profiles = default_profiles()
        self._model: HybridMPC | None = None
        self._last_end = -math.inf
        self._delivered: float | None = None
        self._ceiling_c = math.inf
        self._allocation: AllocationResult | None = None
        self.set_target(0.0)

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
                self._model = self._policy(self._profiles, ambient_c=AMBIENT_C, maximum=self._maximum)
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
            fan_min_pct=0.0,
            fan_max_pct=0.0,
            enable_fan=False,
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
        ):
            # A takeover, lid pause or interrupted pulse is not a zero-duty frame.
            self._model = None
            self._delivered = None
            return
        if self._model is not None and self._model.temperature is not None:
            self._model.observe_delivery(applied.ratio)
            self._delivered = applied.ratio

    def _build_status(self, learning):
        del learning
        return {
            "set_point": self.set_point,
            "delivered_duty": self._delivered,
            "trim_c": float(self._model.trim_c) if isinstance(self._model, TrimmedHybridMPC) else 0.0,
        }
