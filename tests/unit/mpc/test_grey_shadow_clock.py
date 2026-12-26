"""The shadow observer sees completed frames, not intervening control samples."""

from dataclasses import replace
from typing import cast

import numpy as np
import pytest

from common.mpc_learning import MPC_OBSERVATION_FRAME_S
from controller.acados import GreyBoxSolve, SolverDiagnostics
from controller.grey_box import GreyBoxPredictionAdapter
from controller.model_learning.grey_runtime import GreyLearningProcessOwner
from controller.mpc_model import GreyBoxEKF, GreyBoxKF
from controller.runtime.clock import ManualClock
from controller.runtime.model_fitting import CandidatePair, GreyFitWorker
from tests.unit.common._model_challenger_helpers import _corpus
from tests.unit.mpc._grey_learning_runtime_helpers import (
    _CorpusWorker,
    _frame,
    _harness,
    _operator_candidate,
)


@pytest.fixture(params=("ekf", "kf"))
def shadow(request):
    owner = GreyLearningProcessOwner()
    harness = _harness(
        learning_enabled=True,
        process_owner=owner,
        fit_worker_factory=cast(type[GreyFitWorker], _CorpusWorker),
        estimator_factory=None,
        estimator_kind=request.param,
        base_configuration={"estimator": request.param},
    )
    try:
        harness.runtime.bind_learning_identity("session", "first", 0)
        preparation, _, components = _operator_candidate(harness)
        candidate = CandidatePair(harness.factory.build_estimator(components.controller.config), components.controller)
        learning = owner.learning
        assert learning is not None
        learning.restore_persisted_challenger(
            replace(preparation, candidate_pair=candidate), evaluation_epoch=0, consecutive_wins=0
        )
        yield harness, learning, candidate
    finally:
        harness.runtime.close()
        harness.activation.close()
        owner.close()


def _forecast(learning, sequence):
    return next(
        origin.challenger_prediction_c
        for origin in learning.pending_origins
        if origin.origin_sequence == sequence and origin.horizon_seconds == 100
    )


def _reference(harness, candidate, frames, future=None):
    """One correction per observed endpoint, followed by four 25-second projections."""
    model = candidate.controller.config
    settings = harness.active.core.config
    params = {
        "C_c": model.C_c,
        "h_amb": model.h_amb,
        "T_amb": model.T_amb,
        "theta": model.theta,
        "n_delay": model.delay_states,
        "K_Q": model.K_Q,
    }
    kwargs = dict(
        **params,
        t_step=MPC_OBSERVATION_FRAME_S,
        q_temp=settings["est_q_temp"],
        q_dist=settings["est_q_dist"],
        r_meas=settings["est_r_meas"],
    )
    observer = GreyBoxEKF(sigma=model.sigma, **kwargs) if settings["estimator"] == "ekf" else GreyBoxKF(**kwargs)
    for frame in frames:
        observer.update(frame.realized_q, frame.temp_c)
    adapter = GreyBoxPredictionAdapter.from_estimator(
        observer, config={**params, "sigma": model.sigma, "control_period": MPC_OBSERVATION_FRAME_S}
    )
    if future is None:
        future = np.full(4, np.mean([frame.realized_q for frame in frames[-5:]]))
    return adapter.forecast(future, np.full(len(future), frames[-1].ambient_c))[-1]


def _solve_at(monkeypatch, core, when, loads):
    result = GreyBoxSolve(
        sequence_q=loads,
        sequence_residual=np.zeros(len(loads)),
        objective=1.0,
        diagnostics=SolverDiagnostics(0, 0, 1, 0.01, 1.0, 0.0, 0.0, False),
    )
    core.set_target(120.0)
    with monkeypatch.context() as patch:
        patch.setattr(core, "forecast_clock", ManualClock(monotonic_start=when))
        patch.setattr(core.solver, "solve", lambda *_args, **_kwargs: result)
        return core.update(75.0)


def test_both_forecasts_use_the_remaining_plan_but_correct_from_delivered_fuel(shadow, monkeypatch):
    harness, learning, candidate = shadow
    core = harness.active.core
    first = replace(_frame(0), realized_q=0.1)
    harness.runtime.observe_frame(first)
    plan = np.resize([1.0 + 1e-9, -1e-9, 0.25, 0.75], 24)
    step = _solve_at(monkeypatch, core, 35.0, plan)
    assert step.cycle_ratio == pytest.approx(core.u_max)
    second = replace(_frame(1), realized_q=0.3)
    harness.runtime.observe_frame(second)

    # Five seconds already elapsed: the next 25s contain 20s of full fuel
    # and 5s of zero. Only the uncovered tail uses the delivered mean (0.2).
    future = np.resize([0.8, 0.05, 0.35, 0.8], 24)
    future[-1] = 0.64
    adapter = GreyBoxPredictionAdapter.from_estimator(core.estimator, config=core.config)
    predictions = adapter.forecast(future, np.full(24, second.ambient_c))
    origins = [o for o in learning.pending_origins if o.origin_sequence == 1]
    assert {o.horizon_seconds for o in origins} == {100, 200, 300, 400, 600}
    for origin in origins:
        assert origin.incumbent_prediction_c == pytest.approx(predictions[origin.prediction_steps - 1])
        expected = _reference(harness, candidate, [first, second], future[: origin.prediction_steps])
        assert origin.challenger_prediction_c == pytest.approx(expected)

    # A new solve cannot rewrite an origin, and actual pulses, not the old
    # projection, must advance the next observer state.
    before = _forecast(learning, 1)
    _solve_at(monkeypatch, core, 60.0, np.full(24, 0.4))
    third = replace(_frame(2), realized_q=0.0)
    harness.runtime.observe_frame(third)
    assert _forecast(learning, 1) == before
    expected = _reference(harness, candidate, [first, second, third], np.full(4, 0.4))
    assert _forecast(learning, 2) == pytest.approx(expected)


def test_short_plan_only_replaces_the_covered_loads(shadow, monkeypatch):
    harness, learning, candidate = shadow
    core = harness.active.core
    monkeypatch.setitem(core.config, "n_horizon", 5)
    _solve_at(monkeypatch, core, 20.0, np.full(5, 0.9))
    frame = replace(_frame(0), realized_q=0.1)
    harness.runtime.observe_frame(frame)
    origin = next(o for o in learning.pending_origins if o.horizon_seconds == 600)
    expected = _reference(harness, candidate, [frame], np.array([0.9] * 5 + [0.1] * 19))
    assert origin.challenger_prediction_c == pytest.approx(expected)


@pytest.mark.parametrize("when", [19.99, 40.01])
def test_solve_outside_the_completed_frame_cannot_supply_a_plan(shadow, monkeypatch, when):
    harness, learning, candidate = shadow
    _solve_at(monkeypatch, harness.active.core, when, np.ones(24))
    frame = replace(_frame(1), realized_q=0.1)
    harness.runtime.observe_frame(frame)
    assert _forecast(learning, 1) == pytest.approx(_reference(harness, candidate, [frame]))


def test_first_long_forecast_uses_prior_observed_pulses_but_not_future_fuel(shadow, monkeypatch):
    harness, learning, candidate = shadow
    runtime = harness.runtime
    active = harness.active.estimator
    active.update(0.25, 100.0)
    frames = tuple(
        replace(_frame(sequence), realized_q=duty) for sequence, duty in enumerate((1.0, 0.25, 0.0, 0.5, 0.25, 0.0))
    )
    with monkeypatch.context() as scoped:
        scoped.setattr(runtime, "_current_learning_candidate_pair", lambda: None)
        for frame in frames[:-1]:
            runtime.observe_frame(frame)

    runtime.observe_frame(frames[-1])
    assert {origin.origin_sequence for origin in learning.pending_origins} == {5}
    assert learning.completed_horizon_seconds == ()
    assert _forecast(learning, 5) == pytest.approx(_reference(harness, candidate, frames))
    origin = next(o for o in learning.pending_origins if o.horizon_seconds == 600)
    # Five contiguous frames, including the zero at the origin, averaged
    # 20% load. The oldest full-power frame has already fallen out.
    adapter = GreyBoxPredictionAdapter.from_estimator(active, config=harness.active.core.config)
    expected = adapter.forecast(np.full(24, 0.2), np.full(24, 20.0))[-1]
    assert origin.incumbent_prediction_c == pytest.approx(expected)
    assert origin.phase == "coasting"
    runtime.observe_frame(replace(_frame(6), realized_q=1.0))
    assert origin.incumbent_prediction_c == pytest.approx(expected)


@pytest.mark.parametrize("same_partition", [True, False])
def test_replacement_shadow_replays_only_compatible_delivered_history(shadow, same_partition):
    harness, learning, _ = shadow
    frames = tuple(replace(_frame(i), realized_q=q) for i, q in enumerate((0.0, 0.6, 0.2, 0.0)))
    for frame in frames[:-1]:
        harness.runtime.observe_frame(frame)

    corpus = learning.prepared.candidate.request.fit_corpus if same_partition else _corpus("other-grill")
    preparation, _, components = _operator_candidate(harness, fit_corpus=corpus)
    candidate = CandidatePair(harness.factory.build_estimator(components.controller.config), components.controller)
    initial = candidate.estimator.x.copy()
    learning.restore_persisted_challenger(
        replace(preparation, candidate_pair=candidate), evaluation_epoch=1, consecutive_wins=0
    )
    harness.runtime.observe_frame(frames[-1])

    expected = _reference(harness, candidate, frames if same_partition else frames[-1:])
    assert _forecast(learning, 3) == pytest.approx(expected)
    assert {origin.origin_sequence for origin in learning.pending_origins} == {3}
    assert learning.completed_horizon_seconds == ()
    np.testing.assert_array_equal(candidate.estimator.x, initial)


def test_shadow_integrates_realized_load_for_elapsed_frames_without_touching_transfer_pair(shadow):
    harness, learning, candidate = shadow
    active = harness.active.estimator
    active.update(0.3, 112.0)
    initial_active = active.x.copy()
    initial_candidate = candidate.estimator.x.copy()
    frames = (
        replace(_frame(0), realized_q=0.1, temp_c=110.0),
        replace(_frame(1), realized_q=0.8, temp_c=108.5),
        replace(_frame(2), realized_q=0.8, temp_c=107.0),
    )
    for index, frame in enumerate(frames):
        harness.runtime.observe_frame(frame)
        assert _forecast(learning, index) == pytest.approx(_reference(harness, candidate, frames[: index + 1]))
        if index == 1:
            # A changed input propagates for 20 seconds, not one control tick.
            assert harness.runtime._shadow.estimator.x[0] == pytest.approx(0.7535, abs=1e-4)
    np.testing.assert_array_equal(active.x, initial_active)
    np.testing.assert_array_equal(candidate.estimator.x, initial_candidate)
    assert harness.active.core.config["control_period"] == 5.0
    # The estimator adopted by activation must still advance at its original cadence.
    candidate.estimator.reset(0.1, 110.0)
    candidate.estimator.update(0.8, 108.5)
    assert candidate.estimator.x[0] == pytest.approx(0.444646, abs=1e-5)


@pytest.mark.parametrize(
    "interruption",
    [None, {"stale": True}, {"role_generation": 1}, {"calibration_stage": "low"}, {"frame_end_s": 39.0}],
)
def test_unknown_interval_breaks_shadow_history_without_creating_an_origin(shadow, interruption):
    harness, learning, candidate = shadow
    harness.runtime.observe_frame(replace(_frame(0), realized_q=0.1, temp_c=110.0))
    if interruption is not None:
        harness.runtime.observe_frame(replace(_frame(1), **interruption))
    assert all(origin.origin_sequence == 0 for origin in learning.pending_origins)
    restart = replace(_frame(2), realized_q=0.8, temp_c=107.0)
    harness.runtime.observe_frame(restart)
    assert _forecast(learning, 2) == pytest.approx(_reference(harness, candidate, [restart]))


def test_repeated_endpoint_does_not_advance_the_estimator_or_replace_an_origin(shadow):
    harness, learning, candidate = shadow
    first = replace(_frame(0), realized_q=0.8, temp_c=110.0)
    second = replace(_frame(1), realized_q=0.8, temp_c=108.5)
    harness.runtime.observe_frame(first)
    harness.runtime.observe_frame(replace(first, realized_q=0.1, temp_c=92.0))
    harness.runtime.observe_frame(second)
    assert _forecast(learning, 0) == pytest.approx(_reference(harness, candidate, [first]))
    assert _forecast(learning, 1) == pytest.approx(_reference(harness, candidate, [first, second]))


@pytest.mark.parametrize("invalid", [{"stale": True}, {"frame_end_s": 19.0}])
def test_rejected_duplicate_cannot_reopen_a_registered_origin(shadow, invalid):
    harness, learning, candidate = shadow
    frame = replace(_frame(0), realized_q=0.1, temp_c=100.0)
    harness.runtime.observe_frame(frame)
    original = learning.pending_origins
    harness.runtime.observe_frame(replace(frame, **invalid))
    harness.runtime.observe_frame(frame)
    assert learning.pending_origins == original
    restart = replace(_frame(1), realized_q=0.9, temp_c=101.0)
    harness.runtime.observe_frame(restart)
    assert _forecast(learning, 1) == pytest.approx(_reference(harness, candidate, [restart]))


def test_retained_candidate_starts_from_current_cook_even_when_frame_clocks_join(shadow):
    harness, learning, candidate = shadow
    harness.runtime.observe_frame(replace(_frame(0), realized_q=0.1, temp_c=110.0))
    harness.runtime.bind_learning_identity("session", "next", 0)
    restart = replace(_frame(1), realized_q=0.8, temp_c=107.0)
    harness.runtime.observe_frame(restart)
    assert _forecast(learning, 1) == pytest.approx(_reference(harness, candidate, [restart]))
