"""Causal heat-up and bounded high-side plateau correction for native MPC."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from common.control_trace import MpcCoastReference
from common.mpc_learning import MPC_OBSERVATION_FRAME_S
from controller.applied_output import AppliedOutput, FrameFeedbackDisposition, OutputSource
from controller.hybrid_control import COAST_HORIZON_S, CookProfile

_FRAME_S = MPC_OBSERVATION_FRAME_S
_PLATEAU_WINDOW_S = 120
_BAND_C = 5 / 1.8
_APPROACH_C = 20 / 1.8
_TREND_S = 3 * _FRAME_S
_MAX_TREND_TRIM_C = 30 / 1.8


def _finite(value: float) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _coast_interval(
    above: float, fire: float, arriving: float, seconds: float, rate: float, loss: float, heat: float
) -> tuple[float, float, float]:
    """Exact chamber, fire and maximum above ambient for a constant incoming fuel rate."""
    cool = math.exp(-loss * seconds)
    burn = math.exp(-rate * seconds)
    difference = rate - loss
    tail = (cool - burn) / difference if abs(difference) > 1e-10 else seconds * cool
    excess = heat * (fire - arriving)
    end = above * cool + heat * arriving * (1 - cool) / loss + excess * tail
    remaining = arriving + (fire - arriving) * burn
    slope = heat * fire - loss * above
    if slope <= 0 or heat * remaining >= loss * end:
        return end, remaining, max(above, end)

    # At the turning point heat exactly balances loss. There can be only one
    # such maximum inside this interval, including when the two rates coincide.
    scale = slope / (rate * excess)
    peak_s = -math.log1p(-difference * scale) / difference if abs(difference) > 1e-10 else scale
    peak = (heat * arriving + excess * math.exp(-rate * peak_s)) / loss
    return end, remaining, peak


@dataclass(frozen=True, slots=True)
class QualifiedCoastProfile:
    profile: CookProfile
    digest: str
    role_generation: int
    revision: int


class MpcCoastGovernor:
    """Can only lower the solve reference; never actuate or synthesize deliveries."""

    def __init__(
        self,
        profile: CookProfile | QualifiedCoastProfile | None,
        *,
        ambient_c: float,
        period_s: float,
        coast_fan: float | None,
    ) -> None:
        if not _finite(period_s) or period_s <= 0 or not _finite(ambient_c):
            raise ValueError("expected a positive control period and finite ambient temperature")
        if coast_fan is not None and (not _finite(coast_fan) or not 0 <= coast_fan <= 1):
            raise ValueError("expected zero-feed fan duty as a fraction")
        self._authority = profile if isinstance(profile, QualifiedCoastProfile) else None
        if isinstance(profile, QualifiedCoastProfile):
            profile = profile.profile
        self._model = profile or CookProfile(dead_s=0, burn_s=200, heat_c_s=0.28, cool_s=2200, ambient_c=ambient_c)
        self._period_s = period_s
        self._probe: deque[tuple[float, float]] = deque()
        self._window_s = 2 * _FRAME_S
        self._sample_s: float | None = None
        self._next_sample_s: float | None = None
        self._air: deque[tuple[float, float]] = deque()
        self._coast_fan = coast_fan
        self._loss = 1 / self._model.cool_s
        self._target: float | None = None
        self._warm = False
        self._plateau: deque[tuple[float, float]] | None = None
        self._bias_c = 0.0
        self._retired = False
        self._last_timestamp: float | None = None
        self._framed = False
        self._silent_s = 0.0
        self._elapsed_s = 0.0
        # A cold-start estimate, not a replay of the previous cook's fire.
        self._fire = 0.5
        self._arriving = 0.0
        self._transit: deque[tuple[float, float]] = deque()

    def retire(self) -> None:
        """Return the real setpoint for all remaining solves, including later ramps."""
        self._retired = True
        self._plateau = None
        self._probe.clear()
        self._air.clear()
        self._transit.clear()

    def prepare_sample(self, acquired_at_s: float | None, now_s: float) -> None:
        """Live samples must be fresh; do not differentiate a cached probe twice."""
        if (
            acquired_at_s is None
            or not _finite(acquired_at_s)
            or not 0 <= now_s - acquired_at_s <= self._period_s
            or (self._sample_s is not None and not 0 < acquired_at_s - self._sample_s <= 2 * self._period_s)
        ):
            self.retire()
            return
        self._next_sample_s = acquired_at_s

    def evidence(self, reference_c: float) -> MpcCoastReference:
        authority = self._authority
        if self._plateau is not None or authority is None:
            return MpcCoastReference(reference_c=reference_c)
        return MpcCoastReference(
            reference_c=reference_c,
            digest=authority.digest,
            role_generation=authority.role_generation,
            revision=authority.revision,
        )

    def observe(self, applied: AppliedOutput) -> None:
        """Integrate only delivered duty, never the command or an overlapping progress report."""
        if self._retired:
            return
        disposition = applied.feedback_disposition
        if disposition is FrameFeedbackDisposition.DISCARDED:
            self.retire()
            return
        if applied.source is OutputSource.SEED and self._last_timestamp is None:
            self._silent_s = 0.0
            return
        if not applied.controller_commanded:
            self.retire()
            return
        complete = disposition is FrameFeedbackDisposition.COMPLETE
        duty = applied.verified_auger_duty
        if not complete and (duty is None or self._framed):
            # Progress, even before the first controller revision, overlaps the terminal frame.
            return
        stamp = applied.timestamp
        if duty is None or not _finite(stamp) or not _finite(duty) or not 0 <= duty <= 1 or duty != applied.ratio:
            self.retire()
            return
        # Bare interval feedback has no preceding timestamp on its first solve.
        # COMPLETE instead covers a full physical frame, regardless of solve cadence.
        interval = _FRAME_S if complete else self._period_s
        dt = interval if self._last_timestamp is None else stamp - self._last_timestamp
        if (
            (complete and not applied.sample_complete)
            or (self._last_timestamp is not None and complete != self._framed)
            or not interval / 2 <= dt <= 2 * interval
            or (complete and abs(dt - interval) > self._period_s / 2)
        ):
            self.retire()
            return
        self._framed = complete
        self._last_timestamp = stamp
        self._silent_s = 0.0
        if self._plateau is not None:
            return
        if self._model.fan_loss:
            fan = applied.actual_fan_duty
            if fan is None or not _finite(fan) or not 0 <= fan <= 1:
                self.retire()
                return
            self._loss = self._fan_loss(fan)
            end = self._elapsed_s + dt
            self._air.append((end, self._loss))
            while self._air[0][0] <= end - self._window_s:
                self._air.popleft()
        self._deliver(dt, duty)

    def _fan_loss(self, fan: float) -> float:
        return (1 + self._model.fan_loss * (fan - 0.65)) / self._model.cool_s

    def _measured_loss(self) -> float:
        # Match cooling to the probe window, using only delivered air. The
        # forward projection instead uses the zero-feed fan or last measurement.
        if not self._air:
            return self._loss
        duration = min(self._elapsed_s, self._window_s)
        start = self._elapsed_s - duration
        integral = 0.0
        for end, loss in self._air:
            integral += (end - start) * loss
            start = end
        return integral / duration

    def _deliver(self, dt: float, duty: float) -> None:
        # Local elapsed seconds keep arbitrary monotonic clock origins out of the model.
        now = self._elapsed_s
        end = now + dt
        if not self._model.dead_s:
            self._fire += (duty - self._fire) * -math.expm1(-dt / self._model.burn_s)
            self._elapsed_s = end
            return
        self._transit.append((now + self._model.dead_s, duty))
        while self._transit and self._transit[0][0] <= end:
            arrival, incoming = self._transit.popleft()
            self._fire += (self._arriving - self._fire) * -math.expm1(-(arrival - now) / self._model.burn_s)
            now, self._arriving = arrival, incoming
        self._fire += (self._arriving - self._fire) * -math.expm1(-(end - now) / self._model.burn_s)
        self._elapsed_s = end

    def _reserve(self, above: float, fire: float) -> float:
        model = self._model
        loss = self._loss if self._coast_fan is None else self._fan_loss(self._coast_fan)
        rate = 1 / model.burn_s
        peak = current = above
        now = self._elapsed_s
        incoming = self._arriving
        # No new feed: pellets already in transit still reach the fire, then
        # the last observed duty is replaced by zero at the transport delay.
        for arrival, duty in self._transit:
            current, fire, high = _coast_interval(current, fire, incoming, arrival - now, rate, loss, model.heat_c_s)
            peak = max(peak, high)
            incoming, now = duty, arrival
        cut = self._elapsed_s + model.dead_s
        if cut > now:
            current, fire, high = _coast_interval(current, fire, incoming, cut - now, rate, loss, model.heat_c_s)
            peak = max(peak, high)
        _, _, high = _coast_interval(current, fire, 0, COAST_HORIZON_S, rate, loss, model.heat_c_s)
        return max(peak, high) - above

    def _begin_plateau(self, target_c: float, *, after_approach: bool = False) -> None:
        self._target = target_c
        self._bias_c = 0.0
        if not after_approach:
            self._probe.clear()
        self._transit.clear()
        self._air.clear()
        self._plateau = deque()

    def _trend_trim(self, now: float, measured_c: float, error: float) -> float:
        # A brief flat spot can end the startup estimate while heat is still
        # arriving. Project one minute ahead using the actual sample interval.
        start_s, start_c = self._probe[0]
        projected_error = error + (measured_c - start_c) * _TREND_S / (now - start_s)
        # Limit the correction to four times the projected excess. Fade the
        # ceiling to zero across the cool half of the band so a dip can recover.
        ceiling = _MAX_TREND_TRIM_C * min(1.0, 1.0 + error / _BAND_C)
        return max(0.0, min(4 * projected_error, ceiling))

    def _plateau_reference(self, error: float, target_c: float, now: float, dt: float) -> float:
        # Integrate only sustained bias, not a lid dip, setpoint ramp or probe spike.
        # A cool pit can unwind the correction but never authorize extra heat.
        history = self._plateau
        assert history is not None
        if abs(error) > 2 * _BAND_C:
            history.clear()
            self._bias_c = 0.0
        else:
            history.append((now, error))
            start = now - _PLATEAU_WINDOW_S
            while len(history) > 1 and history[1][0] <= start:
                history.popleft()
            if history[0][0] <= start:
                low = high = error
                integral = 0.0
                for stamp, value in history:
                    low, high = min(value, low), max(value, high)
                    if stamp > start:
                        integral += (stamp - start) * value
                        start = stamp
                if high - low < _BAND_C:
                    self._bias_c = min(_BAND_C, max(0.0, self._bias_c + integral / _PLATEAU_WINDOW_S * dt / 300))
            # A previous model's high-side correction can outlast the heat.
            # Release it on current cold readings even while the window is mixed.
            if error < 0 and self._bias_c > 0:
                self._bias_c = max(0.0, self._bias_c + error * dt / _PLATEAU_WINDOW_S)
        return target_c - self._bias_c

    def reference(self, measured_c: float, target_c: float) -> float:
        """Called once per native solve, not for every scheduler or PWM tick."""
        if self._retired:
            return target_c
        if not _finite(measured_c) or not _finite(target_c):
            self.retire()
            return target_c
        previous = self._sample_s
        now = self._next_sample_s
        self._next_sample_s = None
        if now is None:
            # Offline direct solves use the simulator's fixed sample clock.
            now = 0.0 if previous is None else previous + self._period_s
            self._silent_s += 0.0 if previous is None else self._period_s
        elif self._last_timestamp is not None:
            self._silent_s = max(0.0, now - self._last_timestamp)
        elif previous is not None:
            self._silent_s += now - previous
        self._sample_s = now
        dt = 0.0 if previous is None else now - previous
        cadence = _FRAME_S if self._framed or self._last_timestamp is None else self._period_s
        if self._silent_s > cadence + self._period_s:
            self.retire()
            return target_c
        gap = target_c - measured_c
        if self._target is None:
            self._target = target_c
            if gap <= _APPROACH_C:
                self._begin_plateau(target_c)
                return target_c
            self._warm = gap <= 0.2 * (target_c - self._model.ambient_c)
        if target_c != self._target:
            self._begin_plateau(target_c)
            return target_c
        # Only a real approach carries a trend into Hold. A near-target entry
        # or setpoint change starts with no previous ramp to extrapolate.
        if self._plateau is None or self._probe:
            self._probe.append((now, measured_c))
            while len(self._probe) > 1 and self._probe[1][0] <= now - _TREND_S:
                self._probe.popleft()
        if self._plateau is not None:
            reference = self._plateau_reference(-gap, target_c, now, dt)
            if not self._probe:
                return reference
            return min(reference, target_c - self._trend_trim(now, measured_c, -gap))
        cutoff = now - self._window_s
        if len(self._probe) < 3 or not self._probe[0][0] <= cutoff < self._probe[-2][0] or self._last_timestamp is None:
            return target_c
        start_s, start = next(sample for sample in reversed(self._probe) if sample[0] <= cutoff)
        midpoint = (now + start_s) / 2
        middle_s, middle = min(self._probe, key=lambda sample: abs(sample[0] - midpoint))
        slope = min((measured_c - middle) / (now - middle_s), (middle - start) / (middle_s - start_s))
        approach_limit = COAST_HORIZON_S if self._warm else 2 * COAST_HORIZON_S
        if (gap <= _BAND_C and slope <= 0) or self._elapsed_s >= approach_limit:
            self._begin_plateau(target_c, after_approach=True)
            return target_c - self._trend_trim(now, measured_c, -gap)
        above = measured_c - self._model.ambient_c
        inferred = min(1.0, (slope + self._measured_loss() * above) / self._model.heat_c_s)
        if self._warm:
            # A hot restart has no cold-start inventory prior. Require a sustained
            # measured rise and release the brake immediately when it disappears.
            if slope <= 0:
                return target_c
            fire = inferred
        else:
            # A short dip needn't erase the fire, but a full window without a
            # net rise contradicts a large burn inventory. Don't starve a flat pit.
            if measured_c <= start and measured_c <= middle:
                self._fire = min(self._fire, max(0.0, inferred))
                return target_c
            self._fire = fire = max(self._fire, inferred)
        reserve = self._reserve(above, fire)
        reserve += min(reserve, _BAND_C)
        change = reserve + 2 * max(0.0, reserve - max(0.0, gap))
        if self._warm:
            change = min(change, _APPROACH_C)
        return min(target_c, max(target_c - change, measured_c - _APPROACH_C))
