"""Fit one installation's independent Hold plant, then score unseen cooks.

Run ``python -m tools.experiments.cook_sim --same-grill --train A.pifire
B.pifire --validate C.pifire --profile /tmp/grill.json``. For single-grill
archives of unknown provenance use ``--train A.pifire --prefix 0.65``
individually: the last 35% tests extrapolation, not a new cold start.
Inputs are *delivered* auger seconds, not controller demand. A frame total
identifies its mean rate, not the positions of individual pulses. Closed-loop
runs instead drive this same plant with each actual on/off transition.
"""

from __future__ import annotations

import argparse
import json
import math
import re
from collections import deque
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from scipy.optimize import least_squares

if TYPE_CHECKING:
    from tools.experiments.cook_inputs import CookTrace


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


class CookGrillSim:
    """Fuel in transit → burning fuel → chamber/probe, independent of the MPC model.

    Integrate both first-order reservoirs exactly between input changes. The
    initial load is the fitted effective pre-Hold fire, not reconstructed
    pulse evidence. Opening the lid adds an uncalibrated air-exchange loss.
    """

    def __init__(self, profile: CookProfile, *, T0: float, seed: int = 0):
        del seed  # Deterministic: do not confuse sensor noise with model error.
        self.profile = profile
        self.T_amb = profile.ambient_c
        self.T_c = float(T0)
        self.t = 0.0
        self._load = self._burn = profile.initial_load
        self._arrivals: deque[tuple[float, float]] = deque()

    @property
    def true_Tc(self):
        return self.T_c

    def measured(self):
        return self.T_c

    def _integrate(self, until, loss):
        dt = until - self.t
        if dt <= 0:
            return
        p = self.profile
        rate = 1.0 / p.burn_s
        cool = math.exp(-loss * dt)
        burn = math.exp(-rate * dt)
        tail = (cool - burn) / (rate - loss) if abs(rate - loss) > 1e-10 else dt * cool
        heat = self._load * (1 - cool) / loss + (self._burn - self._load) * tail
        self.T_c = self.T_amb + (self.T_c - self.T_amb) * cool + p.heat_c_s * heat
        self._burn = self._load + (self._burn - self._load) * burn
        self.t = until

    def _advance(self, until, duty, fan, lid_open=False):
        p = self.profile
        loss = (1 + p.fan_loss * (fan - 0.65)) / p.cool_s if p.fan_loss else 1 / p.cool_s
        if lid_open:
            loss += 1 / 180
        previous = self._arrivals[-1][1] if self._arrivals else self._load
        if duty != previous:
            self._arrivals.append((self.t + p.dead_s, duty))
        while self._arrivals and self._arrivals[0][0] <= until:
            arrival, load = self._arrivals.popleft()
            self._integrate(arrival, loss)
            self._load = load
        self._integrate(until, loss)
        return self.T_c

    def step(self, auger_on, fan_frac, lid_open=False):
        return self._advance(self.t + 1, float(auger_on), float(fan_frac), lid_open)


def replay(profile: CookProfile, trace: CookTrace) -> np.ndarray:
    """Free run from just the first reading; no resets to future probe data."""
    if profile.fan_loss and not np.isfinite(trace.fan).all():
        raise ValueError("measured fan required for a fan-dependent profile")
    if trace.startup_c is not None:
        profile = replace(profile, ambient_c=trace.startup_c)
    plant = CookGrillSim(profile, T0=trace.temp_c[0])
    temperatures = np.empty_like(trace.t_s, dtype=float)
    temperatures[0] = plant.measured()
    for i, (t, seconds, fan) in enumerate(zip(trace.t_s[1:], trace.auger_s, trace.fan, strict=True), 1):
        duty = float(seconds) / (float(t) - plant.t)
        temperatures[i] = plant._advance(float(t), duty, float(fan))
    return temperatures


def fit_profile(traces: list[CookTrace]) -> CookProfile:
    """One global fit per explicitly selected grill, with equal weight per cook.

    Startup pit temperature proxies ambient when available. Without measured
    air or variation, fit aggregate cooling, not an unobserved fan effect.
    """
    if not traces or not any(np.ptp(t.auger_s / np.diff(t.t_s)) > 0.1 for t in traces):
        raise ValueError("insufficient auger excitation to identify a grill")
    if sum(len(t.auger_s) for t in traces) < 30:
        raise ValueError("insufficient delivery history")
    ambient = [t.startup_c for t in traces if t.startup_c is not None]
    ambient_c = float(np.median(ambient)) if ambient else 20.0
    has_fan = all(np.isfinite(t.fan).all() for t in traces) and any(np.ptp(t.fan) > 0.1 for t in traces)
    durations: dict[str, float] = {}
    for t in traces:
        key = t.cook_id or t.source
        durations[key] = durations.get(key, 0.0) + t.duration_s
    weights = [np.sqrt(np.diff(t.t_s) * 100 / durations[t.cook_id or t.source]) for t in traces]

    def profile(x):
        dead, burn, heat, cool, initial = map(float, x[:5])
        return CookProfile(dead, burn, heat, cool, initial, ambient_c, float(x[5]) if has_fan else 0.0)

    def residual(x):
        model = profile(x)
        return np.concatenate([(replay(model, t)[1:] - t.temp_c[1:]) * w for t, w in zip(traces, weights, strict=True)])

    n = 6 if has_fan else 5
    lower = [0, 5, 0.01, 200, 0, 0][:n]
    upper = [600, 600, 3, 15000, 1, 1][:n]
    # Distinct initial delays avoid picking the wrong pulse train alignment.
    fits = [
        least_squares(
            residual,
            [delay, 100, 0.25, 2200, 0.25, 0.2][:n],
            bounds=(lower, upper),
            x_scale="jac",
            loss="soft_l1",
            f_scale=5,
            max_nfev=150,
        )
        for delay in (25, 180, 360)
    ]
    converged = [r for r in fits if r.success]
    if not converged:
        raise RuntimeError("thermal identification did not converge")
    return profile(min(converged, key=lambda r: r.cost).x)


def split_prefix(trace: CookTrace, frames: int) -> CookTrace:
    if not 0 < frames < len(trace.auger_s):
        raise ValueError("split requires both training and unseen frames")
    # Nearest physical readings may lag a boundary. Never train with any
    # probe reading sampled after the declared cutoff.
    offsets = trace.sample_offsets_ms
    if offsets is not None:
        cutoff = trace.t_s[frames]
        while frames and trace.t_s[frames] + offsets[frames] / 1000 > cutoff:
            frames -= 1
        if not frames:
            raise ValueError("no causal training endpoint")
    return replace(
        trace,
        t_s=trace.t_s[: frames + 1],
        temp_c=trace.temp_c[: frames + 1],
        sample_offsets_ms=None if offsets is None else offsets[: frames + 1],
        auger_s=trace.auger_s[:frames],
        fan=trace.fan[:frames],
        target_c=trace.target_c[:frames],
    )


def score_replay(profile: CookProfile, trace: CookTrace, *, after: int = 0) -> dict:
    # Even for a temporal holdout, carry the simulated fire and chamber from
    # the beginning. The measured split temperature cannot seed the test.
    predicted = replay(profile, trace)[after + 1 :]
    actual = trace.temp_c[after + 1 :]
    times = trace.t_s[after + 1 :]
    err_f = (predicted - actual) * 1.8
    dt = np.diff(trace.t_s[after:])
    return {
        "source": trace.source,
        "frames": len(dt),
        "rmse_f": float(np.sqrt(np.average(err_f**2, weights=dt))),
        "peak_actual_f": float(actual.max() * 1.8 + 32),
        "peak_sim_f": float(predicted.max() * 1.8 + 32),
        "peak_error_f": float((predicted.max() - actual.max()) * 1.8),
        "peak_time_error_s": float(times[predicted.argmax()] - times[actual.argmax()]),
        "tail_mae_f": float(np.mean(np.abs(err_f[times > trace.duration_s - 600]))),
    }


def main():
    from tools.experiments.cook_inputs import load_cook

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--train", type=Path, nargs="+", required=True)
    validation = parser.add_mutually_exclusive_group(required=True)
    validation.add_argument("--validate", type=Path, nargs="+")
    validation.add_argument("--prefix", type=float, help="fraction of a single continuous cook to train on")
    parser.add_argument("--same-grill", action="store_true", help="confirm every file came from one grill")
    parser.add_argument("--profile", type=Path)
    args = parser.parse_args()
    paths = [*args.train, *(args.validate or [])]
    if len(paths) > 1 and not args.same_grill:
        parser.error("confirm --same-grill or use --prefix on each archive separately")
    seen = set()
    by_path = {}
    for path in paths:
        traces = load_cook(path)
        if not traces:
            parser.error(f"no usable Hold data: {path.name}")
        keys: set[str | tuple[int, int]] = {str(path.resolve()), *(t.cook_id for t in traces if t.cook_id)}
        if traces[0].cook_window_ms is not None:
            keys.add(traces[0].cook_window_ms)
        # A sanitized export can have a different local cook identifier.
        if stamp := re.match(r"\d{4}-\d{2}-\d{2}--\d{4}(?=-CookFile|\.)", path.name):
            keys.add(stamp.group())
        if seen & keys:
            parser.error("duplicate cook or training/validation overlap")
        seen.update(keys)
        by_path[path] = traces
    training = [t for path in args.train for t in by_path[path]]
    if args.prefix is not None:
        if len(training) != 1 or not 0 < args.prefix < 1:
            parser.error("--prefix requires a single continuous trace and a fraction between zero and one")
        trace = training[0]
        split = int(len(trace.auger_s) * args.prefix)
        profile = fit_profile([split_prefix(trace, split)])
        scores = [score_replay(profile, trace, after=split)]
    else:
        profile = fit_profile(training)
        scores = [score_replay(profile, t) for path in args.validate for t in by_path[path]]
    if args.profile:
        with args.profile.open("x") as output:
            json.dump(asdict(profile), output, indent=2, allow_nan=False)
            output.write("\n")
    print(json.dumps({"profile": asdict(profile), "validation": scores}, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
