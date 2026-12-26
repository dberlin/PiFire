"""Offline transport ablation, not a controller calibration or promotion decision.

Run with --corpus grill.db --train earlier.pifire --test later.pifire. Supply a
stable snapshot of the grill's trajectory DB. Training/test flags are repeatable.
Each origin starts from the last causal probe and a load history, not a fitted
initial state. Before the trace, assume steady firing at the first probe using
shipped parameters. Skip the first 100 s. The predicted firing schedule is the
trailing 100 s mean; a separate retrospective arm uses actual later delivery to
isolate plant error. Only the latter residuals on earlier cooks train the models.

Frame-mean fuel cannot resolve pulse timing, ignition, fan effects or actual
ambient. No disturbance estimator, probe lag correction or policy simulation.
Cuts are observed zero-delivery runs: peaks are limited to those windows, not
counterfactual stopping distances. Overlapping windows are not independent.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from zipfile import BadZipFile

import numpy as np
from scipy.optimize import least_squares
from scipy.special import gammainc

from common.mpc_learning import MPC_FORECAST_HORIZONS, MPC_OBSERVATION_FRAME_S
from tools.experiments.cook_inputs import CookTrace, _check_corpus
from tools.experiments.mpc_coast_comparison import _MAX_DUTY, _check_split, _isolated_environment, _load

type _Model = Literal["erlang8", "sharp", "inventory"]
_MODELS: tuple[_Model, ...] = ("erlang8", "sharp", "inventory")
_FRAME = MPC_OBSERVATION_FRAME_S
_HISTORY = MPC_FORECAST_HORIZONS[0].observation_frames
_LONGEST = MPC_FORECAST_HORIZONS[-1].observation_frames


@dataclass(frozen=True)
class _Series:
    trace: CookTrace
    load: np.ndarray
    seed: float
    cuts: list[tuple[int, int]]


def _series(trace: CookTrace) -> _Series:
    from controller.mpc_allocator import normalized_load_from_auger_duty
    from controller.mpc_config import DEFAULT_MPC_CONFIG
    from controller.mpc_model import steady_combustion_load

    if trace.sample_offsets_ms is not None and np.any(trace.sample_offsets_ms > 0):
        raise ValueError("transport study requires causal probe samples")
    dt = np.diff(trace.t_s)
    if not np.allclose(dt, _FRAME, rtol=0, atol=0.001):
        raise ValueError("transport study requires uninterrupted observation frames")
    load = np.array([normalized_load_from_auger_duty(x, u_max=_MAX_DUTY) for x in trace.auger_s / dt])
    seed = float(np.clip(steady_combustion_load(DEFAULT_MPC_CONFIG, trace.temp_c[0]), 0, 1))
    edges = np.flatnonzero(np.diff(np.r_[False, load == 0, False]))
    cuts = [(int(i), int(j)) for i, j in edges.reshape(-1, 2) if i >= _HISTORY]
    return _Series(trace, load, seed, cuts)


def _response(model: _Model, params: dict[str, float], frames: int) -> np.ndarray:
    """Exact frame means of the unit step: differences of its time integral."""
    t = np.arange(frames + 1) * _FRAME
    theta = params["theta"]
    if model == "erlang8":
        # Integral of the Erlang CDF, mean theta, eight equal serial lags.
        x = 8 * t / theta
        integral = t * gammainc(8, x) - theta * gammainc(9, x)
    else:
        integral = np.maximum(t - theta, 0.0)
        if model == "inventory":
            # Plug transport followed by burn_s * d(fire)/dt = delayed_q - fire.
            burn = params["burn_s"]
            integral += burn * np.expm1(-integral / burn)
    return np.diff(integral) / _FRAME


def _forecast(
    series: _Series, model: _Model, params: dict[str, float], *, causal: bool, horizon: int = _LONGEST
) -> np.ndarray:
    """One row per origin; column zero is the first future frame, NaN beyond the trace."""
    from controller.mpc_config import DEFAULT_MPC_CONFIG as cfg
    from controller.mpc_model import _rad_loss

    load = series.load
    n = len(load)
    step = _response(model, params, n)
    change = np.diff(load, prepend=series.seed)
    if causal:
        projected = np.lib.stride_tricks.sliding_window_view(load, _HISTORY).mean(axis=1)
        # Each projected schedule adds just one load step at its origin.
        forcing = projected[:-1] - load[_HISTORY - 1 : -1]
    else:
        forcing = series.seed + np.convolve(change, step)[:n]

    chamber = series.trace.temp_c[_HISTORY:-1]
    result = np.full((len(chamber), min(horizon, len(chamber))), np.nan)
    h, ambient, sigma = cfg["h_amb"], cfg["T_amb"], cfg["sigma"]
    for k in range(result.shape[1]):
        count = len(result) - k
        if causal:
            # Only steps strictly before each origin contribute to its history.
            past = np.convolve(change, step[k + 1 :])[_HISTORY - 1 : n - k - 1]
            heat = series.seed + past + step[k] * forcing[:count]
        else:
            heat = forcing[_HISTORY + k :]
        # Integrate the chamber's locally linearized loss over one frame with
        # mean delayed heat, re-linearizing radiation at each predicted probe.
        current = chamber[:count]
        slope = h + 4 * sigma * (current + 273.15) ** 3
        net = params["K_Q"] * heat - h * (current - ambient) - _rad_loss(current, ambient, sigma)
        chamber = current - net * np.expm1(-slope * _FRAME / params["C_c"]) / slope
        result[:count, k] = chamber
    return result


def _errors(series: _Series, prediction: np.ndarray) -> dict[int, np.ndarray]:
    return {
        h.seconds: prediction[: len(prediction) - h.observation_frames + 1, h.observation_frames - 1]
        - series.trace.temp_c[_HISTORY + h.observation_frames :]
        for h in MPC_FORECAST_HORIZONS
        if h.observation_frames <= prediction.shape[1]
    }


def _fit(training: list[_Series], model: _Model) -> dict:
    from controller.mpc_config import DEFAULT_MPC_CONFIG as cfg
    from controller.runtime.model_fitting import FIT_VALUE_BOUNDS

    if not any(np.ptp(s.load) > 0.1 for s in training):
        raise ValueError("insufficient auger excitation")
    bounds = dict(FIT_VALUE_BOUNDS)
    initial = {"C_c": cfg["C_c"], "K_Q": cfg["K_Q"], "theta": cfg["theta"]}
    if model == "inventory":
        bounds["burn_s"] = (5.0, 600.0)  # Same experimental envelope as cook_sim.fit_profile.
        initial["burn_s"] = 100.0
    lower, upper = np.array([bounds[key] for key in initial]).T
    counts: dict[str, int] = {}
    for series in training:
        key = series.trace.cook_id or series.trace.source
        rows = len(series.load) - _HISTORY
        counts[key] = counts.get(key, 0) + sum(max(0, rows + 1 - h.observation_frames) for h in MPC_FORECAST_HORIZONS)
    # Each physical cook gets equal weight, including a cook split across two archives.
    weights = [1 / math.sqrt(counts[s.trace.cook_id or s.trace.source] * len(counts)) for s in training]

    def parameters(x: np.ndarray) -> dict[str, float]:
        return dict(zip(initial, np.clip(np.exp(x), lower, upper).tolist(), strict=True))

    def residual(x: np.ndarray) -> np.ndarray:
        params = parameters(x)
        return np.concatenate(
            [
                error * weight
                for s, weight in zip(training, weights, strict=True)
                for error in _errors(s, _forecast(s, model, params, causal=False)).values()
            ]
        )

    fits = []
    for delay in (initial["theta"], 180.0, 360.0):
        start = {**initial, "theta": delay}
        fit = least_squares(residual, np.log(list(start.values())), bounds=(np.log(lower), np.log(upper)), max_nfev=100)
        if fit.success:
            fits.append(fit)
    if not fits:
        raise RuntimeError(f"{model}: no converged fit")
    best = min(fits, key=lambda fit: fit.cost)
    params = parameters(best.x)
    # Local sensitivity in log coordinates, not a confidence interval or the
    # production information gate. A weak vector can mix gain, lag and burn.
    _, singular, directions = np.linalg.svd(best.jac, full_matrices=False)
    return {
        "parameters": params,
        "bounds": bounds,
        "within_one_percent_of_bound": [
            key for key, value in params.items() if value <= bounds[key][0] * 1.01 or value >= bounds[key][1] * 0.99
        ],
        "training_rmse_f": 1.8 * math.sqrt(2 * best.cost),
        "singular_rms_c_per_log_unit": singular.tolist(),
        "weakest_log_direction": dict(zip(initial, directions[-1].tolist(), strict=True)),
    }


def _training(traces: list[CookTrace]) -> list[_Series]:
    if not traces or any(len(t.auger_s) < _HISTORY + _LONGEST for t in traces):
        raise ValueError("training requires a full history and 600 s forecast horizon per stretch")
    return [_series(t) for t in traces]


def fit_grey(training: list[CookTrace]) -> dict[str, float]:
    """Earlier-only eight-stage parameters for offline comparisons, never activation."""
    return _fit(_training(training), "erlang8")["parameters"]


def _coasts(series: _Series, prediction: np.ndarray) -> dict:
    long_cuts = []
    errors = []
    for i, j in series.cuts:
        observed = series.trace.temp_c[i : j + 1]
        forecast = np.r_[observed[0], prediction[i - _HISTORY, : j - i]]
        errors.append(1.8 * (forecast.max() - observed.max()))
        if j - i >= _HISTORY:
            long_cuts.append(
                {
                    "start_s": i * _FRAME,
                    "duration_s": (j - i) * _FRAME,
                    "observed_rise_f": 1.8 * (observed.max() - observed[0]),
                    "predicted_rise_f": 1.8 * (forecast.max() - observed[0]),
                    "observed_peak_s": int(observed.argmax()) * _FRAME,
                    "predicted_peak_s": int(forecast.argmax()) * _FRAME,
                }
            )
    return {
        "cuts": len(errors),
        "window_peak_mae_f": float(np.mean(np.abs(errors))) if errors else None,
        "long_cuts": long_cuts,
    }


def _score(series: _Series, model: _Model, params: dict[str, float]) -> dict:
    longest_cut = max((j - i for i, j in series.cuts), default=0)
    report = {}
    for causal, name in ((True, "trailing_mean"), (False, "recorded_delivery")):
        horizon = _LONGEST if causal else max(_LONGEST, longest_cut)
        prediction = _forecast(series, model, params, causal=causal, horizon=horizon)
        scores = {}
        errors = _errors(series, prediction)
        for spec in MPC_FORECAST_HORIZONS:
            if spec.seconds not in errors:
                break
            error = errors[spec.seconds]
            rmse = math.sqrt(float(np.mean(error**2)))
            scores[spec.seconds] = {
                "origins": len(error),
                "rmse_f": 1.8 * rmse,
                "bias_f": 1.8 * float(np.mean(error)),
                "over_rmse_limit": rmse > spec.maximum_rmse_c,
            }
        report[name] = scores
        if not causal:
            report["coast"] = _coasts(series, prediction)
    return report


def _compare(training: list[CookTrace], tests: list[CookTrace]) -> dict:
    from controller.mpc_config import DEFAULT_MPC_CONFIG as cfg

    _check_split(training, tests)
    train = _training(training)
    fits = {model: _fit(train, model) for model in _MODELS}
    nominal = {"C_c": cfg["C_c"], "K_Q": cfg["K_Q"], "theta": cfg["theta"]}
    rows = []
    for trace in tests:
        if len(trace.auger_s) < 2 * _HISTORY:
            raise ValueError("held-out stretch too short for history and a 100 s forecast")
        series = _series(trace)
        rows.append(
            {
                "source": trace.source,
                "cook_id": trace.cook_id,
                "nominal": _score(series, "erlang8", nominal),
                **{model: _score(series, model, fits[model]["parameters"]) for model in _MODELS},
            }
        )
    return {
        "scope": "Offline shadow only. Logged forcing is retrospective. No EKF, disturbance, fan or policy model.",
        "train_ids": sorted({t.cook_id for t in training if t.cook_id}),
        "nominal": nominal,
        "fixed": {"u_max": _MAX_DUTY, "h_amb": cfg["h_amb"], "T_amb": cfg["T_amb"], "sigma": cfg["sigma"]},
        "fits": fits,
        "rows": rows,
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--train", required=True, action="append", type=Path)
    parser.add_argument("--test", required=True, action="append", type=Path)
    parser.add_argument("--corpus", required=True, type=Path)
    args = parser.parse_args(argv)
    with _isolated_environment():
        try:
            _check_corpus(args.corpus, [*args.train, *args.test])
            report = _compare(_load(args.train), _load(args.test))
        except (OSError, BadZipFile, sqlite3.Error, ValueError, RuntimeError) as exc:
            parser.error(str(exc))
        print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
