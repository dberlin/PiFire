"""Score delivered fuel cuts using only earlier, independently verified same-grill training cooks.

Run python -m tools.experiments.mpc_braking_study --corpus grill.db --train A.pifire --test B.pifire.
Repeat --train or --test for additional files. Supply one grill's stable trajectory DB
snapshot. Each uninterrupted Hold stretch starts a new observer.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING
from zipfile import BadZipFile

import numpy as np

from tools.experiments.cook_inputs import _check_corpus
from tools.experiments.mpc_coast_comparison import _check_split, _isolated_environment, _load

if TYPE_CHECKING:
    from controller.hybrid_control import CookProfile
    from tools.experiments._braking import BrakingEvidence
    from tools.experiments.cook_inputs import CookTrace


_COAST_FAN = 0.4


def _observer_profile(profile: CookProfile) -> CookProfile:
    from common.mpc_learning import MPC_OBSERVATION_FRAME_S as frame_s
    from controller.hybrid_control import MAX_TRANSPORT_LAG_S

    delay = round(profile.dead_s / frame_s) * frame_s
    if delay > MAX_TRANSPORT_LAG_S:
        raise ValueError(f"observer cannot represent {delay}s delay (maximum {MAX_TRANSPORT_LAG_S}s)")
    return replace(profile, dead_s=delay)


def score_trace(trace: CookTrace, profile: CookProfile) -> BrakingEvidence:
    """Use measured deliveries and causal endpoints, not post-cut samples to initialize a forecast."""
    from tools.experiments._braking import ArchiveFrame, score_braking

    offsets = trace.sample_offsets_ms
    if offsets is None or len(offsets) != len(trace.temp_c) or not np.all(offsets <= 0):
        raise ValueError("braking requires causal endpoint samples")
    if trace.startup_c is not None:
        profile = replace(profile, ambient_c=trace.startup_c)
    frames = [
        ArchiveFrame(float(start), float(end), float(temp), float(target), float(on), float(fan))
        for start, end, temp, target, on, fan in zip(
            trace.t_s[:-1], trace.t_s[1:], trace.temp_c[1:], trace.target_c, trace.auger_s, trace.fan, strict=True
        )
    ]
    return score_braking(frames, _observer_profile(profile), coast_fan=_COAST_FAN)


def _study(training: list[CookTrace], tests: list[CookTrace]) -> dict:
    from tools.experiments.cook_sim import fit_profile

    _check_split(training, tests)
    profile = fit_profile(training)
    try:
        observer = _observer_profile(profile)
    except ValueError as error:
        return {"unavailable": str(error), "profile": asdict(profile), "rows": []}
    return {
        "evidence": "Archive Hold delivery and sampled probes only; not independent learning or promotion evidence.",
        "model": "CoastController; fitted delay rounded to frame grid, fire re-estimated per stretch",
        "train_ids": sorted({t.cook_id for t in training if t.cook_id}),
        "profile": asdict(profile),
        "observer_delay_s": observer.dead_s,
        "coast_fan": _COAST_FAN,
        "rows": [
            {"source": t.source, "cook_id": t.cook_id, "trace_index": i, **asdict(score_trace(t, profile))}
            for i, t in enumerate(tests)
        ],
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
            report = _study(_load(args.train), _load(args.test))
        except (OSError, BadZipFile, sqlite3.Error, ValueError, TypeError, RuntimeError) as exc:
            parser.error(str(exc))
        print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
