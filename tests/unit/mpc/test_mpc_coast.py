"""Causal startup references for the native solver, not actuator commands."""

from __future__ import annotations

import math
from dataclasses import replace

import pytest

from controller.applied_output import AppliedOutput, FrameFeedbackDisposition, OutputSource
from controller.hybrid_control import CookProfile
from controller.mpc_coast import MpcCoastGovernor

_ORIGIN = 740_000.0
_LEARNED = CookProfile(dead_s=40, burn_s=100, heat_c_s=0.32, cool_s=1000, fan_loss=1)


def _governor(profile: CookProfile | None = None, *, fan: float | None = 0.4) -> MpcCoastGovernor:
    return MpcCoastGovernor(profile, ambient_c=20, period_s=5, coast_fan=fan)


def _frame(t: float, duty: float, fan: float | None = None) -> AppliedOutput:
    return AppliedOutput(
        ratio=duty,
        source=OutputSource.CONTROLLER,
        timestamp=_ORIGIN + t,
        feedback_disposition=FrameFeedbackDisposition.COMPLETE,
        sample_complete=True,
        actual_fan_duty=fan,
        verified_auger_duty=duty,
    )


def test_start_margin_uses_only_delivered_intervals_before_the_solve() -> None:
    def approach(duty: float) -> float:
        governor = _governor()
        for t in range(0, 40, 5):
            assert governor.reference(59 + t / 40, 110) == 110
            if t:
                governor.observe(
                    AppliedOutput(
                        duty, OutputSource.CONTROLLER, _ORIGIN + t, requested=1 - duty, verified_auger_duty=duty
                    )
                )
        return governor.reference(60, 110)

    assert approach(1) < approach(0) < 110


@pytest.mark.parametrize("slope", [0, -0.1])
def test_sustained_flat_or_falling_probe_releases_even_large_cold_inventory(slope):
    governor = _governor(CookProfile(dead_s=0, burn_s=240, heat_c_s=2, cool_s=1250))
    for t in range(0, 205, 5):
        if t and not t % 20:
            governor.observe(_frame(t, 0))
        assert governor.reference(60 + slope * t, 110) == 110


def test_irregular_sample_spacing_uses_physical_rise_and_rejects_cached_samples():
    def approach(step):
        governor = _governor()
        frame = 20
        for t in range(0, 43, step):
            if t >= frame:
                governor.observe(_frame(frame, 0, 0.7))
                frame += 20
            governor.prepare_sample(_ORIGIN + t, _ORIGIN + t + 1)
            reference = governor.reference(86 + t * 0.1, 160)
            if t < 40:
                assert reference == 160
        governor.prepare_sample(_ORIGIN + t, _ORIGIN + t + 2)
        assert governor.reference(86 + t * 0.1, 160) == 160
        return reference

    assert approach(7) == pytest.approx(approach(6))
    assert approach(7) < 160


@pytest.mark.parametrize("acquired", [None, _ORIGIN + 30, _ORIGIN + 50, math.nan])
def test_stale_future_or_unavailable_probe_releases_the_brake(acquired):
    governor = _governor()
    for t in range(0, 45, 5):
        if t and not t % 20:
            governor.observe(_frame(t, 0.4))
        governor.prepare_sample(_ORIGIN + t, _ORIGIN + t)
        reference = governor.reference(60 + 0.1 * t, 110)
    assert reference < 110
    governor.prepare_sample(acquired, _ORIGIN + 45)
    assert governor.reference(64.5, 110) == 110


def test_start_margin_retains_combustion_and_brakes_harder_inside_reserve() -> None:
    governor = _governor()
    reference = governor.reference(52, 70)
    for t in range(5, 45, 5):
        if not t % 20:
            governor.observe(_frame(t, 0))
        reference = governor.reference(52 + t * 0.2, 70)
    # Both halves rise at 0.2 C/s, exceeding the cold-start fire estimate.
    # Even a large inferred fire cannot drive the reference arbitrarily far below the pit.
    assert reference == pytest.approx(60 - 20 / 1.8)
    assert governor.reference(59, 70) == pytest.approx(59 - 20 / 1.8)
    assert governor.reference(68, 70) < 70
    assert governor.reference(68, 70) < 70
    governor.observe(_frame(60, 0))
    assert governor.reference(67, 70) < 70
    assert governor.reference(68, 70) < 70
    # A flat second half alone doesn't cancel the longer rise at handoff.
    assert governor.reference(68, 70) < 70
    assert governor.reference(63, 70) == 70


@pytest.mark.parametrize("target_f", [225.0, 375.0])
def test_approach_handoff_brakes_a_rising_pit_until_the_projected_excess_clears(target_f):
    governor = _governor()
    target = (target_f - 32) / 1.8

    def solve(t, offset_f):
        if t and not t % 20:
            governor.observe(_frame(t, 0.4))
        governor.prepare_sample(_ORIGIN + t, _ORIGIN + t + 0.1)
        return (target - governor.reference(target + offset_f / 1.8, target)) * 1.8

    # A 20s pause across the setpoint used to drop the brake even while the
    # last minute still showed a rise. The next solve then reloaded the fire.
    for t in range(0, 85, 5):
        trim = solve(t, min(0.5, (t - 60) * 0.4 + 0.5))
    assert 0 < trim <= 30.0 + 1e-9
    assert 0 < solve(85, 12) <= 30.0 + 1e-9
    for t in range(90, 150, 5):
        trim = solve(t, 12 - (t - 85) * 0.15)
    assert trim == 0  # still above target but falling back without further braking
    assert solve(150, -8) == 0
    assert solve(155, -5) == pytest.approx(0)
    assert solve(160, 8) > 0
    governor.observe(AppliedOutput(0, OutputSource.MANUAL_OVERRIDE, _ORIGIN + 161))
    assert solve(165, 6) == 0


@pytest.mark.parametrize("prior_controller", [False, True])
def test_seed_and_interim_feedback_do_not_charge_the_closed_frame_twice(prior_controller: bool) -> None:
    governor = _governor()
    governor.observe(AppliedOutput(1, OutputSource.SEED, _ORIGIN))
    for t in range(0, 40, 5):
        if t == 10:
            governor.observe(AppliedOutput(1, OutputSource.CONTROLLER, _ORIGIN + t, sample_complete=prior_controller))
        if t == 20:
            governor.observe(_frame(t, 0))
        governor.reference(59 + t / 40, 110)
    # The next terminal report follows this solve; never extrapolate the missing 20 s.
    assert governor.reference(60, 110) == pytest.approx(94.1588969823)
    governor.observe(_frame(40, 0))
    assert governor.reference(60, 110) == pytest.approx(95.9248541179)


@pytest.mark.parametrize(
    ("measured_fan", "coast_fan", "duties", "expected"),
    [
        (0.75, 0.4, (0.8, 0.1), 147.77393713),
        (0.75, None, (0.8, 0.1), 150.82310968),
        (0.75, 0.4, (0.0, 0.0), 151.51118434),
        (0.40, 0.4, (0.8, 0.1), 149.48646261),
    ],
)
def test_measured_air_and_pellets_in_transit_affect_zero_feed_peak(
    measured_fan: float, coast_fan: float | None, duties: tuple[float, float], expected: float
) -> None:
    governor = _governor(_LEARNED, fan=coast_fan)
    reference = governor.reference(86, 160)
    for t in range(5, 45, 5):
        if not t % 20:
            governor.observe(_frame(t, duties[t // 20 - 1], measured_fan))
        reference = governor.reference(86 + t * 0.1, 160)
    # Independent CookGrillSim integration at 10 ms: both frames still in flight at the cut.
    assert reference == pytest.approx(expected, abs=1e-6)


def test_rise_estimate_uses_measured_air_across_both_frames_not_just_latest() -> None:
    def approach(first: float, second: float) -> float:
        governor = _governor(_LEARNED)
        for t in range(0, 40, 5):
            if t == 20:
                governor.observe(_frame(t, 0, first))
            governor.reference(86 + t * 0.1, 160)
        governor.observe(_frame(40, 0, second))
        return governor.reference(90, 160)

    # Under a fixed post-cut fan, both histories have the same measured mean loss.
    assert approach(0.5, 1.0) == pytest.approx(approach(0.75, 0.75))
    assert approach(0.5, 1.0) < approach(0.5, 0.5)


def test_equal_burn_and_cooling_rates_use_the_finite_peak_limit() -> None:
    model = CookProfile(dead_s=0, burn_s=200, cool_s=250, fan_loss=1, heat_c_s=0.5)
    governor = _governor(model, fan=0.9)
    for t in range(0, 40, 5):
        if t == 20:
            governor.observe(_frame(t, 0, 0.9))
        governor.reference(40 + t * 0.2, 180)
    governor.observe(_frame(40, 0, 0.9))
    # At equal rates the excess above ambient follows (28 + 0.34 t) exp(-t/200).
    assert governor.reference(48, 180) == pytest.approx(167.46138886)


def test_near_target_hold_and_subsequent_step_never_arm_startup() -> None:
    governor = _governor()
    for t in range(0, 150, 5):
        if t and not t % 20:
            governor.observe(_frame(t, 1))
        target = ((225 if t < 60 else 550) - 32) / 1.8
        assert governor.reference((226 - 32 + t * 0.1) / 1.8, target) == target


def test_plateau_bias_needs_stable_delivery_and_cannot_raise_the_target():
    governor = _governor()
    for t in range(0, 605, 5):
        if t and not t % 20:
            governor.observe(_frame(t, 0.2))
        reference = governor.reference(102, 100)
        if t < 120:
            assert reference == 100
    assert reference == pytest.approx(100 - 5 / 1.8)
    assert governor.reference(102, 103) == 103
    for t in range(610, 910, 5):
        if not t % 20:
            governor.observe(_frame(t, 0.2))
        assert governor.reference(101, 103) == 103


def test_cool_readings_unwind_an_existing_trim_before_the_old_window_is_stable_again():
    governor = _governor()
    reference = governor.reference(102, 100)
    for t in range(5, 605, 5):
        if not t % 20:
            governor.observe(_frame(t, 0.2))
        reference = governor.reference(102, 100)
    assert reference == pytest.approx(100 - 5 / 1.8)

    # The 4 C swing invalidates the stable-high window, but isn't a lid drop.
    # A cold reading should release existing trim immediately, not wait 120 s.
    for t in range(605, 845, 5):
        if not t % 20:
            governor.observe(_frame(t, 0.2))
        previous = reference
        reference = governor.reference(98, 100)
        assert previous <= reference <= 100
        if t == 605:
            assert reference - previous == pytest.approx(2 * 5 / 120)
    assert reference == 100


def test_plateau_correction_is_not_carried_through_a_drop_or_takeover():
    governor = _governor()
    for t in range(0, 405, 5):
        if t and not t % 20:
            governor.observe(_frame(t, 0.2))
        reference = governor.reference(90 if t == 200 else 102, 100)
        if t == 195:
            assert reference < 100
        if 200 <= t <= 300:
            assert reference == 100
    assert reference < 100
    governor.observe(AppliedOutput(0, OutputSource.MANUAL_OVERRIDE, _ORIGIN + 402))
    assert governor.reference(102, 100) == 100


def test_warm_restart_requires_sustained_rise_and_has_a_bounded_brake() -> None:
    governor = _governor()
    reference = governor.reference(270, 288)
    for t in range(5, 85, 5):
        if not t % 20:
            governor.observe(_frame(t, 1))
        reference = governor.reference(270 + max(0, t - 40) * 0.2, 288)
        if t <= 60:
            assert reference == 288
    assert reference == pytest.approx(288 - 20 / 1.8)
    assert governor.reference(274, 288) == 288


def test_warm_restart_expires_even_when_rise_continues_below_target() -> None:
    governor = _governor()
    for t in range(0, 625, 5):
        if t and not t % 20:
            governor.observe(_frame(t, 1))
        reference = governor.reference(260 + t * 0.03, 288)
        if 40 <= t < 600:
            assert reference < 288
        else:
            assert reference == 288


def test_missing_delivery_never_becomes_an_assumed_fire() -> None:
    governor = _governor()
    for t in range(0, 100, 5):
        assert governor.reference(40 + t * 0.2, 110) == 110


@pytest.mark.parametrize(
    "interruption",
    [
        AppliedOutput(0, OutputSource.LID_OPEN, _ORIGIN + 45),
        AppliedOutput(1, OutputSource.MANUAL_OVERRIDE, _ORIGIN + 45),
        AppliedOutput(
            0, OutputSource.CONTROLLER, _ORIGIN + 45, feedback_disposition=FrameFeedbackDisposition.DISCARDED
        ),
        AppliedOutput(0, OutputSource.CONTROLLER, _ORIGIN + 60, feedback_disposition=FrameFeedbackDisposition.COMPLETE),
        _frame(40, 0, 1),
        _frame(39, 0, 1),
        _frame(80, 0, 1),
        _frame(math.nan, 0, 1),
        _frame(60, math.inf, 1),
        _frame(60, -0.1, 1),
        _frame(60, 0.5, math.nan),
        _frame(60, 0.5, None),
        replace(_frame(60, 0.5, 1), verified_auger_duty=None),
        replace(_frame(60, 0.5, 1), verified_auger_duty=0),
    ],
)
def test_bad_or_interrupted_fan_sensitive_history_retires_the_observer(interruption: AppliedOutput) -> None:
    governor = _governor(_LEARNED)
    reference = governor.reference(40, 110)
    for t in range(5, 45, 5):
        if not t % 20:
            governor.observe(_frame(t, 1, 1))
        reference = governor.reference(40 + t * 0.2, 110)
    assert reference < 110
    governor.observe(interruption)
    assert governor.reference(49, 110) == 110
    governor.observe(_frame(60, 1, 1))
    assert governor.reference(50, 110) == 110


@pytest.mark.parametrize("reason", ["explicit", "stale", "temperature", "step"])
def test_active_brake_is_permanently_retired(reason: str) -> None:
    governor = _governor()
    reference = governor.reference(50, 110)
    for t in range(5, 45, 5):
        if not t % 20:
            governor.observe(_frame(t, 1))
        reference = governor.reference(50 + t / 40, 110)
    assert reference < 110
    if reason == "explicit":
        governor.retire()
    elif reason == "stale":
        for _ in range(6):
            governor.reference(50, 110)
    elif reason == "temperature":
        assert governor.reference(math.nan, 110) == 110
    else:
        assert governor.reference(51, 140) == 140
    for t in range(60, 160, 5):
        if not t % 20:
            governor.observe(_frame(t, 1))
        assert governor.reference(52, 110) == 110
