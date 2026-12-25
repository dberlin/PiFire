"""Decompose forecast errors on an uninterrupted recorded delivery trace.

Report Fahrenheit RMSE for the same shadow model with the legacy observation
clock, corrected clock, and causal trailing load. The retrospective column
alone uses subsequent measured fuel, to diagnose the constant-input assumption.
No result is admission evidence. No model is fitted here; pass parameters from
an earlier cook on the same grill via --config, never the validation cook.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from common.mpc_learning import MPC_FORECAST_HORIZONS, MPC_OBSERVATION_FRAME_S, MPC_PREDICTION_STEP_S
from controller.grey_box import GreyBoxPredictionAdapter
from controller.mpc_config import DEFAULT_MPC_CONFIG
from controller.mpc_core import MpcCore
from tools.experiments.cook_inputs import CookTrace, load_cook


def delivered_steps(loads: np.ndarray) -> np.ndarray:
    """Integrate frame-mean heat into complete prediction steps only."""
    frame_edges = np.arange(len(loads) + 1) * MPC_OBSERVATION_FRAME_S
    steps = np.arange(0, frame_edges[-1] + 1, MPC_PREDICTION_STEP_S)
    energy = np.r_[0.0, np.cumsum(loads) * MPC_OBSERVATION_FRAME_S]
    return np.clip(np.diff(np.interp(steps, frame_edges, energy)) / MPC_PREDICTION_STEP_S, 0.0, 1.0)


def audit(trace: CookTrace, overrides: dict, *, max_duty: float) -> dict[int, dict]:
    if not 0 < max_duty <= 1:
        raise ValueError("max_duty must be in (0, 1]")
    if not np.allclose(np.diff(trace.t_s), MPC_OBSERVATION_FRAME_S, rtol=0, atol=0.001):
        raise ValueError("comparison requires uninterrupted observation frames")
    if trace.sample_offsets_ms is not None and np.any(trace.sample_offsets_ms > 0):
        raise ValueError("forecast origins require causal chamber samples")
    config = {**DEFAULT_MPC_CONFIG, **overrides}
    legacy = MpcCore.build_estimator(config, config["n_delay"])
    corrected = MpcCore.build_estimator({**config, "control_period": MPC_OBSERVATION_FRAME_S}, config["n_delay"])
    loads = np.minimum(1.0, trace.auger_s / np.diff(trace.t_s) / max_duty)
    shortest, longest = MPC_FORECAST_HORIZONS[0], MPC_FORECAST_HORIZONS[-1]
    errors = {h.seconds: [] for h in MPC_FORECAST_HORIZONS}
    for end in range(1, len(loads) - shortest.observation_frames + 1):
        # Freeze the origin before looking at any later observation or fuel.
        load = loads[end - 1]
        for estimator in (legacy, corrected):
            estimator.update(load, trace.temp_c[end])
        old = GreyBoxPredictionAdapter.from_estimator(legacy, config=config)
        new = GreyBoxPredictionAdapter.from_estimator(corrected, config=config)
        projected = loads[max(0, end - shortest.observation_frames) : end].mean()
        n = min(longest.observation_frames, len(loads) - end)
        steps = n * MPC_OBSERVATION_FRAME_S // MPC_PREDICTION_STEP_S
        ambient = np.full(steps, config["T_amb"])
        constant = np.full(steps, load)
        predictions = np.array(
            [
                old.forecast(constant, ambient),
                new.forecast(constant, ambient),
                new.forecast(np.full(steps, projected), ambient),
                new.forecast(delivered_steps(loads[end : end + n]), ambient),
            ]
        )
        for horizon in MPC_FORECAST_HORIZONS:
            if horizon.observation_frames > n:
                break
            measured = trace.temp_c[end + horizon.observation_frames]
            errors[horizon.seconds].append(predictions[:, horizon.prediction_steps - 1] - measured)
    names = ("legacy", "clock_only", "causal_mean", "retrospective")
    report = {}
    for seconds, values in errors.items():
        if values:
            rmse = np.sqrt(np.mean(np.square(values), axis=0)) * 1.8
            report[seconds] = {"samples": len(values), **dict(zip(names, rmse.tolist(), strict=True))}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cook", type=Path)
    parser.add_argument("--max-duty", required=True, type=float, help="actual auger duty ceiling, e.g. 0.9")
    parser.add_argument("--config", type=json.loads, default={}, help="MPC settings as a JSON object")
    args = parser.parse_args()
    if not isinstance(args.config, dict):
        parser.error("--config must be a JSON object")
    reports = [audit(t, args.config, max_duty=args.max_duty) for t in load_cook(args.cook, causal=True)]
    if not any(reports):
        parser.error("no contiguous, scoreable forecast windows")
    print(json.dumps(reports, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
