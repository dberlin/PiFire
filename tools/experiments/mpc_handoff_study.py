"""Diagnose a single-target Hold on the coast comparison's free and matched plants.

Run .venv/bin/python -m tools.experiments.mpc_handoff_study --train A.pifire
--test B.pifire --corpus grill.db [--at 1050 --at 1085 --fan-pct 40]. Supply
a stable snapshot of the grill's trajectory DB. To compare a historical governor without changing the
checkout, export just controller/mpc_coast.py into an otherwise empty directory
and prepend that directory to controller.__path__ before importing this module
in a separate interpreter. The report identifies the loaded source by SHA-256.

Only the native plan uses information available to the controller at the solve.
Delivered-input forecasts and fixed-fan cutoffs are retrospective diagnostics,
not feedback. Matched plants also receive the held-out frame residuals at their
closing boundaries. Neither plant is ground truth about the physical grill.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch
from zipfile import BadZipFile

import numpy as np

from tools.experiments.cook_inputs import _check_corpus
from tools.experiments.mpc_coast_comparison import (
    _check_split,
    _configs,
    _disturbances,
    _isolated_environment,
    _load,
    _Plant,
    _scenario,
)

if TYPE_CHECKING:
    from controller.acados.contracts import GreyBoxMPCConfig
    from controller.mpc import Controller
    from tools.experiments.controller_matrix import Scenario
    from tools.experiments.cook_inputs import CookTrace
    from tools.experiments.cook_sim import CookGrillSim


def _peak(temperatures_f: np.ndarray, step_s: int) -> dict:
    index = int(temperatures_f.argmax())
    return {
        "after_s": index * step_s,
        "peak_f": float(temperatures_f[index]),
        "rise_f": float(temperatures_f[index] - temperatures_f[0]),
    }


def _fuel_off(plant: CookGrillSim, seconds: int, fan: float, offsets: dict[int, float]) -> np.ndarray:
    # Fork before the step: preserve burning load and all earlier fuel in transit,
    # but cut the auger immediately, even partway through a latched pulse.
    sim = deepcopy(plant)
    temperatures = np.empty(seconds + 1)
    temperatures[0] = sim.measured()
    for i in range(1, seconds + 1):
        sim.step(0.0, fan)
        sim.T_c += offsets.get(int(sim.t), 0.0)
        temperatures[i] = sim.measured()
    return temperatures * 1.8 + 32


def _window(start: int, seconds: int, requests: np.ndarray, pulses: np.ndarray, fans: np.ndarray) -> dict:
    from common.mpc_learning import MPC_OBSERVATION_FRAME_S

    # This uninterrupted Hold starts a frame at t=0. New solves inside a
    # frame can move the fan immediately, but only the frame opener latches.
    span = slice(start, start + seconds)
    frame = int(MPC_OBSERVATION_FRAME_S)
    openers = np.arange(start, start + seconds) // frame * frame
    return {
        "seconds": seconds,
        "requested_s": float(requests[span].sum()),
        "latched_s": float(requests[openers].sum()),
        "delivered_s": float(pulses[span].sum()),
        "mean_pwm_pct": float(fans[span].mean() * 100) if seconds else None,
    }


def _forecast(
    config: GreyBoxMPCConfig,
    state: np.ndarray,
    reference_c: float,
    previous: float,
    equilibrium: float,
    loads: np.ndarray,
    *,
    per_second: bool = False,
) -> np.ndarray:
    """Reconstruct the OCP temperature sequence; the ABI returns controls, not states."""
    from controller.acados.codegen.grey_box_ocp import GREY_PARAMETER_NAMES, grey_box_discrete_map

    parameters = {**asdict(config), "setpoint_c": reference_c, "equilibrium_q": equilibrium}
    if per_second:
        # The generated RK4 map has a fixed stage length. Divide the entire
        # RHS by that length to advance one second with its same eight substeps.
        parameters["theta"] *= config.timestep_s
        parameters["C_c"] *= config.timestep_s
    values = np.array([parameters[key] for key in GREY_PARAMETER_NAMES])
    temperatures = np.empty(len(loads) + 1)
    temperatures[0] = state[-2]
    prior = previous - equilibrium
    for i, q in enumerate(loads, 1):
        result = grey_box_discrete_map(state, prior, q - equilibrium, values)
        state, prior = result[:-1], result[-1]
        temperatures[i] = state[-2]
    return temperatures * 1.8 + 32


@dataclass(frozen=True)
class _Origin:
    plant: CookGrillSim
    state: np.ndarray
    reference_c: float
    previous: float
    equilibrium: float
    plan: np.ndarray


def _analyze(
    origin: _Origin,
    config: GreyBoxMPCConfig,
    u_max: float,
    cutoff_fan: float,
    offsets: dict[int, float],
    measured_f: np.ndarray,
    requests: np.ndarray,
    pulses: np.ndarray,
    fans: np.ndarray,
) -> dict:
    from controller.mpc_allocator import normalized_load_from_auger_duty

    start = int(origin.plant.t)
    step = int(config.timestep_s)
    horizon = len(origin.plan) * step
    end = start + horizon
    if end > len(pulses):
        raise ValueError(f"incomplete forecast horizon at {start}s")
    # The OCP input is normalized *mean* duty, not the binary pulse or
    # independently controlled fan. Keep actual on-time alongside any clipping.
    on_s = pulses[start:end].reshape(-1, step).sum(axis=1)
    delivered_q = np.array([normalized_load_from_auger_duty(s / step, u_max=u_max) for s in on_s])

    def predict(q: np.ndarray, *, per_second: bool = False) -> np.ndarray:
        return _forecast(
            config, origin.state, origin.reference_c, origin.previous, origin.equilibrium, q, per_second=per_second
        )

    actual = measured_f[start : end + 1]
    peak = _peak(actual, 1)
    planned = predict(origin.plan)
    delivered = predict(delivered_q)
    # A separate pulse sensitivity keeps every delivered second. The physical
    # ON rate is 1/u_max, above the optimizer's *mean* bound; never command it.
    pulsed = predict(pulses[start:end] / u_max, per_second=True)
    off = _fuel_off(origin.plant, horizon, cutoff_fan, offsets)
    return {
        "at_s": start,
        "probe_f": float(actual[0]),
        "reference_f": origin.reference_c * 1.8 + 32,
        "state_q0_to_q7_Tc_d": origin.state.tolist(),
        "q_previous": origin.previous,
        "equilibrium_q": origin.equilibrium,
        "requested_duty": float(requests[start]),
        "pwm_pct": float(fans[start] * 100),
        "plan_q": origin.plan.tolist(),
        "delivered_q": delivered_q.tolist(),
        "delivered_on_s": on_s.tolist(),
        "planned_f": planned.tolist(),
        "delivered_forecast_f": delivered.tolist(),
        "pulse_forecast_f": pulsed[::step].tolist(),
        "actual_f": actual[::step].tolist(),
        "fuel_off_f": off[::step].tolist(),
        "peaks": {
            "planned": _peak(planned, step),
            "delivered_forecast": _peak(delivered, step),
            "pulse_forecast": _peak(pulsed, 1),
            "grey_fuel_off": _peak(predict(np.zeros_like(origin.plan)), step),
            "actual": peak,
            "fuel_off": _peak(off, 1),
            "fuel_off_without_shocks": _peak(_fuel_off(origin.plant, horizon, cutoff_fan, {}), 1) if offsets else None,
        },
        "fuel": {
            name: _window(start, seconds, requests, pulses, fans)
            for name, seconds in (("first_minute", 60), ("first_two_minutes", 120), ("until_peak", peak["after_s"]))
        },
    }


def _run(scenario: Scenario, plant: _Plant, configs: dict, times: set[int], fan: float) -> dict:
    from common.control_trace import MpcFailureState
    from controller.acados.grey_box import AcadosGreyBoxMPC
    from tools.experiments.controller_matrix import run_scenario
    from tools.experiments.cook_sim import CookGrillSim

    sim = plant.sim
    if not isinstance(sim, CookGrillSim):
        raise TypeError("cutoff comparison requires the independent fitted CookGrillSim")
    controller: Controller
    config: GreyBoxMPCConfig
    origins: dict[int, _Origin] = {}
    requests = np.empty(scenario.duration_s)
    handoff = None

    def setup(core: Controller) -> None:
        nonlocal controller, config
        controller = core
        resources.callback(core.close)
        active = core.active_control_pair.core
        solver = active._solver
        if not isinstance(solver, AcadosGreyBoxMPC):
            raise TypeError("expected production acados solver")
        config = solver.config
        solve = solver.solve

        def observe(state, *, setpoint_c, q_previous, equilibrium_q):
            nonlocal handoff
            t = int(sim.t)
            coast = active._coast
            if coast is None or coast._retired:
                raise RuntimeError(f"inactive coast governor at {t}s")
            if handoff is None and coast._plateau is not None:
                handoff = t
            result = solve(state, setpoint_c=setpoint_c, q_previous=q_previous, equilibrium_q=equilibrium_q)
            if t in times or (t == handoff and t + len(result.sequence_q) * config.timestep_s <= scenario.duration_s):
                origins[t] = _Origin(
                    deepcopy(sim), state.copy(), setpoint_c, q_previous, equilibrium_q, result.sequence_q
                )
            return result

        # Observe only this bench instance; keep the actual warm-started solve,
        # estimator, governor, allocation and pulse scheduler in the loop.
        resources.enter_context(patch.object(solver, "solve", observe))

    def record(request: float) -> float:
        t = int(sim.t)
        diagnostics = controller.trace_diagnostics()
        if diagnostics is None or diagnostics.failure_state is not MpcFailureState.SUCCESS:
            raise RuntimeError(f"native solve failed at {t}s; refusing fallback")
        period = controller.get_control_period()
        if not 0 <= diagnostics.solve_duration_seconds <= period:
            raise RuntimeError(f"missed solve deadline at {t}s")
        requests[t : t + int(period)] = request
        return request

    report = {}

    def summarize(row: dict, errors: np.ndarray, pulses: np.ndarray) -> None:
        if row["deadline_misses"] or row["stale_result_episodes"]:
            raise RuntimeError("missed deadline or stale result")
        if missing := times - origins.keys():
            raise ValueError(f"not solve instants: {sorted(missing)}")
        target = scenario.setpoints[0][1]
        measured = np.append(errors + target, plant.measured() * 1.8 + 32)
        report.update(
            handoff_s=handoff,
            peak_s=int(measured.argmax()),
            overshoot_f=max(0.0, float(measured.max() - target)),
            delivered_s=row["auger_on_time_s"],
            solves=len(row["solver_duration_seconds"]),
            native_config=asdict(config),
            origins=[
                _analyze(
                    o, config, configs["cycle"]["u_max"], fan, plant.offsets, measured, requests, pulses, plant.fans
                )
                for o in origins.values()
            ],
        )

    with ExitStack() as resources:
        run_scenario(
            "mpc",
            scenario,
            seed=1,
            plant=plant,
            config=configs["mpc"],
            cycle_config=configs["cycle"],
            core_setup=setup,
            output_transform=record,
            mpc_frame_feedback=True,
            summarize=summarize,
        )
    return report


def _study(training: list[CookTrace], test: CookTrace, configs: dict, times: set[int], fan: float) -> dict:
    from controller import mpc_coast
    from tools.experiments.cook_sim import fit_profile

    _check_split(training, [test])
    scenario = _scenario(test)
    if len(scenario.setpoints) != 1:
        raise ValueError("handoff study requires one uninterrupted target")
    if not 0.4 <= fan <= 1.0:
        raise ValueError("cutoff fan must be 40–100%")
    profile = fit_profile(training)
    return {
        "coast_sha256": hashlib.sha256(Path(mpc_coast.__file__).read_bytes()).hexdigest(),
        "target_f": scenario.setpoints[0][1],
        "cutoff_fan_pct": fan * 100,
        "profile": asdict(profile),
        "configs": configs,
        "free": _run(scenario, _Plant(profile, test, {}), configs, times, fan),
        "matched": _run(scenario, _Plant(profile, test, _disturbances(profile, test)), configs, times, fan),
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--train", type=Path, action="append", required=True)
    parser.add_argument("--test", type=Path, required=True)
    parser.add_argument("--overrides", type=json.loads, default={})
    parser.add_argument("--at", type=int, action="append", help="solve time in seconds, repeatable")
    parser.add_argument("--fan-pct", type=float, default=40.0)
    parser.add_argument("--corpus", type=Path, required=True)
    args = parser.parse_args(argv)
    times: set[int] = set(args.at or (900, 960, 1020, 1060, 1080, 1085, 1100, 1120, 1140))
    with _isolated_environment():
        try:
            _check_corpus(args.corpus, [*args.train, args.test])
            (test,) = _load([args.test])
            report = _study(_load(args.train), test, _configs(args.overrides), times, args.fan_pct / 100)
        except (OSError, BadZipFile, sqlite3.Error, ValueError, RuntimeError) as exc:
            parser.error(str(exc))
        print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
