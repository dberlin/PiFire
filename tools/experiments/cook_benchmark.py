"""Compare native MPC on three independent plants using the matrix pulse loop.

Run from the checkout: .venv/bin/python -m tools.experiments.cook_benchmark profile.json
The CLI isolates database and log paths before importing the controller. For
in-process use, set PIFIRE_DB_PATH and PIFIRE_LOG_DIR before importing PiFire.
"""

import argparse
import json
import math
import os
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from controller.hybrid_control import CookProfile

TAIL_S = 5 * 60


def _tracking_metrics(error_f: np.ndarray, *, cooling: bool) -> dict:
    peak = float(-error_f.min() if cooling else error_f.max())
    crossing = None
    if peak >= 0:
        crossing = int(np.argmax(error_f <= 0 if cooling else error_f >= 0))
    tail = error_f[-TAIL_S:]
    return {
        "first_crossing_s": crossing,
        "overshoot_f": max(0.0, peak),
        "tail_s": len(tail),
        "tail_mae_f": float(np.abs(tail).mean()),
    }


def _coast_metrics(error_f, duties):
    peak = int(error_f.argmax())
    # Probe t precedes the physical command applied during [t, t+1).
    on = np.flatnonzero(duties[:peak])
    cutoff = int(on[-1]) + 1 if on.size else None
    return {
        "peak_s": peak,
        "coast_s": None if cutoff is None else peak - cutoff,
        "coast_rise_f": None if cutoff is None else float(error_f[peak] - error_f[cutoff]),
    }


def _excite(plant):
    """Separate simulated pulse experiment, never production activation evidence."""
    from tools.experiments.cook_inputs import CookTrace

    # Same 120-frame excitation as the learned-model closed-loop experiment.
    # Q is normalized to the matrix's 0.9 auger ceiling; each left endpoint
    # describes the interval that follows it, not the one that just ended.
    seconds = np.tile(np.repeat([4, 10, 16], 8), 5)
    temps = [plant.measured()]
    for fuel in seconds:
        for t in range(20):
            plant.step(auger_on=float(t < fuel), fan_frac=1.0)
        temps.append(plant.measured())
    return CookTrace(
        type(plant).__name__,
        np.arange(len(temps)) * 20.0,
        np.asarray(temps),
        seconds,
        np.ones(len(seconds)),
        np.full(len(seconds), np.nan),
        startup_c=plant.T_amb,
    )


def _learn_plant(trace, overrides, max_duty):
    from controller.mpc_config import DEFAULT_MPC_CONFIG, FITTED_PARAMETER_KEYS
    from controller.runtime.model_fitting import GreyFitError, fit_segmented_grey
    from controller.update_mpc import trace_fit_job

    config = {**DEFAULT_MPC_CONFIG, **(overrides or {})}
    loads = trace.auger_s / (20 * max_duty)
    job = trace_fit_job(
        trace.t_s,
        trace.temp_c,
        np.r_[loads, loads[-1]],
        T_amb=config["T_amb"],
        init=config,
        sigma=config["sigma"],
        n_delay=config["n_delay"],
    )
    outcome = fit_segmented_grey(job)
    if isinstance(outcome, GreyFitError):
        return {"error": outcome.detail}
    return {
        "parameters": {
            **{key: getattr(outcome.config, key) for key in FITTED_PARAMETER_KEYS},
            "fit_forecast_mse_c2": (outcome.metrics.forecast_mse_c2 or 0.0) if outcome.metrics is not None else 0.0,
        },
        "fit_blockers": list(outcome.rejection_reasons),
        "fit_rmse_f": outcome.rmse_c * 1.8,
        "effective_frames": outcome.sample_count,
    }


def _feedback_trial(plant, controller, target_f, duration_s, max_duty):
    from controller.runtime.logic.pulse import PulseScheduler

    scheduler = PulseScheduler(maximum_request=max_duty)
    target = (target_f - 32) / 1.8
    error = np.empty(duration_s)
    duties = np.empty(duration_s)
    on = False
    request = 0.0
    frame = scheduler.timing.frame_s
    for t in range(duration_s):
        measured = plant.measured()
        error[t] = measured * 1.8 + 32 - target_f
        if t % frame == 0:
            if t:
                controller.observe_delivery(float(duties[t - frame : t].mean()))
            request = controller.request(measured, target)
        on = scheduler.advance(request, float(t), on).command_on
        duties[t] = float(on)
        plant.step(auger_on=float(on), fan_frac=1.0)
    return {
        **_tracking_metrics(error, cooling=error[0] > 0),
        **(_coast_metrics(error, duties) if error[0] < 0 else {}),
        "within_5f_pct": float(100 * np.mean(np.abs(error) <= 5)),
        "auger_on_time_s": float(duties.sum()),
        "final_temp_f": float(error[-1] + target_f),
    }


def compare_feedback(factory, priors, traces, *, target_f, duration_s, max_duty, validation=None):
    """Independent feedback trials. Only the pre-Hold ambient proxy is shared with the test rig."""
    from controller.hybrid_control import AdaptiveMPC, CoastController, HybridMPC, TrimmedHybridMPC
    from tools.experiments.thermal_control import DisturbanceControl, LearnedMPC, SmithControl, conditional_rmse

    ambient = factory().T_amb
    controllers = {
        "coast": CoastController(priors, ambient_c=ambient, maximum=max_duty),
        "adaptive_mpc": AdaptiveMPC(priors, ambient_c=ambient, maximum=max_duty),
        "hybrid_mpc": HybridMPC(priors, ambient_c=ambient, maximum=max_duty),
        "trimmed_hybrid_mpc": TrimmedHybridMPC(priors, ambient_c=ambient, maximum=max_duty),
        "smith_pd": SmithControl(priors[-1], ambient_c=ambient, maximum=max_duty),
        "adrc": DisturbanceControl(priors[-1], maximum=max_duty),
    }
    if traces:
        for name, neural in (("linear_mpc", False), ("neural_mpc", True)):
            controllers[name] = LearnedMPC(traces, ambient_c=ambient, maximum=max_duty, neural=neural)
    results = {}
    for name, controller in controllers.items():
        row = _feedback_trial(factory(), controller, target_f, duration_s, max_duty)
        if isinstance(controller, SmithControl):
            row["predictor_active_at_end"] = controller.predictor.active
        if validation is not None and isinstance(controller, LearnedMPC):
            row["known_delivery_rmse_f"] = conditional_rmse(controller, validation)
        results[name] = row
    return results


def run_comparison(
    profile: CookProfile,
    *,
    target_f: float = 225,
    start_f: float = 83.4,
    duration_s: int = 2400,
    seed: int = 0,
    overrides: dict | None = None,
    fit_each: bool = False,
    same_grill_history=(),
    validation=None,
) -> list[dict]:
    """Score one-second probe samples from t=0 through duration_s - 1.

    Crossing and overshoot are directional. Settling starts at the first
    sample remaining within 5 F through the end; tail MAE uses up to the last
    five minutes regardless of settling. Fuel is actual auger-on seconds,
    including any partial final frame, not requested duty or pellet mass.

    With fit_each, train on a separate instance of each plant and exercise
    that fit only on its own plant. Fit failures and blockers are reported;
    diagnostic trials are not qualification, persistence or activation.
    """
    from controller.grill_sim import GrillSim, MAKGrillSim
    from tools.experiments.controller_matrix import Scenario, run_scenario
    from tools.experiments.cook_sim import CookGrillSim, fit_profile

    if duration_s <= 0:
        raise ValueError("duration_s must be positive")
    if not math.isfinite(start_f) or not math.isfinite(target_f):
        raise ValueError("start_f and target_f must be finite")
    scenario = Scenario("cook_benchmark", duration_s, [(0, target_f)])
    initial_c = (start_f - 32.0) * 5.0 / 9.0

    def generic(seed):
        plant = GrillSim(seed=seed)
        plant.T_f = plant.T_c = plant.T_meas = initial_c
        return plant

    factories = (
        generic,
        lambda seed: MAKGrillSim(T0=initial_c, seed=seed),
        lambda seed: CookGrillSim(profile, T0=initial_c, seed=seed),
    )

    def summarize(row, error_f, duties):
        return {
            "controller": row["controller"],
            "plant": row["plant"],
            "seed": seed,
            "start_f": start_f,
            "target_f": target_f,
            "duration_s": duration_s,
            "effective_run": row["effective_run"],
            "reachability": row["reachability"],
            **_tracking_metrics(error_f, cooling=start_f > target_f),
            **(_coast_metrics(error_f, duties) if start_f < target_f else {}),
            "within_5f_pct": row["pct_within_5f"],
            "settle_s": row["settle_s"],
            "final_temp_f": row["final_temp_f"],
            "auger_on_time_s": row["auger_on_time_s"],
            "mean_duty": row["mean_duty"],
        }

    rows = []

    def trial(plant, controller, config=None):
        with ExitStack() as resources:
            predictor = None
            usage = {"governing": 0, "fallback": 0}

            def setup(core):
                nonlocal predictor
                if controller == "pid_sp":
                    predictor = core.predictor
                if hasattr(core, "close"):
                    resources.callback(core.close)

            def count_predictor(request):
                assert predictor is not None
                usage["governing" if predictor.active else "fallback"] += 1
                return request

            result = run_scenario(
                controller,
                scenario,
                seed,
                plant=plant,
                config=config,
                core_setup=setup,
                output_transform=count_predictor if controller == "pid_sp" else None,
                summarize=summarize,
            )
            if controller == "pid_sp":
                result["smith_updates"] = usage
            return result

    for factory in factories:
        row = trial(factory(seed), "mpc", overrides)
        if fit_each:
            training = _excite(factory(seed + 1))
            max_duty = row["effective_run"]["cycle_config"]["u_max"]
            fit = _learn_plant(training, overrides, max_duty)
            row["fit"] = fit
            parameters = fit.get("parameters")
            if isinstance(parameters, dict):
                row["matched_trial"] = trial(factory(seed), "mpc", {**(overrides or {}), **parameters})
            row["pid"] = trial(factory(seed), "pid")
            row["pid_sp"] = trial(factory(seed), "pid_sp")
            row["feedback"] = compare_feedback(
                lambda factory=factory: factory(seed),
                [fit_profile([training])],
                [training],
                target_f=target_f,
                duration_s=duration_s,
                max_duty=max_duty,
            )
        rows.append(row)
    if same_grill_history:
        # Never expose one installation's priors to either reference simulator.
        priors = [fit_profile(list(cook)) for cook in same_grill_history]
        if profile in priors:
            raise ValueError("cannot give the controller the test plant profile")
        rows[-1]["previous_cooks"] = compare_feedback(
            lambda: factories[-1](seed),
            priors,
            [trace for cook in same_grill_history for trace in cook],
            target_f=target_f,
            duration_s=duration_s,
            max_duty=rows[-1]["effective_run"]["cycle_config"]["u_max"],
            validation=validation,
        )
    return rows


def main(argv=None):
    from controller.hybrid_control import CookProfile

    parser = argparse.ArgumentParser(description="Compare MPC on generic, MAK and cook-fitted grills.")
    parser.add_argument("profile", type=Path, help="JSON file containing CookProfile fields")
    parser.add_argument("--target-f", type=float, default=225.0)
    parser.add_argument("--start-f", type=float, default=83.4)
    parser.add_argument("--duration-s", type=int, default=2400)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument(
        "--fit-each",
        action="store_true",
        help=(
            "compare per-plant MPC fits, PID, PID-SP, Smith PD, ADRC, coast, adaptive, "
            "hybrid with and without plateau trim, linear and neural MPC"
        ),
    )
    parser.add_argument(
        "--same-grill-history",
        nargs="+",
        type=Path,
        default=[],
        help="earlier archives for this installation, oldest first; requires --validation-cook",
    )
    parser.add_argument("--validation-cook", type=Path, help="held-out cook corresponding to the test profile")
    parser.add_argument("--overrides", type=json.loads, help="JSON object of MPC controller options")
    args = parser.parse_args(argv)
    if args.overrides is not None and not isinstance(args.overrides, dict):
        parser.error("--overrides must be a JSON object")
    try:
        profile = CookProfile(**json.loads(args.profile.read_text(encoding="utf-8")))
        from tools.experiments.cook_inputs import load_cook

        if bool(args.same_grill_history) != bool(args.validation_cook):
            parser.error("use --same-grill-history and --validation-cook together")
        history = []
        validation = None
        if args.validation_cook:
            previous_end = None
            ids = set()
            for path in [*args.same_grill_history, args.validation_cook]:
                cook = load_cook(path, causal=path == args.validation_cook)
                if not cook or cook[0].cook_window_ms is None:
                    parser.error("comparison requires dated cooks with delivered Hold frames")
                start, end = cook[0].cook_window_ms
                if previous_end is not None and start < previous_end:
                    parser.error("use separate non-overlapping cooks in chronological order")
                previous_end = end
                if cook[0].cook_id and cook[0].cook_id in ids:
                    parser.error("duplicate cook identity")
                ids.add(cook[0].cook_id)
                if path == args.validation_cook:
                    if len(cook) != 1:
                        parser.error("use a contiguous validation cook")
                    validation = cook[0]
                else:
                    history.append(cook)
    except (OSError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    rows = run_comparison(
        profile,
        target_f=args.target_f,
        start_f=args.start_f,
        duration_s=args.duration_s,
        seed=args.seed,
        overrides=args.overrides,
        fit_each=args.fit_each,
        same_grill_history=history,
        validation=validation,
    )
    print(json.dumps(rows, indent=2, allow_nan=False))


if __name__ == "__main__":
    with TemporaryDirectory(prefix="pifire-benchmark-") as scratch:
        os.environ["PIFIRE_DB_PATH"] = str(Path(scratch) / "pifire.db")
        os.environ["PIFIRE_LOG_DIR"] = scratch
        main()
