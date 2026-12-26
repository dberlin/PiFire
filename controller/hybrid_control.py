"""Bound predictive auger moves by the peak after the next feed.

Run each thermal prior over a range of pellet transport lags. Weigh their
predictions by recent one-frame errors. The proposed feed is never used as
evidence of what actually reached the fire.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from typing import Self

import numpy as np

from common.mpc_learning import MPC_OBSERVATION_FRAME_S

# Model assumptions, not safety bounds.
_FRAME = MPC_OBSERVATION_FRAME_S
MAX_TRANSPORT_LAG_S = 300
COAST_HORIZON_S = 600
_NOISE_C = 0.5
_CORRECTION = 0.25
_BAND_C = 5 / 1.8
_TRIM_LIMIT_C = 10 / 1.8


@dataclass(frozen=True, slots=True)
class CookProfile:
    """Effective dynamics, not separately identifiable masses or fuel energies."""

    dead_s: float = 100.0
    burn_s: float = 100.0
    heat_c_s: float = 0.25
    cool_s: float = 2200.0
    initial_load: float = 0.25
    ambient_c: float = 20.0
    fan_loss: float = 0.0

    def __post_init__(self):
        if not all(math.isfinite(v) for v in asdict(self).values()):
            raise ValueError("non-finite grill profile")
        if self.dead_s < 0 or min(self.burn_s, self.heat_c_s, self.cool_s) <= 0:
            raise ValueError("invalid thermal dynamics")
        if not 0 <= self.initial_load <= 1 or not 0 <= self.fan_loss <= 1:
            raise ValueError("invalid initial load or fan loss")


def default_profiles() -> tuple[CookProfile, ...]:
    """Archive-free full-fan priors spanning light and heavy chambers.

    Reduce the generic and MAK calibrations in controller.grill_sim to H/C
    and C/loss. Near 225 F, loss is about 0.77 (0.42 * 1.3 convection plus
    ~0.22 radiation). Lump burn, firepot transfer and probe lag into 19 s
    (1/0.11 + 9/1.69 + 4.5). The observer sweeps transport delay separately.
    """
    return tuple(
        CookProfile(
            dead_s=delay,
            burn_s=19.0,
            heat_c_s=heat / capacity,
            cool_s=capacity / 0.77,
            initial_load=load,
            ambient_c=ambient,
        )
        for capacity, heat, delay, ambient in ((300.0, 420.0, 20.0, 17.0), (3115.9, 958.8, 100.0, 20.0))
        # Hold may begin with an empty auger path or an established fire.
        for load in (0.0, 0.25, 0.5)
    )


class CoastController:
    """One observer bank and one measured fuel/air input per closed frame."""

    @classmethod
    def from_profile(cls, profile: CookProfile, *, maximum: float, coast_fan: float | None = None) -> Self:
        """Use the identified delay, but infer the new Hold's initial fire from scratch."""
        if not 0 <= profile.dead_s <= MAX_TRANSPORT_LAG_S or profile.dead_s % _FRAME:
            raise ValueError("transport delay must be on the observer's physical frame grid")
        model = cls(
            tuple(replace(profile, initial_load=load) for load in (0.0, 0.25, 0.5)),
            ambient_c=profile.ambient_c,
            maximum=maximum,
            fixed_lag=int(profile.dead_s // _FRAME),
        )
        if coast_fan is not None:
            # When we own the fan, zero feed implies minimum airflow. Never
            # assume today's high-fire cooling continues after a fuel cut.
            if not 0 <= coast_fan <= 1:
                raise ValueError("coast fan must be a duty fraction")
            model._coast_fan = coast_fan
            if model.fan_sensitive:
                model._set_airflow(coast_fan)
        return model

    def __init__(
        self,
        profiles: Sequence[CookProfile],
        *,
        ambient_c: float,
        maximum: float,
        fixed_lag: int | None = None,
    ):
        if not profiles or not 0 < maximum <= 1:
            raise ValueError("provide at least one prior and a physical duty limit")
        self.maximum = maximum
        self.ambient_c = ambient_c
        lag_frames = MAX_TRANSPORT_LAG_S // _FRAME
        lags = range(lag_frames + 1) if fixed_lag is None else (fixed_lag,)
        bank = [(p, lag) for p in profiles for lag in lags]
        self.lag = np.array([lag for _, lag in bank])
        self._burn_s = np.array([p.burn_s for p, _ in bank])
        self._rate = 1 / self._burn_s
        self._cool_s = np.array([p.cool_s for p, _ in bank])
        self._fan_loss = np.array([p.fan_loss for p, _ in bank])
        self.fan_sensitive = bool(self._fan_loss.any())
        self._heat = np.array([p.heat_c_s for p, _ in bank])
        self._coast_fan: float | None = None
        self.burning = np.array([p.initial_load for p, _ in bank], dtype=float)
        self.history = np.repeat(self.burning[:, None], lag_frames, axis=1)
        self.score = np.zeros(len(bank))
        self.expected = None
        self.temperature = None
        self.decay = np.exp(-_FRAME * self._rate)
        self._set_airflow(1.0)
        self._last_fire_gain = self.fire_gain

    def _gains(self, fan: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        loss = (1 + self._fan_loss * (fan - 0.65)) / self._cool_s
        cool = np.exp(-_FRAME * loss)
        fire_gain = self._heat * np.divide(
            cool - self.decay,
            self._rate - loss,
            out=_FRAME * cool,
            where=np.abs(self._rate - loss) > 1e-10,
        )
        return cool, fire_gain, self._heat * (1 - cool) / loss - fire_gain

    def _set_airflow(self, fan: float) -> None:
        self._forecast_fan = fan
        self.cool, self.fire_gain, self.feed_gain = self._gains(fan)
        self._response_dirty = True

    def _prepare_response(self) -> None:
        # Validation never solves a move. Only build the horizon for live requests.
        self._response_dirty = False
        # Each future endpoint is affine in (chamber above ambient, fire,
        # next duty), with no further delivery. Precompute these coefficients.
        shape = (COAST_HORIZON_S // _FRAME, len(self.lag))
        self.chamber = np.empty(shape)
        self.reserve = np.empty(shape)
        self.new_fuel = np.empty(shape)
        self.chamber[0] = self.cool
        self.reserve[0] = self.fire_gain
        self.new_fuel[0] = self.feed_gain
        remaining = 1 - self.decay
        for i in range(1, len(self.chamber)):
            self.chamber[i] = self.chamber[i - 1] * self.cool
            self.reserve[i] = self.reserve[i - 1] * self.cool + self.fire_gain * self.decay**i
            self.new_fuel[i] = self.new_fuel[i - 1] * self.cool + self.fire_gain * remaining
            remaining *= self.decay
        # A revised probe reading decays through transit and the coast horizon.
        self._probe_gain = self.chamber * self.cool**self.lag

    def _open_frame(self, measured_c: float) -> None:
        if self.temperature is not None:
            raise RuntimeError("report the preceding frame delivery first")
        self.temperature = measured_c - self.ambient_c
        if self.expected is not None:
            residual = self.temperature - self.expected
            self.score *= math.exp(-_FRAME / COAST_HORIZON_S)
            self.score += residual**2
            self.burning = np.clip(self.burning + _CORRECTION * residual / self._last_fire_gain, 0, 1)
        best = self.score.min()
        weights = np.exp(-0.5 * (self.score - best) / (_NOISE_C**2 + best / 10))
        self._weights = weights / weights.sum()

    def predict_delivery(self, measured_c: float, duty: float, *, fan: float = 1.0) -> float:
        """Advance a replay by one measured input without seeing its endpoint."""
        self._open_frame(measured_c)
        self.observe_delivery(duty, fan=fan)
        return self.ambient_c + float(self.expected @ self._weights)

    def predict_cut(self, measured_c: float, frames: int, *, fan: float) -> tuple[float, tuple[float, ...]]:
        """Freeze a zero-feed forecast at the cut, then score the first measured input."""
        if not 1 <= frames <= COAST_HORIZON_S // _FRAME:
            raise ValueError("coast length outside the predictive horizon")
        self._open_frame(measured_c)
        forecast = self._coast_endpoints(measured_c - self.ambient_c, frames)
        self.observe_delivery(0.0, fan=fan)
        return self.ambient_c + float(self.expected @ self._weights), forecast

    def coast_forecast(self, frames: int) -> tuple[float, ...]:
        """Open-loop endpoints from the last delivery, assuming no further fuel."""
        if self.expected is None or self.temperature is not None:
            raise RuntimeError("complete a delivery before forecasting a coast")
        if not 1 <= frames <= COAST_HORIZON_S // _FRAME:
            raise ValueError("coast length outside the predictive horizon")
        first = self.ambient_c + float(self.expected @ self._weights)
        return (first, *self._coast_endpoints(self.expected, frames - 1))

    def _coast_endpoints(self, chamber, frames: int) -> tuple[float, ...]:
        fire = self.burning
        forecast = []
        for step in range(1, frames + 1):
            age = self.lag - step
            arriving = np.where(age >= 0, self.history[np.arange(len(age)), np.maximum(age, 0)], 0.0)
            chamber = self.cool * chamber + self.fire_gain * fire + self.feed_gain * arriving
            fire = self.decay * fire + (1 - self.decay) * arriving
            forecast.append(self.ambient_c + float(chamber @ self._weights))
        return tuple(forecast)

    def request(self, measured_c: float, target_c: float) -> float:
        self._open_frame(measured_c)
        if self._response_dirty:
            self._prepare_response()
        # Predict up to the point where a new command can first have any effect.
        chamber = np.full_like(self.burning, self.temperature)
        fire = self.burning
        for age in reversed(range(self.history.shape[1])):
            past = self.history[:, age]
            waiting = self.lag > age
            chamber = np.where(waiting, self.cool * chamber + self.fire_gain * fire + self.feed_gain * past, chamber)
            fire = np.where(waiting, self.decay * fire + (1 - self.decay) * past, fire)
        self._frame_target_c = target_c
        self._headroom = target_c - self.ambient_c - self.chamber * chamber - self.reserve * fire
        return self._choose(self._headroom, self._weights)

    def refresh(self, measured_c: float, target_c: float) -> float:
        """Revise an open frame's move without changing its observation or time base."""
        if self.temperature is None:
            raise RuntimeError("request a frame before refreshing it")
        # Only these two affine terms change. Keep the opening temperature
        # for the prediction against which the next frame will be scored.
        delta = measured_c - self.ambient_c - self.temperature
        headroom = self._probe_gain * -delta
        headroom += target_c - self._frame_target_c
        headroom += self._headroom
        return self._choose(headroom, self._weights)

    def _choose(self, headroom, weights):
        # Use predicted headroom at arrival, not the instantaneous reading:
        # a cooling pit already above target may need maintenance fuel now.
        limits = np.min(headroom / self.new_fuel, axis=0)
        return float(np.clip(np.average(np.clip(limits, 0.0, self.maximum), weights=weights), 0, self.maximum))

    def _advance_fuel(self, duty: float) -> np.ndarray:
        if not 0 <= duty <= 1:
            raise ValueError("expected a measured duty for the current frame")
        arriving = np.where(self.lag == 0, duty, self.history[np.arange(len(self.lag)), self.lag - 1])
        self.burning = self.decay * self.burning + (1 - self.decay) * arriving
        self.history[:, 1:] = self.history[:, :-1]
        self.history[:, 0] = duty
        return arriving

    def prime_delivery(self, duty: float, *, fan: float = 1.0) -> None:
        """Replay measured inputs before the first reliable endpoint, without scoring it."""
        if self.temperature is not None or self.expected is not None:
            raise RuntimeError("cannot prime fuel after starting the observer")
        if not 0 <= fan <= 1:
            raise ValueError("expected measured fan delivery")
        if self.fan_sensitive and self._coast_fan is None and fan != self._forecast_fan:
            self._set_airflow(fan)
        self._advance_fuel(duty)

    def observe_delivery(self, duty: float, *, fan: float | None = 1.0) -> None:
        if self.temperature is None:
            raise ValueError("expected a measured duty for the current frame")
        if self.fan_sensitive and (fan is None or not 0 <= fan <= 1):
            raise ValueError("expected measured fan delivery")
        cool, fire_gain, feed_gain = self.cool, self.fire_gain, self.feed_gain
        if self.fan_sensitive and fan is not None and fan != self._forecast_fan:
            if self._coast_fan is None:
                # No future PWM samples in replay: persist only the last measurement.
                self._set_airflow(fan)
                cool, fire_gain, feed_gain = self.cool, self.fire_gain, self.feed_gain
            else:
                cool, fire_gain, feed_gain = self._gains(fan)
        fire = self.burning
        arriving = self._advance_fuel(duty)
        self._last_fire_gain = fire_gain
        self.expected = cool * self.temperature + fire_gain * fire + feed_gain * arriving
        self.temperature = None


class AdaptiveMPC(CoastController):
    """Same observer; optimize a 100 s move plus a maintenance block instead of a single pulse."""

    def __init__(self, profiles, *, ambient_c, maximum, fixed_lag=None):
        super().__init__(profiles, ambient_c=ambient_c, maximum=maximum, fixed_lag=fixed_lag)
        duties = np.linspace(0, maximum, 10)
        first, tail = np.meshgrid(duties, duties, indexing="ij")
        self.first = first.ravel()
        self.tail = tail.ravel()
        self.last = 0.0
        self._previous_move = 0.0

    def _prepare_response(self) -> None:
        super()._prepare_response()
        response = self.new_fuel.cumsum(axis=0)
        self.maintenance = np.zeros_like(response)
        self.maintenance[5:] = response[:-5]
        self.move = response - self.maintenance

    def observe_delivery(self, duty: float, *, fan: float | None = 1.0) -> None:
        super().observe_delivery(duty, fan=fan)
        # Intermediate refreshes must not become additional moves in the cost.
        self._previous_move = self.last

    def _choose(self, headroom, weights):
        # Each hypothesis starts its cost at the first controllable instant.
        error = -(headroom @ weights)[:, None]
        forecast = error + (self.move @ weights)[:, None] * self.first
        forecast += (self.maintenance @ weights)[:, None] * self.tail
        cost = (forecast**2 * (1 + 4 * (forecast > 0))).mean(axis=0)
        cost += 2 * ((self.first - self._previous_move) ** 2 + (self.first - self.tail) ** 2)
        self.last = float(self.first[cost.argmin()])
        return self.last


class HybridMPC(AdaptiveMPC):
    """Let the predictive move reduce, never increase, a risky coast pulse."""

    def __init__(self, profiles, *, ambient_c, maximum, fixed_lag=None):
        super().__init__(profiles, ambient_c=ambient_c, maximum=maximum, fixed_lag=fixed_lag)
        self._approach_target: float | None = None
        self._heating = False
        self._last_probe: float | None = None
        self._last_rise = 0.0
        self._runout_frames = self.lag + self._burn_s / _FRAME
        self._brake_c = 0.0

    def _optimization_target(self, measured_c: float, target_c: float) -> float:
        return target_c

    def request(self, measured_c: float, target_c: float) -> float:
        duty = super().request(measured_c, self._optimization_target(measured_c, target_c))
        gap = target_c - measured_c
        if self._last_probe is None or self._approach_target != target_c:
            self._approach_target = target_c
            # A hot restart can be several bands under a high sear setpoint
            # while already holding most of the target's thermal energy.
            self._heating = gap > max(4 * _BAND_C, 0.2 * (target_c - self.ambient_c))
            self._last_rise = 0.0
        rise = 0.0 if self._last_probe is None else measured_c - self._last_probe
        if gap <= _BAND_C and rise <= 0:
            self._heating = False
        # On a long heat-up the plateau fit can underestimate energy in flight.
        # Require two consecutive rises and use the smaller, not a probe spike.
        sustained = max(0.0, min(self._last_rise, rise))
        self._brake_c = sustained * float(self._weights @ self._runout_frames) if self._heating else 0.0
        self._last_probe = measured_c
        self._last_rise = rise
        return self._brake(duty, gap)

    def refresh(self, measured_c: float, target_c: float) -> float:
        duty = super().refresh(measured_c, self._optimization_target(measured_c, target_c))
        if target_c != self._approach_target:
            return duty
        return self._brake(duty, target_c - measured_c)

    def _brake(self, duty: float, gap: float) -> float:
        if self._brake_c > 0:
            # Taper over one control band. A refresh revises headroom, not time.
            self.last = duty * min(1.0, max(0.0, (gap - self._brake_c) / _BAND_C))
        return self.last

    def _choose(self, headroom, weights):
        coast = CoastController._choose(self, headroom, weights)
        if coast == 0:
            self.last = 0.0
            return self.last

        # Ask how far each lag hypothesis would overshoot if this pulse
        # continued for the full MPC move. Disagreement alone isn't risk.
        peak = np.max(self.move * coast - headroom, axis=0)
        spread = math.sqrt(weights @ ((peak - weights @ peak) ** 2))
        risk = weights @ np.clip(peak / _BAND_C, 0, 1)
        confidence = min(1, spread / _BAND_C) * min(1, 2 * risk)
        predictive = super()._choose(headroom, weights)
        self.last = float(coast - confidence * max(0, coast - predictive))
        return self.last


class TrimmedHybridMPC(HybridMPC):
    """Slowly correct a persistent plateau bias without altering the observer."""

    def __init__(self, profiles, *, ambient_c, maximum, fixed_lag=None):
        super().__init__(profiles, ambient_c=ambient_c, maximum=maximum, fixed_lag=fixed_lag)
        self._past: deque[float] = deque(maxlen=6)
        self._target_c = None
        self.trim_c = 0.0

    def _optimization_target(self, measured_c: float, target_c: float) -> float:
        return target_c if self._plateau_changed(measured_c, target_c) else target_c + self.trim_c

    def request(self, measured_c: float, target_c: float) -> float:
        # Don't integrate a duplicate request that the observer will reject.
        if self.temperature is None:
            self._update_trim(measured_c, target_c)
        return super().request(measured_c, target_c)

    def _plateau_changed(self, measured_c: float, target_c: float) -> bool:
        return target_c != self._target_c or abs(measured_c - self._past[-1]) > 10 / 1.8

    def _update_trim(self, measured_c: float, target_c: float) -> None:
        past = self._past
        if self._plateau_changed(measured_c, target_c):
            past.clear()
            self.trim_c = 0.0
            self._target_c = target_c
        past.append(measured_c)
        if len(past) == past.maxlen and max(past) - min(past) < _BAND_C and abs(target_c - measured_c) < 20 / 1.8:
            self.trim_c += (target_c - sum(past) / len(past)) * _FRAME / 300
            self.trim_c = max(-_TRIM_LIMIT_C, min(_TRIM_LIMIT_C, self.trim_c))
