"""Offline alternative to MPC: constrain the peak after the next feed.

Every prior comes from the same grill. Each runs several possible pellet
transport lags, because combustion already in progress at Hold entry is not
repeatable. Weigh their predictions by recent one-frame errors. The proposed
feed is never used as evidence of what actually reached the fire.
"""

from __future__ import annotations

import math
from collections import deque
from typing import TYPE_CHECKING

import numpy as np

from common.mpc_learning import MPC_OBSERVATION_FRAME_S

if TYPE_CHECKING:
    from collections.abc import Sequence

    from tools.experiments.cook_sim import CookProfile

# Experimental assumptions, not safety bounds or production MPC settings.
_FRAME = MPC_OBSERVATION_FRAME_S
_MAX_LAG_S = 300
_COAST_S = 600
_NOISE_C = 0.5
_CORRECTION = 0.25
_BAND_C = 5 / 1.8
_TRIM_LIMIT_C = 10 / 1.8


class CoastController:
    """One observer bank, one fixed full fan, one delivered-duty sample per frame."""

    def __init__(self, profiles: Sequence[CookProfile], *, ambient_c: float, maximum: float):
        if not profiles or not 0 < maximum <= 1:
            raise ValueError("provide at least one prior and a physical duty limit")
        self.maximum = maximum
        self.ambient_c = ambient_c
        lag_frames = _MAX_LAG_S // _FRAME
        bank = [(p, lag) for p in profiles for lag in range(lag_frames + 1)]
        self.lag = np.array([lag for _, lag in bank])
        rate = np.array([1 / p.burn_s for p, _ in bank])
        loss = np.array([(1 + 0.35 * p.fan_loss) / p.cool_s for p, _ in bank])
        heat = np.array([p.heat_c_s for p, _ in bank])
        self.burning = np.array([p.initial_load for p, _ in bank], dtype=float)
        self.history = np.repeat(self.burning[:, None], lag_frames, axis=1)
        self.score = np.zeros(len(bank))
        self.expected = None
        self.temperature = None
        self.decay = np.exp(-_FRAME * rate)
        self.cool = np.exp(-_FRAME * loss)
        self.fire_gain = heat * np.divide(
            self.cool - self.decay,
            rate - loss,
            out=_FRAME * self.cool,
            where=np.abs(rate - loss) > 1e-10,
        )
        self.feed_gain = heat * (1 - self.cool) / loss - self.fire_gain

        # Each future endpoint is affine in (chamber above ambient, fire,
        # next duty), with no further delivery. Precompute these coefficients.
        shape = (_COAST_S // _FRAME, len(bank))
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

    def request(self, measured_c: float, target_c: float) -> float:
        if self.temperature is not None:
            raise RuntimeError("report the preceding frame delivery first")
        self.temperature = measured_c - self.ambient_c
        if self.expected is not None:
            residual = self.temperature - self.expected
            self.score *= math.exp(-_FRAME / _COAST_S)
            self.score += residual**2
            self.burning = np.clip(self.burning + _CORRECTION * residual / self.fire_gain, 0, 1)
        # Predict up to the point where a new command can first have any effect.
        chamber = np.full_like(self.burning, self.temperature)
        fire = self.burning
        for age in reversed(range(self.history.shape[1])):
            past = self.history[:, age]
            waiting = self.lag > age
            chamber = np.where(waiting, self.cool * chamber + self.fire_gain * fire + self.feed_gain * past, chamber)
            fire = np.where(waiting, self.decay * fire + (1 - self.decay) * past, fire)
        headroom = target_c - self.ambient_c - self.chamber * chamber - self.reserve * fire
        best = self.score.min()
        weights = np.exp(-0.5 * (self.score - best) / (_NOISE_C**2 + best / 10))
        return self._choose(headroom, weights / weights.sum())

    def _choose(self, headroom, weights):
        # Use predicted headroom at arrival, not the instantaneous reading:
        # a cooling pit already above target may need maintenance fuel now.
        limits = np.min(headroom / self.new_fuel, axis=0)
        return float(np.clip(np.average(np.clip(limits, 0.0, self.maximum), weights=weights), 0, self.maximum))

    def observe_delivery(self, duty: float) -> None:
        if self.temperature is None or not 0 <= duty <= 1:
            raise ValueError("expected a measured duty for the current frame")
        arriving = np.where(self.lag == 0, duty, self.history[np.arange(len(self.lag)), self.lag - 1])
        self.expected = self.cool * self.temperature + self.fire_gain * self.burning + self.feed_gain * arriving
        self.burning = self.decay * self.burning + (1 - self.decay) * arriving
        self.history[:, 1:] = self.history[:, :-1]
        self.history[:, 0] = duty
        self.temperature = None


class AdaptiveMPC(CoastController):
    """Same observer; optimize a 100 s move plus a maintenance block instead of a single pulse."""

    def __init__(self, profiles, *, ambient_c, maximum):
        super().__init__(profiles, ambient_c=ambient_c, maximum=maximum)
        duties = np.linspace(0, maximum, 10)
        first, tail = np.meshgrid(duties, duties, indexing="ij")
        self.first = first.ravel()
        self.tail = tail.ravel()
        response = self.new_fuel.cumsum(axis=0)
        self.maintenance = np.zeros_like(response)
        self.maintenance[5:] = response[:-5]
        self.move = response - self.maintenance
        self.last = 0.0

    def _choose(self, headroom, weights):
        # Each hypothesis starts its cost at the first controllable instant.
        error = -(headroom @ weights)[:, None]
        forecast = error + (self.move @ weights)[:, None] * self.first
        forecast += (self.maintenance @ weights)[:, None] * self.tail
        cost = (forecast**2 * (1 + 4 * (forecast > 0))).mean(axis=0)
        cost += 2 * ((self.first - self.last) ** 2 + (self.first - self.tail) ** 2)
        self.last = float(self.first[cost.argmin()])
        return self.last


class HybridMPC(AdaptiveMPC):
    """Let the predictive move reduce, never increase, a risky coast pulse."""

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

    def __init__(self, profiles, *, ambient_c, maximum):
        super().__init__(profiles, ambient_c=ambient_c, maximum=maximum)
        self._past: deque[float] = deque(maxlen=6)
        self._target_c = None
        self.trim_c = 0.0

    def request(self, measured_c: float, target_c: float) -> float:
        # Don't integrate a duplicate request that the observer will reject.
        if self.temperature is None:
            self._update_trim(measured_c, target_c)
        return super().request(measured_c, target_c + self.trim_c)

    def _update_trim(self, measured_c: float, target_c: float) -> None:
        past = self._past
        if target_c != self._target_c or (past and abs(measured_c - past[-1]) > 10 / 1.8):
            past.clear()
            self.trim_c = 0.0
            self._target_c = target_c
        past.append(measured_c)
        if len(past) == past.maxlen and max(past) - min(past) < _BAND_C and abs(target_c - measured_c) < 20 / 1.8:
            self.trim_c += (target_c - sum(past) / len(past)) * _FRAME / 300
            self.trim_c = max(-_TRIM_LIMIT_C, min(_TRIM_LIMIT_C, self.trim_c))
