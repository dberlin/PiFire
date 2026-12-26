"""Compare stock MPC, coast-aware MPC and trimmed Hybrid on one grill's held-out Holds.

Run .venv/bin/python -m tools.experiments.mpc_coast_comparison --train A.pifire
--train B.pifire --test C.pifire --test D.pifire [--overrides '{"theta":50}'].
Use only earlier same-grill model parameters. The fitted profile belongs to the
plant, not the controllers. Free runs use only the initial probe and setpoint
schedule. Matched runs add the same retrospective frame residuals to all three
plants; they are a disturbance sensitivity check, not out-of-sample forecasts.
Both MPCs receive completed 20-second frames by default; --interval-feedback
reproduces the earlier solve-interval comparison.
Arrival times are seconds from each plateau's start, within ±5 F. Sustained
arrival requires five continuous minutes in band; settling additionally
requires staying there through the end.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from zipfile import BadZipFile

import numpy as np

from tools.experiments.cook_inputs import CookTrace, load_cook

if TYPE_CHECKING:
    from controller.grill_sim import MAKGrillSim
    from controller.hybrid_control import CookProfile
    from controller.mpc import Controller
    from tools.experiments.controller_matrix import Scenario
    from tools.experiments.cook_sim import CookGrillSim

_FAN = {"enable_fan_input": True, "fan_min_pct": 40.0, "fan_max_pct": 100.0}
_MAX_DUTY = 0.9


def _configs(overrides: object) -> dict:
    from controller.mpc_config import MODEL_PARAMETER_KEYS, normalize_config

    if not isinstance(overrides, dict) or overrides.keys() - MODEL_PARAMETER_KEYS - _FAN.keys() - {
        "fit_forecast_mse_c2"
    }:
        raise ValueError("--overrides must be a JSON object containing only MPC model and fan fields")
    mpc = normalize_config({**_FAN, **overrides, "enable_identification": False, "enable_online_adaptation": False})
    if mpc["n_delay"] != 8 or any(mpc[key] != value for key, value in _FAN.items()):
        raise ValueError("comparison requires eight delays and enabled 40–100% PWM")
    return {"mpc": mpc, "adaptive_hybrid": {**_FAN, "plateau_trim": True}, "cycle": {"u_max": _MAX_DUTY}}


def _load(paths: list[Path]) -> list[CookTrace]:
    if len({path.resolve() for path in paths}) != len(paths):
        raise ValueError("duplicate cook path")
    traces = []
    for path in paths:
        cook = load_cook(path, causal=True)
        if not cook:
            raise ValueError(f"no usable causal Hold data: {path.name}")
        traces.extend(cook)
    return traces


def _check_split(training: list[CookTrace], tests: list[CookTrace]) -> None:
    train_ids = {t.cook_id for t in training}
    test_ids = {t.cook_id for t in tests}
    if not all(train_ids | test_ids) or train_ids & test_ids:
        raise ValueError("durable cook identity missing or shared between training and test")
    # A sanitized archive may use a different ID for the same dated cook.
    stamp = re.compile(r"\d{4}-\d{2}-\d{2}--\d{4}(?=-CookFile|\.)")
    train_stamps = {m.group() for t in training if (m := stamp.match(t.source))}
    if any((m := stamp.match(t.source)) and m.group() in train_stamps for t in tests):
        raise ValueError("training and test archives share a cook timestamp")

    def window(trace: CookTrace) -> tuple[int, int]:
        if trace.cook_window_ms is None:
            raise ValueError(f"{trace.source}: missing cook window; cannot establish train/test chronology")
        return trace.cook_window_ms

    if max(window(t)[1] for t in training) >= min(window(t)[0] for t in tests):
        raise ValueError("training cooks must be earlier than all held-out cooks")


def _scenario(trace: CookTrace) -> Scenario:
    from common.mpc_learning import MPC_OBSERVATION_FRAME_S
    from tools.experiments.controller_matrix import Scenario

    if not np.all(np.diff(trace.t_s) == MPC_OBSERVATION_FRAME_S) or not np.isfinite(trace.target_c).all():
        raise ValueError(f"{trace.source}: need complete observation frames and known Hold setpoints")
    setpoints = [
        (int(trace.t_s[i]), round(float(target) * 1.8 + 32, 4))
        for i, target in enumerate(trace.target_c)
        if i == 0 or target != trace.target_c[i - 1]
    ]
    return Scenario("hold", int(trace.duration_s), setpoints)


def _disturbances(profile: CookProfile, trace: CookTrace) -> dict[int, float]:
    """Estimate additive shocks once, not a correction toward the probe during control."""
    from tools.experiments.cook_sim import CookGrillSim

    if profile.fan_loss and not np.isfinite(trace.fan).all():
        raise ValueError(f"{trace.source}: measured fan required for a fan-dependent plant")
    reference = CookGrillSim(profile, T0=trace.temp_c[0])
    offsets = {}
    for i, end in enumerate(trace.t_s[1:]):
        duty = trace.auger_s[i] / (end - reference.t)
        predicted = reference._advance(end, duty, trace.fan[i])
        offsets[int(end)] = trace.temp_c[i + 1] - predicted
        reference.T_c = trace.temp_c[i + 1]
    return offsets


class _MeteredPlant:
    def __init__(self, sim: CookGrillSim | MAKGrillSim, duration_s: int, offsets: dict[int, float]):
        self.sim = sim
        self.offsets = offsets
        self.fans = np.empty(duration_s)

    def measured(self) -> float:
        return self.sim.measured()

    def step(self, auger_on: float, fan_frac: float, lid_open: bool = False) -> None:
        if not 0.4 <= fan_frac <= 1.0:
            raise RuntimeError(f"fan outside 40–100% PWM at {self.sim.t}s")
        self.fans[int(self.sim.t)] = fan_frac
        self.sim.step(auger_on, fan_frac, lid_open)
        self.sim.T_c += self.offsets.get(int(self.sim.t), 0.0)


class _Plant(_MeteredPlant):
    def __init__(self, profile: CookProfile, trace: CookTrace, offsets: dict[int, float]):
        from tools.experiments.cook_sim import CookGrillSim

        super().__init__(CookGrillSim(profile, T0=trace.temp_c[0]), int(trace.duration_s), offsets)


def _metrics(errors: np.ndarray, pulses: np.ndarray, fans: np.ndarray, rate: float) -> dict:
    magnitude = np.abs(errors)
    inside = magnitude <= 5.0
    # Boolean transitions give half-open intervals, including runs that touch
    # either end of this plateau. A later excursion can invalidate settling.
    runs = np.flatnonzero(np.diff(inside, prepend=False, append=False)).reshape(-1, 2)
    sustained = runs[runs[:, 1] - runs[:, 0] >= 300]
    fuel_s = float(pulses.sum())
    arrival = int(runs[0, 0]) if runs.size else None
    recovery = deficit = undershoot = None
    if arrival is not None:
        after = errors[arrival:]
        trough = int(after.argmin())
        undershoot = max(0.0, -float(after[trough]))
        # Time back into band from the worst post-arrival dip. Integrate
        # only degrees below the lower edge, not the initial cold start.
        recovered = np.flatnonzero(inside[arrival + trough :])
        recovery = int(recovered[0]) if recovered.size else None
        deficit = float(np.maximum(-after - 5, 0).sum())
    return {
        "cold_recovery_s": recovery,
        "cold_deficit_f_s": deficit,
        "duration_s": len(errors),
        "bias_f": float(errors.mean()),
        "mae_f": float(magnitude.mean()),
        "overshoot_f": max(0.0, float(errors.max())),
        "undershoot_f": max(0.0, -float(errors.min())),
        "within_5f_pct": float(inside.mean() * 100),
        "first_in_band_s": arrival,
        "post_entry_within_5f_pct": float(inside[arrival:].mean() * 100) if arrival is not None else None,
        "post_entry_undershoot_f": undershoot,
        "first_sustained_s": int(sustained[0, 0]) if sustained.size else None,
        "settled_s": int(sustained[-1, 0]) if sustained.size and sustained[-1, 1] == len(errors) else None,
        "tail_600s_bias_f": float(errors[-600:].mean()),
        "tail_600s_within_5f_pct": float(inside[-600:].mean() * 100),
        "auger_on_time_s": fuel_s,
        "pellet_proxy_g": fuel_s * rate,
        "mean_pwm_pct": float(fans.mean() * 100),
    }


class _FailedSolve(RuntimeError):
    """A failed native solve invalidates this entire policy run."""


def _trial(
    policy: str,
    scenario: Scenario,
    plant: _MeteredPlant,
    configs: dict,
    rate: float,
    *,
    interval_feedback: bool = False,
) -> list[dict]:
    from common.control_trace import MpcFailureState
    from tools.experiments.controller_matrix import run_scenario

    controller = "adaptive_hybrid" if policy == "trimmed_hybrid" else "mpc"
    phases = []
    mpc: Controller

    def setup(core):
        nonlocal mpc
        resources.callback(core.close)
        if controller == "mpc":
            mpc = core
            if policy == "stock":
                mpc.active_control_pair.core.retire_coast()

    def require_success(request: float) -> float:
        # Check every update before the scheduler sees it, including transient
        # failures that would have recovered by the end of the plateau.
        diagnostics = mpc.trace_diagnostics()
        if diagnostics is None or diagnostics.failure_state is not MpcFailureState.SUCCESS:
            failure = diagnostics.failure_state.value if diagnostics else "no-diagnostics"
            raise _FailedSolve(
                f"{policy}: native policy failed at {plant.sim.t}s ({failure}); refusing fallback scores"
            )
        # The matrix drives the core directly, bypassing the runner's miss counter.
        duration = diagnostics.solve_duration_seconds
        if not 0.0 <= duration <= mpc.get_control_period():
            raise RuntimeError(f"{policy}: solve deadline not met at {plant.sim.t}s (duration {duration}s)")
        return request

    def summarize(row, errors, pulses):
        if row["deadline_misses"] or row["stale_result_episodes"]:
            raise RuntimeError(f"{policy}: missed deadline or stale policy result")
        for i, (start, target) in enumerate(scenario.setpoints):
            # Matrix samples precede the plant step. At a target change, the
            # closing probe is already expressed relative to the next target.
            if i + 1 < len(scenario.setpoints):
                end, next_target = scenario.setpoints[i + 1]
                final_f = float(errors[end] + next_target)
            else:
                end = scenario.duration_s
                final_f = float(plant.measured() * 1.8 + 32)
            span = slice(start, end)
            phases.append(
                {
                    "policy": policy,
                    "start_s": start,
                    "target_f": target,
                    "start_f": float(errors[start] + target),
                    "final_f": final_f,
                    **_metrics(errors[span], pulses[span], plant.fans[span], rate),
                }
            )

    with ExitStack() as resources:
        run_scenario(
            controller,
            scenario,
            seed=1,
            plant=plant,
            config=configs[controller],
            cycle_config=configs["cycle"],
            core_setup=setup,
            output_transform=require_success if controller == "mpc" else None,
            mpc_frame_feedback=controller == "mpc" and not interval_feedback,
            summarize=summarize,
        )
    return phases


def _compare(
    training: list[CookTrace], tests: list[CookTrace], configs: dict, rate: float, *, interval_feedback: bool = False
) -> dict:
    from tools.experiments.cook_sim import fit_profile

    _check_split(training, tests)
    profile = fit_profile(training)
    rows = []
    for index, trace in enumerate(tests):
        scenario = _scenario(trace)
        for environment, offsets in (("free", {}), ("matched", _disturbances(profile, trace))):
            for policy in ("stock", "integrated", "trimmed_hybrid"):
                plant = _Plant(profile, trace, offsets)
                for phase in _trial(policy, scenario, plant, configs, rate, interval_feedback=interval_feedback):
                    rows.append(
                        {
                            "source": trace.source,
                            "cook_id": trace.cook_id,
                            "trace_index": index,
                            "environment": environment,
                            **phase,
                        }
                    )
    return {
        "train_ids": sorted({t.cook_id for t in training if t.cook_id}),
        "profile": asdict(profile),
        "configs": configs,
        "auger_rate_g_s": rate,
        "mpc_feedback": "interval" if interval_feedback else "frame",
        "rows": rows,
    }


@contextmanager
def _isolated_environment():
    with TemporaryDirectory(prefix="pifire-coast-") as scratch, ExitStack() as cleanup:
        # Isolate paths before importing any controller or persistence modules.
        for key, value in (("PIFIRE_DB_PATH", str(Path(scratch) / "pifire.db")), ("PIFIRE_LOG_DIR", scratch)):
            if key in os.environ:
                cleanup.callback(os.environ.__setitem__, key, os.environ[key])
            else:
                cleanup.callback(os.environ.pop, key)
            os.environ[key] = value
        yield


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--train", required=True, action="append", type=Path, help="earlier cook on this grill")
    parser.add_argument("--test", required=True, action="append", type=Path, help="held-out cook on this grill")
    parser.add_argument("--overrides", type=json.loads, default={}, help="prior MPC model parameters as JSON")
    parser.add_argument("--auger-rate", type=float, default=0.3, help="grams per auger-on second")
    parser.add_argument("--interval-feedback", action="store_true", help="use the older 5-second MPC interval feedback")
    args = parser.parse_args(argv)
    if not math.isfinite(args.auger_rate) or args.auger_rate <= 0:
        parser.error("--auger-rate must be finite and positive")
    with _isolated_environment():
        try:
            configs = _configs(args.overrides)
            report = _compare(
                _load(args.train), _load(args.test), configs, args.auger_rate, interval_feedback=args.interval_feedback
            )
        except (OSError, BadZipFile, ValueError, TypeError, RuntimeError) as exc:
            parser.error(str(exc))
        print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
