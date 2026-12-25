"""Physical-delivery and generalization regressions for the cookfile plant."""

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from controller.hybrid_control import CookProfile
from tools.experiments.cook_inputs import CookTrace, load_cook
from tools.experiments.cook_sim import CookGrillSim, fit_profile, replay, score_replay, split_prefix


def _trace(duty, *, dt=20, start=30.0, fan=0.65):
    n = len(duty)
    return CookTrace(
        source="synthetic",
        t_s=np.arange(n + 1, dtype=float) * dt,
        temp_c=np.full(n + 1, start),
        auger_s=np.asarray(duty) * dt,
        fan=np.full(n, fan),
        target_c=np.full(n, 105.0),
        startup_c=20.0,
    )


def test_pellets_keep_heating_after_auger_cutoff_and_eventually_cool():
    profile = CookProfile(dead_s=40, burn_s=80, initial_load=0, ambient_c=20)
    grill = CookGrillSim(profile, T0=20)
    temps = [grill.step(t < 20, 0.65) for t in range(600)]
    assert temps[:40] == [20.0] * 40
    assert temps[41] > 20.0
    assert temps[140] > temps[61]
    assert temps[-1] < max(temps)
    assert grill.measured() == temps[-1]


def test_replay_consistent_with_one_second_steps_and_independent_of_future_probe_and_targets():
    profile = CookProfile(dead_s=37.25, burn_s=103, fan_loss=0.7)
    trace = _trace([1, 1, 0, 1, 0, 0, 0, 0], fan=0.8)
    grill = CookGrillSim(profile, T0=30.0)
    measured = [grill.measured()]
    for seconds in trace.auger_s:
        for _ in range(20):
            grill.step(seconds > 0, 0.8)
        measured.append(grill.measured())
    altered = replace(trace, temp_c=np.array([30.0] + [900.0] * 8), target_c=trace.target_c + 30)
    np.testing.assert_allclose(replay(profile, altered), measured, atol=1e-9)
    np.testing.assert_allclose(replay(profile, trace), measured, atol=1e-9)


def test_identified_dynamics_generalize_to_a_different_pulse_pattern():
    truth = CookProfile(dead_s=115, burn_s=68, heat_c_s=0.33, cool_s=1700, initial_load=0.22)
    train = _trace([0.85] * 27 + [0] * 16 + [0.25] * 20 + [0.5] * 10 + [0] * 19)
    test = _trace([0.6] * 30 + [0.1] * 60, start=43.0)
    train = replace(train, temp_c=replay(truth, train))
    test = replace(test, temp_c=replay(truth, test))
    profile = fit_profile([train])
    metrics = score_replay(profile, test)
    assert metrics["rmse_f"] < 1.0
    assert abs(metrics["peak_error_f"]) < 1.0
    assert abs(metrics["peak_time_error_s"]) <= 20
    assert metrics["rmse_f"] < score_replay(CookProfile(), test)["rmse_f"] / 5


def test_temporal_validation_does_not_fit_or_reset_to_held_out_samples():
    trace = _trace([1] * 20 + [0] * 20 + [0.25] * 20)
    model = CookProfile()
    measured = replay(model, trace)
    measured[41:] += 10
    trace = replace(trace, temp_c=measured)
    prefix = split_prefix(trace, 40)
    assert prefix.t_s[-1] == 800
    assert prefix.temp_c[-1] == measured[40]
    score = score_replay(model, trace, after=40)
    assert score["rmse_f"] == pytest.approx(18.0)
    assert score["frames"] == 20


def test_real_temporal_split_drops_probe_sample_from_after_cutoff():
    archive = Path(__file__).parents[2] / "fixtures/real_cook_learning/cookfiles/2026-09-06--2005.pifire"
    (trace,) = load_cook(archive)
    split = int(0.70 * len(trace.auger_s))
    prefix = split_prefix(trace, split)
    assert prefix.sample_offsets_ms is not None
    assert prefix.duration_s + prefix.sample_offsets_ms[-1] / 1000 <= trace.t_s[split]
    profile = fit_profile([prefix])
    assert score_replay(profile, trace, after=split)["rmse_f"] < 5.0
    (causal,) = load_cook(archive, causal=True)
    assert causal.sample_offsets_ms is not None and np.max(causal.sample_offsets_ms) <= 0


def test_constant_demand_cannot_identify_delay_or_auger_gain():
    with pytest.raises(ValueError, match="excitation"):
        fit_profile([_trace([0.3] * 100)])


def test_missing_fan_measurements_do_not_become_fictitious_fan_authority():
    trace = _trace([0.8] * 30 + [0.2] * 45, fan=np.nan)
    truth = CookProfile(fan_loss=0)
    measured = replace(trace, temp_c=replay(truth, trace))
    assert fit_profile([measured]).fan_loss == 0.0
    with pytest.raises(ValueError, match="fan"):
        replay(replace(truth, fan_loss=0.5), trace)
