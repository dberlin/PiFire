"""Offline quality comparisons. No model here is installed in a running controller."""

import math
from copy import copy

import numpy as np
from scipy.optimize import minimize, nnls

from common.mpc_learning import MPC_FORECAST_HORIZON_SECONDS, MPC_OBSERVATION_FRAME_S
from controller.smith_predictor import FORM_SOPDT, SmithPredictor

_DT = MPC_OBSERVATION_FRAME_S
_HORIZON = max(MPC_FORECAST_HORIZON_SECONDS) // _DT


class SmithControl:
    """Standalone SOPDT Smith correction plus equilibrium feed and PD feedback.

    This uses the actual Smith implementation but is NOT an activated PID-SP
    checkpoint. The grill's latest prior supplies both time constants.
    """

    def __init__(self, profile, *, ambient_c, maximum):
        self.maximum = maximum
        self.ambient = ambient_c
        self.cool = profile.cool_s / (1 + 0.35 * profile.fan_loss)
        self.burn = profile.burn_s
        self.gain = profile.heat_c_s
        self.predictor = SmithPredictor()
        model = {
            "form": FORM_SOPDT,
            "K": 1.8 * self.gain * self.cool,
            "tau_1": self.burn,
            "tau_2": self.cool,
            "theta": profile.dead_s,
        }
        if not self.predictor.trust(model):
            raise ValueError("invalid Smith prior")
        self.time = 0
        self.selected_c = None

    def request(self, measured_c, target_c):
        previous = self.selected_c
        self.selected_c = (self.predictor.temperature(1.8 * measured_c + 32, self.time) - 32) / 1.8
        rate = 0.0 if previous is None else (self.selected_c - previous) / _DT
        equilibrium = (target_c - self.ambient) / self.cool
        correction = (target_c - self.selected_c - rate * self.burn) / max(self.burn / 2, 40)
        return min(self.maximum, max(0.0, (equilibrium + correction) / self.gain))

    def observe_delivery(self, duty):
        self.predictor.record_interval(self.time, self.time + _DT, duty)
        self.time += _DT


class DisturbanceControl:
    """Second-order linear ADRC with a discrete extended state observer."""

    def __init__(self, profile, *, maximum):
        self.maximum = maximum
        self.input_gain = profile.heat_c_s / profile.burn_s
        self.omega = 1 / max(60.0, profile.dead_s * 2.5, profile.burn_s / 2)
        pole = math.exp(-3 * self.omega * _DT)
        self.innovation = (1 - pole**3, 1.5 * (1 - pole) ** 2 * (1 + pole) / _DT, (1 - pole) ** 3 / _DT**2)
        self.temperature = None
        self.rate = self.disturbance = 0.0

    def request(self, measured_c, target_c):
        if self.temperature is None:
            self.temperature = measured_c
        residual = measured_c - self.temperature
        a, b, c = self.innovation
        self.temperature += a * residual
        self.rate += b * residual
        self.disturbance += c * residual
        acceleration = (target_c - self.temperature) * self.omega**2 - 2 * self.omega * self.rate
        return min(self.maximum, max(0.0, (acceleration - self.disturbance) / self.input_gain))

    def observe_delivery(self, duty):
        acceleration = self.input_gain * duty + self.disturbance
        self.temperature += self.rate * _DT + acceleration * _DT**2 / 2
        self.rate += acceleration * _DT


# A common causal basis for both learned models: transport followed by
# exponentially decaying fire. Fits are per grill; no labels from other rigs.
_LAGS = np.repeat([0, 3, 6, 9, 12], 3)
_DECAY = np.exp(-_DT / np.tile([60, 160, 350], 5))
_HISTORY = int(max(_LAGS))


def _fit(traces, neural):
    features = []
    changes = []
    for trace in traces:
        duty = trace.auger_s / _DT
        ambient = trace.startup_c if trace.startup_c is not None else 20.0
        fire = np.full(len(_LAGS), 0.3)
        history = np.r_[np.full(_HISTORY, 0.3), duty]
        for i, change in enumerate(np.diff(trace.temp_c)):
            fire = fire * _DECAY + (1 - _DECAY) * history[_HISTORY + i - _LAGS]
            features.append(np.r_[fire, (ambient - trace.temp_c[i]) / 100])
            changes.append(change)
    x = np.asarray(features)
    y = np.asarray(changes)
    d = len(_LAGS) + 1
    penalty = 0.5
    linear, _ = nnls(np.vstack([x, math.sqrt(penalty) * np.eye(d)]), np.r_[y, np.zeros(d)])
    if not neural:
        return linear, None, None
    # Train a six-unit tanh residual end-to-end, retaining the nonnegative
    # linear path. The action search and observer are identical in both arms.
    hidden = 6
    initial = np.r_[linear, np.random.default_rng(27).normal(0, 0.15, d * hidden), np.zeros(hidden)]

    def unpack(z):
        return z[:d], z[d:-hidden].reshape(d, hidden), z[-hidden:]

    def objective(z):
        w, connections, output = unpack(z)
        activation = np.tanh(x @ connections)
        error = x @ w + activation @ output - y
        grad = x.T @ ((error[:, None] * output) * (1 - activation**2))
        gradient = np.r_[x.T @ error, grad.ravel(), activation.T @ error] + penalty * z
        return 0.5 * (error @ error + penalty * (z @ z)), gradient

    fit = minimize(
        objective,
        initial,
        method="L-BFGS-B",
        jac=True,
        bounds=[(0, None)] * d + [(None, None)] * (len(initial) - d),
        options={"maxiter": 1500},
    )
    if not fit.success:
        raise RuntimeError(f"neural identification failed: {fit.message}")
    return unpack(fit.x)


class LearnedMPC:
    """Direct shooting with two feed blocks and a receding ten-minute horizon."""

    def __init__(self, traces, *, ambient_c, maximum, neural):
        self.w, self.hidden, self.output = _fit(traces, neural)
        actions = np.linspace(0.0, maximum, 10)
        first, tail = np.meshgrid(actions, actions, indexing="ij")
        self.plans = np.repeat(np.column_stack([first.ravel(), tail.ravel()]), [5, _HORIZON - 5], axis=1)
        self.reset(ambient_c)

    def reset(self, ambient_c):
        self.ambient = ambient_c
        self.history = np.full(_HISTORY, 0.3)
        self.fire = np.full(len(_LAGS), 0.3)
        self.bias = self.previous = 0.0
        self.expected = None
        self.measured = None

    def _change(self, fire, temperature):
        features = np.column_stack([fire, (self.ambient - temperature) / 100])
        change = features @ self.w
        if self.hidden is not None:
            change += np.tanh(features @ self.hidden) @ self.output
        return change

    def predict(self, measured_c, plans):
        n, frames = plans.shape
        inputs = np.column_stack([np.broadcast_to(self.history, (n, _HISTORY)), plans])
        result = np.empty_like(plans, dtype=float)
        temperature = np.full(n, measured_c, dtype=float)
        fire = self.fire
        for i in range(frames):
            fire = fire * _DECAY + (1 - _DECAY) * inputs[:, _HISTORY + i - _LAGS]
            temperature += self._change(fire, temperature) + self.bias * math.exp(-i / 10)
            result[:, i] = temperature
        return result

    def correct(self, measured_c):
        self.measured = measured_c
        if self.expected is not None:
            self.bias += 0.3 * (measured_c - self.expected - self.bias)

    def request(self, measured_c, target_c):
        self.correct(measured_c)
        error = self.predict(measured_c, self.plans) - target_c
        cost = np.mean(error**2 * (1 + 1.5 * (error > 0)), axis=1)
        cost += 2 * (self.plans[:, 0] - self.previous) ** 2 + 2 * (self.plans[:, 0] - self.plans[:, -1]) ** 2
        self.previous = float(self.plans[cost.argmin(), 0])
        return self.previous

    def observe_delivery(self, duty):
        arriving = np.r_[self.history, duty][_HISTORY - _LAGS]
        self.fire = self.fire * _DECAY + (1 - _DECAY) * arriving
        self.history[:-1] = self.history[1:]
        self.history[-1] = duty
        self.expected = self.measured + self._change(self.fire[None, :], np.array([self.measured]))[0]


def conditional_rmse(controller, trace):
    """Retrospective plant score with known future delivery, not an online forecast."""
    if len(trace.auger_s) < _HORIZON:
        raise ValueError("need a full prediction horizon")
    model = copy(controller)
    model.reset(trace.startup_c if trace.startup_c is not None else 20.0)
    horizons = np.asarray(MPC_FORECAST_HORIZON_SECONDS) // _DT
    duty = trace.auger_s / _DT
    errors = []
    for i in range(len(duty) - _HORIZON + 1):
        model.correct(trace.temp_c[i])
        predicted = model.predict(trace.temp_c[i], duty[None, i : i + _HORIZON])
        errors.append(predicted[0, horizons - 1] - trace.temp_c[i + horizons])
        model.observe_delivery(duty[i])
    return dict(
        zip(MPC_FORECAST_HORIZON_SECONDS, (1.8 * np.sqrt(np.mean(np.square(errors), axis=0))).tolist(), strict=True)
    )
