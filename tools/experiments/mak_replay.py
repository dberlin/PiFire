"""Recalibrate the August MAK simulator on an explicitly selected grill's earlier Holds.

Run ``python -m tools.experiments.mak_replay --corpus grill.db --train A.pifire
--test B.pifire``. Supply a stable snapshot of the grill's own trajectory DB.
Repeat --train/--test to group multiple archives; never split one cook across roles.
The optional --controllers campaign compares policies, not field performance.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass
from itertools import pairwise
from pathlib import Path
from zipfile import BadZipFile

import numpy as np
from scipy.optimize import least_squares

from controller.grill_sim import MAKGrillSim
from tools.experiments.cook_inputs import CookTrace, _check_corpus
from tools.experiments.mpc_coast_comparison import (
    _check_split,
    _configs,
    _isolated_environment,
    _load,
    _MeteredPlant,
    _scenario,
    _trial,
)


@dataclass(frozen=True)
class MakCalibration:
    """Effective simulation parameters, never a controller model or an estimator seed."""

    dead_s: int
    capacity: float
    heat_per_unit: float
    burn_s: float
    startup_duty: float
    ambient_c: float

    def plant(self, trace: CookTrace, *, seed: int) -> MAKGrillSim:
        sim = MAKGrillSim(seed=seed, T0=trace.temp_c[0], H=self.heat_per_unit, deadtime=self.dead_s)
        sim.C_c = self.capacity
        sim.k_burn = 1.0 / self.burn_s
        sim.T_amb = trace.startup_c if trace.startup_c is not None else self.ambient_c
        # Startup probe is only an ambient proxy. Without it use a warm equilibrium
        # prior, not the test's first fuel/fan command or a fitted future slope.
        fan = 0.65
        if trace.startup_c is None:
            loss = sim.h_amb0 * (0.8 + 0.5 * fan) * (sim.T_c - sim.T_amb)
            loss += sim.sigma * ((sim.T_c + 273.15) ** 4 - (sim.T_amb + 273.15) ** 4)
            duty = min(1.0, max(0.0, loss / sim.H))
        else:
            duty = self.startup_duty
        sim.transit.clear()
        sim.transit.extend([duty] * self.dead_s)
        # GrillSim adds the incoming second of pellets before computing burn.
        sim.fuel = duty * (1 / (sim.k_burn * (0.5 + 0.6 * fan)) - 1)
        sim.T_f += sim.H * duty / (sim.h_fc0 * (0.6 + 0.7 * fan))
        return sim


def _validate(trace: CookTrace) -> None:
    if not np.all((trace.fan >= 0.0) & (trace.fan <= 1.0)):
        raise ValueError(f"{trace.source}: missing or invalid fan feedback")
    _scenario(trace)  # Same fixed complete frames and known targets as the policy experiment.


def _replay(profile: MakCalibration | None, trace: CookTrace, *, seed: int) -> np.ndarray:
    """One initial condition, measured per-frame mean inputs, no temperature resets."""
    sim = profile.plant(trace, seed=seed) if profile else MAKGrillSim(seed=seed, T0=trace.temp_c[0])
    predicted = np.empty(len(trace.auger_s))
    for i, (seconds, fan, dt) in enumerate(zip(trace.auger_s, trace.fan, np.diff(trace.t_s), strict=True)):
        duty, pwm = float(seconds / dt), float(fan)
        for _ in range(int(dt)):
            sim.step(duty, pwm)
        predicted[i] = sim.measured()
    return predicted


def fit_mak(training: list[CookTrace]) -> MakCalibration:
    """Estimate only fuel gain, thermal mass, burn time, transport and a startup prior.

    Keep the original MAK fan/air curves: PWM and feed are coupled, so the
    individual fan effects are not independently identified by these ramps.
    """
    durations: dict[str, float] = {}
    for trace in training:
        _validate(trace)
        key = trace.cook_id or trace.source
        durations[key] = durations.get(key, 0.0) + trace.duration_s
    if not any(np.ptp(t.auger_s / np.diff(t.t_s)) > 0.1 for t in training):
        raise ValueError("insufficient auger excitation")
    startup = [t.startup_c for t in training if t.startup_c is not None]
    if not startup:
        raise ValueError("no cold startup to estimate the initial fire")
    ambient = float(np.median(startup))
    weights = [np.sqrt(1800 / durations[t.cook_id or t.source]) for t in training]

    def calibration(x, delay):
        capacity, heat, burn, startup_duty = map(float, x)
        return MakCalibration(delay, capacity, heat, burn, startup_duty, ambient)

    def residual(x, delay):
        profile = calibration(x, delay)
        errors = []
        for trace, weight in zip(training, weights, strict=True):
            error = _replay(profile, trace, seed=0) - trace.temp_c[1:]
            # Include 100 s changes as well as the absolute level; otherwise a
            # long, nearly flat Hold can hide systematic braking error.
            errors.extend((weight * error, weight * (error[5:] - error[:-5])))
        return np.concatenate(errors)

    # Transport is a discrete FIFO. Never differentiate a rounded delay.
    fits = []
    for delay in (20, 60, 100):
        fit = least_squares(
            residual,
            [1600, 480, 100, 0.5],
            args=(delay,),
            bounds=([300, 100, 5, 0], [6000, 2000, 500, 1]),
            x_scale="jac",
            loss="soft_l1",
            f_scale=5,
            ftol=1e-5,
            max_nfev=30,
        )
        if fit.success:
            fits.append((fit.cost, calibration(fit.x, delay)))
    if not fits:
        raise RuntimeError("MAK calibration did not converge")
    return min(fits, key=lambda pair: pair[0])[1]


def _score(predicted: np.ndarray, trace: CookTrace) -> dict:
    observed = trace.temp_c[1:]
    error = 1.8 * (predicted - observed)
    boundaries = np.r_[0, np.flatnonzero(np.diff(trace.target_c)) + 1, len(observed)]
    phases = []
    for start, end in pairwise(boundaries):
        phases.append(
            {
                "start_s": float(trace.t_s[start]),
                "target_f": float(trace.target_c[start] * 1.8 + 32),
                "rmse_f": float(np.sqrt(np.mean(error[start:end] ** 2))),
                "final_error_f": float(error[end - 1]),
            }
        )
    return {
        "phases": phases,
        "rmse_f": float(np.sqrt(np.mean(error**2))),
        "bias_f": float(error.mean()),
        "observed_peak_f": float(observed.max() * 1.8 + 32),
        "predicted_peak_f": float(predicted.max() * 1.8 + 32),
        "peak_time_error_s": float(trace.t_s[1:][predicted.argmax()] - trace.t_s[1:][observed.argmax()]),
        "tail_mae_f": float(np.abs(error[trace.t_s[1:] > trace.duration_s - 600]).mean()),
    }


def _policy_cases(grey: dict[str, float]):
    default, refit = _configs({}), _configs(grey)
    for policy in ("stock", "integrated"):
        yield "default", policy, default
        yield "offline_fit", policy, refit
    yield "hybrid", "trimmed_hybrid", default


def _policies(profile: MakCalibration, trace: CookTrace, grey: dict[str, float], seed: int) -> list[dict]:
    scenario = _scenario(trace)
    rows = []
    for model, policy, configs in _policy_cases(grey):
        plant = _MeteredPlant(profile.plant(trace, seed=seed), scenario.duration_s, {})
        for phase in _trial(policy, scenario, plant, configs, 0.3):
            rows.append({"model": model, **phase})
    return rows


def _digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", required=True, type=Path)
    parser.add_argument("--train", required=True, action="append", type=Path)
    parser.add_argument("--test", required=True, action="append", type=Path)
    parser.add_argument("--controllers", action="store_true")
    parser.add_argument("--seed", action="append", type=int)
    args = parser.parse_args()
    with _isolated_environment():
        from tools.experiments.cook_sim import fit_profile, replay

        try:
            paths = [*args.train, *args.test]
            _check_corpus(args.corpus, paths)
            training, tests = _load(args.train), _load(args.test)
            _check_split(training, tests)
            for trace in tests:
                _validate(trace)
            recent = fit_mak(training)
            previous = fit_profile(training)
            report = {
                "inputs": [
                    {"role": "train" if path in args.train else "test", "name": path.name, "sha256": _digest(path)}
                    for path in paths
                ],
                "train_cooks": sorted({t.cook_id for t in training if t.cook_id}),
                "test_cooks": sorted({t.cook_id for t in tests if t.cook_id}),
                "recent_mak": asdict(recent),
                "previous_cook_model": asdict(previous),
                "rows": [],
            }
            grey = None
            if args.controllers:
                from tools.experiments.mpc_transport_study import fit_grey

                grey = fit_grey(training)
                report["offline_mpc"] = grey
            for index, trace in enumerate(tests):
                prior = _score(replay(previous, trace)[1:], trace)
                for seed in args.seed or [1]:
                    row = {
                        "source": trace.source,
                        "cook_id": trace.cook_id,
                        "trace_index": index,
                        "seed": seed,
                        "august_mak": _score(_replay(None, trace, seed=seed), trace),
                        "recent_mak": _score(_replay(recent, trace, seed=seed), trace),
                        "previous_cook_model": prior,
                    }
                    if grey is not None:
                        row["policies"] = _policies(recent, trace, grey, seed)
                    report["rows"].append(row)
        except (OSError, BadZipFile, sqlite3.Error, ValueError, RuntimeError) as exc:
            parser.error(str(exc))
        print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
