"""Regenerate the local-grill experiment baseline without exporting probe or trace records.

Export the historical governor with `jj --no-pager file show -r 7f217dc2
controller/mpc_coast.py > /tmp/released_coast.py`. Then use:

    uv run python -m tools.experiments.mak_baseline --corpus grill.db \
        --reference /tmp/released_coast.py --cooks A.pifire B.pifire C.pifire ...

Use a stable trajectory DB snapshot and the exact archives from that grill. This
is regression evidence on known cases, not a blind trial or a release gate.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import runpy
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from unittest.mock import patch
from zipfile import BadZipFile

from controller.grill_sim import MAKGrillSim
from tools.experiments.cook_inputs import CookTrace, _check_corpus
from tools.experiments.mak_replay import _digest, _policy_cases, _replay, _score, _validate, fit_mak
from tools.experiments.mpc_coast_comparison import (
    _check_split,
    _configs,
    _disturbances,
    _FailedSolve,
    _isolated_environment,
    _load,
    _MeteredPlant,
    _Plant,
    _scenario,
    _trial,
)

if TYPE_CHECKING:
    from tools.experiments.controller_matrix import Scenario

_REFERENCE = "9fb3f3a39c12aad0459d05c989b1380b0aa0cb88cabf6979312a632cb951c9c7"
_SEEDS = (1, 2, 3)
_METRICS = (
    "overshoot_f",
    "first_in_band_s",
    "first_sustained_s",
    "within_5f_pct",
    "post_entry_within_5f_pct",
    "post_entry_undershoot_f",
    "cold_recovery_s",
    "cold_deficit_f_s",
    "tail_600s_bias_f",
    "auger_on_time_s",
    "mean_pwm_pct",
)


def _folds(cooks: list[CookTrace]):
    groups: dict[str, list[CookTrace]] = defaultdict(list)
    for trace in cooks:
        if not trace.cook_id or not trace.cook_window_ms:
            raise ValueError("missing durable identity or chronology")
        groups[trace.cook_id].append(trace)
    if len(groups) < 2:
        raise ValueError("need at least two distinct cooks")
    ordered = sorted(groups.values(), key=lambda group: min(t.cook_window_ms[0] for t in group if t.cook_window_ms))
    earlier = ordered[0]
    for group in ordered[1:]:
        _check_split(earlier, group)
        yield earlier, group
        earlier = [*earlier, *group]


def _average(rows: list[dict], metric: str) -> float | None:
    values = [row[metric] for row in rows]
    # A failed arrival on one seed cannot disappear in the mean of the others.
    return None if None in values else round(mean(values), 3)


def _policy_summary(rows: list[dict]) -> list[dict]:
    by_phase = defaultdict(list)
    for row in rows:
        by_phase[row["start_s"], row["target_f"], row["model"], row["policy"]].append(row)
    return [
        {
            "start_s": start,
            "target_f": target,
            "model": model,
            "policy": policy,
            "arrivals": sum(item["first_in_band_s"] is not None for item in phases),
            **{
                name: None
                if name == "overshoot_f" and any(p["first_in_band_s"] is None for p in phases)
                else _average(phases, name)
                for name in _METRICS
            },
        }
        for (start, target, model, policy), phases in by_phase.items()
    ]


def _released_governor(reference: Path):
    source = reference.read_bytes()
    if hashlib.sha256(source).hexdigest() != _REFERENCE:
        raise ValueError("expected the unchanged v1.37.5 reference governor")
    with TemporaryDirectory() as directory:
        module = Path(directory) / "released.py"
        module.write_bytes(source)
        return runpy.run_path(str(module))["MpcCoastGovernor"]


def _handoff(scenario, plant, configs):
    from tools.experiments.mpc_handoff_study import _run

    report = _run(scenario, plant, configs, set(), 0.4)
    if not report["origins"]:
        return {
            "handoff_s": report["handoff_s"],
            "unavailable": "no-handoff" if report["handoff_s"] is None else "incomplete-forecast-horizon",
        }
    (origin,) = report["origins"]
    return {
        "handoff_s": report["handoff_s"],
        "probe_f": origin["probe_f"],
        "reference_f": origin["reference_f"],
        "first_minute": origin["fuel"]["first_minute"],
        "peaks": origin["peaks"],
    }


def _compare_policies(
    scenario: Scenario, factory: Callable[[int], _MeteredPlant], seeds: tuple[int, ...], released, grey=None
) -> dict:
    from controller import mpc

    configs = _configs({})
    policies = (
        tuple(_policy_cases(grey))
        if grey is not None
        else (("default", "stock", configs), ("default", "integrated", configs), ("hybrid", "trimmed_hybrid", configs))
    )
    runs, failures = [], []
    for model, policy, settings in (*policies, ("default", "v1.37.5", configs)):
        successes = []
        for seed in seeds:
            plant = factory(seed)
            try:
                if policy == "v1.37.5":
                    with patch.object(mpc, "MpcCoastGovernor", released):
                        phases = _trial("integrated", scenario, plant, settings, 0.3)
                else:
                    phases = _trial(policy, scenario, plant, settings, 0.3)
            except _FailedSolve as exc:
                failures.append({"seed": seed, "model": model, "policy": policy, "failure": str(exc)})
            else:
                successes.append(phases)
        # Report failures, never rank a fallback or just average the surviving seeds.
        if len(successes) == len(seeds):
            runs.extend({**r, "policy": policy, "model": model} for phases in successes for r in phases)
    return {"policies": _policy_summary(runs), "failed_native_solves": failures}


def _fold(inputs: tuple[list[CookTrace], list[CookTrace], Path]) -> dict:
    training, tests, reference = inputs
    with _isolated_environment():
        from controller import mpc
        from tools.experiments.cook_sim import fit_profile, replay
        from tools.experiments.mpc_braking_study import _study
        from tools.experiments.mpc_transport_study import _compare

        released = _released_governor(reference)
        transport = _compare(training, tests)
        grey = transport["fits"]["erlang8"]["parameters"]
        recent = fit_mak(training)
        profile = fit_profile(training)
        brake = _study(training, tests)
        configs = _configs({})
        results = []
        for i, trace in enumerate(tests):
            scenario = _scenario(trace)
            recorded = {"previous_cook_model": _score(replay(profile, trace)[1:], trace)}
            for name, plant in (("august_mak", None), ("recent_mak", recent)):
                scores = [_score(_replay(plant, trace, seed=s), trace) for s in _SEEDS]
                recorded[name] = {key: _average(scores, key) for key in scores[0] if key != "phases"}
                recorded[name]["phases"] = [
                    {key: _average(list(phase), key) for key in phase[0]}
                    for phase in zip(*(score["phases"] for score in scores), strict=True)
                ]
            closed_loop = _compare_policies(
                scenario,
                lambda seed, case=trace, duration=scenario.duration_s: _MeteredPlant(
                    recent.plant(case, seed=seed), duration, {}
                ),
                _SEEDS,
                released,
                grey,
            )
            # Recheck the original regression gate on its own plant, never
            # adding archived residuals to the independent MAK comparison.
            original = {}
            handoffs = {}
            for name, offsets in (("free", {}), ("matched", _disturbances(profile, trace))):
                original[name] = _compare_policies(
                    scenario, lambda _, case=trace, shocks=offsets: _Plant(profile, case, shocks), (1,), released
                )
                if len(scenario.setpoints) == 1 and trace.temp_c[0] * 1.8 + 32 < scenario.setpoints[0][1] - 5:
                    handoffs[name] = {"integrated": _handoff(scenario, _Plant(profile, trace, offsets), configs)}
                    with patch.object(mpc, "MpcCoastGovernor", released):
                        handoffs[name]["v1.37.5"] = _handoff(scenario, _Plant(profile, trace, offsets), configs)
            shadow = transport["rows"][i]
            results.append(
                {
                    "duration_s": trace.duration_s,
                    "recorded_delivery": recorded,
                    "recent_mak_closed_loop": closed_loop,
                    "previous_plant_regression": original,
                    "cold_handoff": handoffs,
                    "retrospective_rmse_f": {
                        model: {seconds: row["rmse_f"] for seconds, row in shadow[model]["recorded_delivery"].items()}
                        for model in transport["fits"]
                    },
                    "braking": brake.get("unavailable")
                    or {k: brake["rows"][i][k] for k in ("cuts", "scored", "rise_mae_c", "peak_time_mae_s")},
                }
            )
        return {
            "training_cooks": len({t.cook_id for t in training}),
            "recent_mak": asdict(recent),
            "offline_mpc": grey,
            "held_out_stretches": results,
        }


class _StressPlant(MAKGrillSim):
    def __init__(self, seed, delay, burn, lever, ambient, cadence, lid):
        super().__init__(seed=seed, deadtime=delay, fan_is_lever=lever, T0=ambient, H=500, probe_tau=3 * cadence)
        self.T_amb = ambient
        self.C_c = 1600
        self.k_burn = 1 / burn
        self._last_sample = -1
        self._cadence = cadence
        self._lid = lid

    def measured(self):
        if self.t != self._last_sample and not self.t % self._cadence:
            self._last_sample = self.t
            self._reading = super().measured()
        return self._reading

    def step(self, auger_on, fan_frac, lid_open=False):
        # An unannounced thermal disturbance, not a synthetic lid detector.
        return super().step(auger_on, fan_frac, lid_open or (self._lid and 2000 <= self.t < 2060))


def _stress(reference: Path) -> list[dict]:
    """Unfitted sensitivity cases. No cook samples, residual forcing, or controller overrides."""
    from tools.experiments.controller_matrix import Scenario

    released = _released_governor(reference)
    duration = 3000
    cases = []
    for seed, delay, burn, lever, ambient, cadence, lid in (
        (17, 30, 45, True, 30, 1, False),
        (23, 90, 120, False, 5, 3, False),
        (41, 55, 180, True, 12, 2, True),
    ):
        params = seed, delay, burn, lever, ambient, cadence, lid
        scenario = Scenario("sensitivity", duration, [(0, 375.0)])
        cases.append(
            {
                "seed": seed,
                "delay_s": delay,
                "burn_s": burn,
                "fan_is_lever": lever,
                "ambient_c": ambient,
                "sample_period_s": cadence,
                "lid_disturbance": lid,
                **_compare_policies(
                    scenario, lambda _, p=params: _MeteredPlant(_StressPlant(*p), duration, {}), (seed,), released
                ),
            }
        )
    return cases


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--cooks", type=Path, nargs="+", required=True)
    args = parser.parse_args()
    try:
        with _isolated_environment():
            from controller import mpc_coast

            paths = sorted(args.cooks)
            _check_corpus(args.corpus, paths)
            traces = _load(paths)
            for trace in traces:
                _validate(trace)
            jobs = [(train, test, args.reference) for train, test in _folds(traces)]
            with ProcessPoolExecutor(max_workers=min(len(jobs), 3)) as pool:
                folds = list(pool.map(_fold, jobs))
            result = {
                "regenerate": "uv run python -m tools.experiments.mak_baseline --corpus GRILL_DB --reference RELEASED_COAST --cooks ARCHIVES...",
                "scope": "One verified grill. Earlier cooks only. Simulations are not field outcomes or promotion evidence.",
                "reference": {"revision": "7f217dc2", "coast_sha256": _REFERENCE},
                "candidate_coast_sha256": _digest(Path(mpc_coast.__file__)),
                "archive_sha256": [_digest(path) for path in paths],
                "seeds": _SEEDS,
                "aggregation": "Arithmetic mean; null if any seed unavailable. Arrivals count seeds. Previous plant deterministic; matched adds retrospective shocks.",
                "feedback": "20 s frames, 2 s pulses, 40-100% PWM, 90% auger ceiling",
                "qualified_mpc": "unavailable: archives are not independently qualified physical evidence",
                "folds": folds,
                "unfitted_sensitivity": _stress(args.reference),
            }
    except (OSError, BadZipFile, sqlite3.Error, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, allow_nan=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
