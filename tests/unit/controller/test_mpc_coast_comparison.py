"""Holdout identity, matched forcing, and plateau accounting for the coast bench."""

from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from common.control_trace import MpcFailureState, ResultStaleState
from controller import mpc
from controller.applied_output import FrameFeedbackDisposition
from controller.hybrid_control import CookProfile
from tools.experiments.cook_inputs import CookTrace
from tools.experiments.mpc_coast_comparison import (
    _check_split,
    _configs,
    _disturbances,
    _metrics,
    _Plant,
    _scenario,
    _trial,
)


def _trace():
    return CookTrace(
        source="step.pifire",
        t_s=np.array([0.0, 20.0, 40.0]),
        temp_c=np.array([20.0, 23.0, 22.0]),
        auger_s=np.array([20.0, 0.0]),
        fan=np.array([0.4, 1.0]),
        target_c=np.array([100.0, 110.0]),
        cook_id="warm",
        cook_window_ms=(100_000, 140_000),
    )


def test_two_warm_segments_can_be_held_out_together_but_neither_can_train_the_other():
    step = _trace()
    restart = replace(step, source="restart.pifire", cook_window_ms=(150_000, 190_000))
    cold = replace(step, cook_id="cold", source="cold.pifire", cook_window_ms=(0, 40_000))
    _check_split([cold], [step, restart])
    with pytest.raises(ValueError, match="identity"):
        _check_split([cold, step], [restart])
    with pytest.raises(ValueError, match="earlier"):
        _check_split([replace(step, cook_id="sanitized")], [step])
    with pytest.raises(ValueError, match="timestamp"):
        _check_split(
            [replace(cold, source="2026-10-01--1400.pifire", cook_window_ms=None)],
            [replace(step, source="2026-10-01--1400-CookFile.pifire")],
        )


@pytest.mark.parametrize("unknown_train", [False, True])
def test_every_cook_needs_a_window_even_with_a_plausible_filename(unknown_train):
    step = _trace()
    cold = replace(step, cook_id="cold", source="2026-09-10--1843-CookFile.pifire", cook_window_ms=(0, 40_000))
    unknown = replace(
        cold if unknown_train else step,
        cook_id="unknown",
        source="2026-10-07--1902-CookFile.pifire",
        cook_window_ms=None,
    )
    with pytest.raises(ValueError, match="window"):
        _check_split([cold, unknown] if unknown_train else [cold], [step] if unknown_train else [step, unknown])


def test_matched_residuals_reconstruct_recorded_delivery_without_pinning_other_policies_to_the_probe():
    trace = _trace()
    profile = CookProfile(dead_s=0.0, initial_load=0.0, fan_loss=0.8)
    forcing = _disturbances(profile, trace)
    original = _Plant(profile, trace, forcing)
    unfired = _Plant(profile, trace, forcing)
    for t in range(40):
        original.step(float(t < 20), trace.fan[t // 20])
        unfired.step(0.0, trace.fan[t // 20])
        if t == 18:
            assert unfired.measured() == 20.0
        if t in (19, 39):
            assert original.measured() == pytest.approx(trace.temp_c[(t + 1) // 20])
            assert unfired.measured() < original.measured()


def test_recovery_counts_only_post_arrival_cold_deficit_and_requires_a_return():
    errors = np.array([-100, -4, 0, -10, -15, -7, -4, 1], dtype=float)
    result = _metrics(errors, np.zeros(8), np.ones(8), 0.3)
    assert result["cold_recovery_s"] == 2
    assert result["cold_deficit_f_s"] == 17
    assert _metrics(errors[:-2], np.zeros(6), np.ones(6), 0.3)["cold_recovery_s"] is None


def test_hot_arrival_requires_band_entry_and_a_final_five_minutes_for_settling():
    errors = np.r_[9.0, 5.0, -6.0, np.zeros(300)]
    pulses = np.zeros_like(errors)
    pulses[1:3] = 1.0
    fans = np.full_like(errors, 0.4)
    scores = _metrics(errors, pulses, fans, 0.3)
    assert scores["first_in_band_s"] == 1
    assert scores["settled_s"] == 3
    assert scores["overshoot_f"] == 9.0
    assert scores["post_entry_undershoot_f"] == 6.0
    assert scores["post_entry_within_5f_pct"] == pytest.approx(30100 / 302)
    never = _metrics(np.full(3, -35.0), np.ones(3), np.ones(3), 0.3)
    assert never["first_in_band_s"] is None
    assert never["post_entry_undershoot_f"] is None
    assert never["post_entry_within_5f_pct"] is None
    assert scores["undershoot_f"] == 6.0
    assert scores["pellet_proxy_g"] == pytest.approx(0.6)
    assert _metrics(errors[:-1], pulses[:-1], fans[:-1], 0.3)["settled_s"] is None


def test_a_late_excursion_invalidates_settling_but_not_the_first_sustained_arrival():
    errors = np.r_[np.zeros(300), 7.0, np.zeros(300)]
    scores = _metrics(errors, np.zeros_like(errors), np.ones_like(errors), 0.3)
    assert scores["first_sustained_s"] == 0
    assert scores["settled_s"] == 301


@pytest.fixture
def probe(monkeypatch):
    """Drive the real pulse scheduler with varying PWM and fractional pulse credit."""
    reports = []
    diagnostics = SimpleNamespace(
        solve_duration_seconds=0.01,
        deadline_miss_count=0,
        stale_state=ResultStaleState.FRESH,
        failure_state=MpcFailureState.SUCCESS,
    )
    pwm = iter((40, 60, 80, 100, 40, 40, 40, 40))
    core = SimpleNamespace(
        active_control_pair=SimpleNamespace(core=SimpleNamespace(retire_coast=lambda: None)),
        set_target=lambda target: None,
        get_control_period=lambda: 5.0,
        update=lambda temp: {"cycle_ratio": 0.25, "fan": {"duty": next(pwm)}},
        trace_diagnostics=lambda: diagnostics,
        set_output=reports.append,
        close=lambda: None,
    )
    monkeypatch.setattr(mpc, "Controller", lambda *args, clock: core)
    return reports, diagnostics


@pytest.mark.parametrize("policy", ["stock", "integrated"])
def test_each_mpc_receives_only_closed_physical_frames_including_the_last(probe, policy):
    reports, _ = probe
    trace = _trace()
    plant = _Plant(CookProfile(dead_s=0.0, initial_load=0.0), trace, {20: 4.0, 40: -3.0})
    phases = _trial(policy, _scenario(trace), plant, _configs({}), 0.3)

    assert [r.timestamp for r in reports] == [20.0, 40.0]
    for report, phase in zip(reports, phases, strict=True):
        assert report.feedback_disposition is FrameFeedbackDisposition.COMPLETE
        assert report.sample_complete
        assert report.requested == 0.25
        assert report.ratio == report.verified_auger_duty == phase["auger_on_time_s"] / 20.0
        assert report.ratio != report.requested
        assert report.actual_fan_duty * 100 == pytest.approx(phase["mean_pwm_pct"])
    assert reports[0].actual_fan_duty == pytest.approx(0.7)
    assert phases[0]["final_f"] == pytest.approx(phases[1]["start_f"])
    assert phases[1]["final_f"] == pytest.approx(plant.measured() * 1.8 + 32)


def test_interval_comparison_reports_only_measured_solve_intervals(probe):
    reports, _ = probe
    trace = replace(_trace(), target_c=np.array([100.0, 100.0]))
    plant = _Plant(CookProfile(), trace, {})
    _trial("integrated", _scenario(trace), plant, _configs({}), 0.3, interval_feedback=True)
    assert [r.timestamp for r in reports] == list(range(5, 40, 5))
    assert all(r.feedback_disposition is FrameFeedbackDisposition.PROGRESS for r in reports)
    assert all(r.verified_auger_duty == r.ratio for r in reports)
    assert sum(r.ratio * 5 for r in reports[:4]) == pytest.approx(4.0)


@pytest.mark.parametrize(
    ("duration", "failure", "reason"),
    [
        (5.01, MpcFailureState.SUCCESS, "deadline"),
        (float("nan"), MpcFailureState.SUCCESS, "deadline"),
        (0.01, MpcFailureState.POLICY_EXCEPTION, "fallback"),
    ],
)
def test_each_native_solve_must_succeed_within_cadence_even_when_miss_counter_is_zero(probe, duration, failure, reason):
    _, diagnostics = probe
    diagnostics.solve_duration_seconds = duration
    diagnostics.failure_state = failure
    trace = _trace()
    plant = _Plant(CookProfile(), trace, {})
    with pytest.raises(RuntimeError, match=reason):
        _trial("integrated", _scenario(trace), plant, _configs({}), 0.3)
    assert plant.sim.t == 0


def test_settings_cannot_enable_adaptation_or_change_actuator_authority():
    for changes in ({"enable_online_adaptation": True}, {"fan_min_pct": 0.0}, {"u_max": 1.0}):
        with pytest.raises(ValueError):
            _configs(changes)
