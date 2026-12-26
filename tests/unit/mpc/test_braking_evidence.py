"""A braking score requires an identifiable peak before the next delivered pulse."""

from dataclasses import replace

import numpy as np
import pytest

from controller.hybrid_control import CookProfile
from controller.model_learning.contracts import FrameObservation
from tests.unit.mpc._grey_online_helpers import _frame
from tools.experiments._braking import score_braking
from tools.experiments.cook_inputs import CookTrace
from tools.experiments.mpc_braking_study import score_trace

_PROFILE = CookProfile(dead_s=20, burn_s=60, heat_c_s=0.3, cool_s=1500, fan_loss=0.8)


def _run(*coast: float) -> list[FrameObservation]:
    # Requests never cut. Only the delivery record establishes coast or refeed.
    readings = (94, 97, 100, *coast, 150)
    return [
        _frame(i, temp_c=temp, delivered_on_s=12 if i < 3 or i == len(readings) - 1 else 0)
        for i, temp in enumerate(readings)
    ]


def test_physical_cut_scores_one_peak_before_refeed_and_freezes_the_whole_prediction():
    frames = _run(101, 104, *range(103, 75, -1))
    evidence = score_braking(frames, _PROFILE)
    (event,) = evidence.events
    assert evidence.cuts == evidence.scored == 1
    assert event.origin_s == 60
    assert event.refeed_s == 600
    assert event.observed_rise_c == 4
    assert event.observed_peak_s == 40
    assert event.rise_error_c == 4 - event.predicted_rise_c
    assert event.peak_time_error_s == 40 - event.predicted_peak_s
    assert evidence.rise_mae_c == abs(4 - event.predicted_rise_c)
    assert evidence.peak_time_mae_s == abs(40 - event.predicted_peak_s)

    changed = _run(107, *range(106, 77, -1))
    changed[3] = replace(changed[3], actual_fan_duty=1)
    (other,) = score_braking(changed, _PROFILE).events
    assert (other.observed_rise_c, other.observed_peak_s) == (7, 20)
    assert (event.predicted_rise_c, event.predicted_peak_s) == (other.predicted_rise_c, other.predicted_peak_s)


@pytest.mark.parametrize(
    ("coast", "reason"),
    [
        ((101, 103), "early-refeed"),
        ((101, 104, 104, 102, 101), "ambiguous-peak"),
        ((104, 102, 103.5, 101, 99), "reheated"),
        ((102, 101.9, 101.8), "ambiguous-peak"),
        (tuple(range(101, 131)), "unresolved-peak"),
    ],
)
def test_unidentified_peak_is_not_a_zero_error(coast, reason):
    evidence = score_braking(_run(*coast), _PROFILE)
    (event,) = evidence.events
    assert event.censored == reason
    assert event.max_seen_rise_c == max(coast) - 100
    assert event.observed_rise_c is event.observed_peak_s is None
    assert event.rise_error_c is event.peak_time_error_s is None
    assert evidence.scored == 0
    assert evidence.rise_mae_c is evidence.peak_time_mae_s is None


@pytest.mark.parametrize(
    "change",
    [
        {"continuous": False},
        {"probe_valid": False},
        {"calibration_fit": True, "calibration_stage": "low"},
        {"lid_open": True},
        {"role_generation": 5},
        {"probe_source": "replacement"},
        {"actual_fan_duty": None},
        {"observation_sequence": 9},
        {"frame_start_s": 100, "frame_end_s": 120},
        {"frame_end_s": 99},
        {"setpoint_c": 90},
    ],
)
def test_broken_learning_history_never_bridges_to_a_later_peak(change):
    frames = _run(101, 107, 106, 104)
    frames[4] = replace(frames[4], **change)
    (event,) = score_braking(frames, _PROFILE).events
    assert event.censored == "interrupted"
    assert event.max_seen_rise_c == 1
    assert event.refeed_s is None


def test_missing_tail_and_insufficient_pre_cut_history_are_not_plateau_support():
    frames = _run(101, 104, 103, 102)
    (event,) = score_braking(frames[:-1], _PROFILE).events
    assert event.censored == "incomplete"
    assert event.refeed_s is None
    evidence = score_braking(frames[1:], _PROFILE)
    assert evidence.cuts == evidence.insufficient_history == 1
    assert evidence.events == ()


def test_maintenance_pulses_and_flat_coasts_do_not_create_approach_evidence():
    frames = _run(101, 104, 103, 102)
    frames[0] = replace(frames[0], temp_c=99)
    evidence = score_braking(frames, _PROFILE)
    assert evidence.cuts == evidence.maintenance == 1
    assert not evidence.events
    assert evidence.rise_mae_c is None


def test_very_slow_burn_does_not_treat_forecast_horizon_as_a_known_peak():
    profile = replace(_PROFILE, burn_s=5000, cool_s=10000)
    (event,) = score_braking(_run(101, 104, 103, 102), profile).events
    assert event.censored == "forecast-still-rising"
    assert event.rise_error_c is event.peak_time_error_s is None


def test_refeed_before_predicted_peak_cannot_score_full_coast():
    profile = replace(_PROFILE, dead_s=160, burn_s=80)
    (event,) = score_braking(_run(101, 104, 103, 102), profile).events
    assert event.censored == "forecast-after-refeed"
    assert event.refeed_s == 80
    assert event.predicted_peak_s > event.refeed_s
    assert event.rise_error_c is None


def test_late_refeed_is_reported_without_extending_the_scored_horizon():
    frames = _run(103, 105, *range(104, 76, -1), 170)
    (event,) = score_braking(frames, _PROFILE).events
    assert (event.observed_rise_c, event.refeed_s) == (5, 620)
    frames[-1] = replace(frames[-1], reset=True)
    (event,) = score_braking(frames, _PROFILE).events
    assert (event.observed_rise_c, event.refeed_s) == (5, None)


def test_archive_uses_causal_frame_endpoints_and_observes_the_full_horizon_without_refeed():
    temperatures = np.array([90, 94, 97, 100, 103, 105, *range(104, 76, -1)])
    trace = CookTrace(
        source="held-out",
        t_s=np.arange(len(temperatures)) * 20,
        temp_c=temperatures,
        auger_s=np.array([12, 12, 12] + [0] * 30),
        fan=np.full(33, 0.5),
        target_c=np.full(33, 120.0),
        sample_offsets_ms=np.full(34, -900),
    )
    (event,) = score_trace(trace, replace(_PROFILE, dead_s=23)).events
    assert (event.observed_rise_c, event.observed_peak_s, event.refeed_s) == (5, 40, None)
    with pytest.raises(ValueError, match="causal"):
        score_trace(replace(trace, sample_offsets_ms=np.full(34, 1)), _PROFILE)
    with pytest.raises(ValueError, match="observer cannot represent"):
        score_trace(trace, replace(_PROFILE, dead_s=360))
