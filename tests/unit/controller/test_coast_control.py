import numpy as np
import pytest

from common.mpc_learning import MPC_OBSERVATION_FRAME_S
from controller.grill_sim import GrillSim, MAKGrillSim
from controller.hybrid_control import (
    AdaptiveMPC,
    CoastController,
    CookProfile,
    HybridMPC,
    TrimmedHybridMPC,
    default_profiles,
)
from tools.experiments.cook_benchmark import _feedback_trial


@pytest.mark.parametrize("policy", [HybridMPC, TrimmedHybridMPC])
def test_learned_transport_delay_controls_when_a_delivered_pulse_can_heat_the_chamber(policy):
    delayed = policy.from_profile(CookProfile(dead_s=80), maximum=0.8)
    immediate = policy.from_profile(CookProfile(dead_s=0), maximum=0.8)
    assert np.ptp(delayed.burning) > 0  # a learned profile isn't a saved fire
    for model in (immediate, delayed):
        assert 0 <= model.request(100, 105) <= 0.8
        model.observe_delivery(0.8)
    assert np.all(immediate.expected > delayed.expected)
    for _ in range(3):
        delayed.request(100, 105)
        delayed.observe_delivery(0)
    delayed.request(100, 105)
    before_arrival = delayed.cool * 80 + delayed.fire_gain * delayed.burning
    delayed.observe_delivery(0)
    np.testing.assert_allclose(delayed.expected, before_arrival + delayed.feed_gain * 0.8)


def test_fan_cooling_uses_delivered_airflow_and_freezes_it_for_a_coast():
    profile = CookProfile(fan_loss=0.8)
    low, high = (HybridMPC.from_profile(profile, maximum=0.9) for _ in range(2))
    assert low.predict_delivery(140, 0.0, fan=0.4) > high.predict_delivery(140, 0.0, fan=1.0)
    np.testing.assert_array_equal(low.burning, high.burning)
    assert low.coast_forecast(8)[-1] > high.coast_forecast(8)[-1]
    assert low.request(145, 160) <= high.request(145, 160)


@pytest.mark.parametrize("policy", [HybridMPC, TrimmedHybridMPC])
def test_fast_startup_rise_brakes_before_arrival_and_releases_on_a_plateau(policy):
    # A known delay can leave essentially no disagreement among hypotheses.
    profile = CookProfile(dead_s=160, burn_s=90, heat_c_s=0.18, cool_s=1300)
    ramp = policy.from_profile(profile, maximum=0.9)
    for measured in (45, 55):
        ramp.request(measured, 100)
        ramp.observe_delivery(0.1)
    assert ramp.request(65, 100) == 0
    assert ramp.refresh(65, 100) == 0
    assert ramp.refresh(65, 250) > 0
    for _ in range(9):
        ramp.observe_delivery(0)
        ramp.request(65, 100)
    ramp.observe_delivery(0)
    assert ramp.request(65, 100) > 0


def test_first_coast_prediction_cannot_see_airflow_delivered_after_the_cut():
    profile = CookProfile(fan_loss=0.8)
    series = []
    for fan in (0.4, 1.0):
        model = CoastController.from_profile(profile, maximum=0.9)
        model.predict_delivery(150, 0.4, fan=0.65)
        series.append(model.predict_cut(152, 5, fan=fan))
    assert series[0][1] == series[1][1]
    assert series[0][0] > series[1][0]


@pytest.mark.parametrize("policy", [HybridMPC, TrimmedHybridMPC])
def test_startup_brake_does_not_reopen_fuel_at_the_first_band_crossing(policy):
    profile = CookProfile(dead_s=300, burn_s=10, heat_c_s=0.125, cool_s=1000)
    model = policy.from_profile(profile, maximum=0.9)
    for measured in (68, 78, 88):
        duty = model.request(measured, 100)
        model.observe_delivery(duty)
    assert model.request(98, 100) == 0
    assert model.refresh(100, 100) == 0


def test_plateau_correction_cannot_reclassify_a_resumed_cold_rise_as_a_new_target():
    profile = CookProfile(dead_s=300, burn_s=10, heat_c_s=0.125, cool_s=1000)
    model = TrimmedHybridMPC.from_profile(profile, maximum=0.9)
    for measured in (50, 70, *([90] * 7), 92):
        model.request(measured, 100)
        model.observe_delivery(0)
    assert model.trim_c != 0
    assert model.request(94, 100) == 0


def test_hot_restart_does_not_apply_cold_start_braking_to_a_small_relative_gap():
    # A grill already near 550 F is resuming a hold, not approaching from cold.
    model = HybridMPC.from_profile(CookProfile(dead_s=160, burn_s=90, cool_s=1000), maximum=0.9)
    for reading in (273, 275):
        model.request(reading, 288)
        model.observe_delivery(0)
    assert model.request(277, 288) > 0


@pytest.mark.parametrize("delay", [19.9, 320])
def test_learned_controller_rejects_delay_outside_the_physical_grid(delay):
    with pytest.raises(ValueError):
        HybridMPC.from_profile(CookProfile(dead_s=delay), maximum=0.8)


@pytest.mark.parametrize("delay", [0, 80])
def test_initial_delivery_advances_only_fuel_when_the_opening_temperature_is_unknown(delay):
    profile = CookProfile(dead_s=delay)
    replay = CoastController.from_profile(profile, maximum=0.8)
    measured = CoastController.from_profile(profile, maximum=0.8)
    measured.request(85, 100)
    measured.observe_delivery(0.8)
    replay.prime_delivery(0.8)
    np.testing.assert_array_equal(replay.history, measured.history)
    np.testing.assert_array_equal(replay.burning, measured.burning)
    assert replay.expected is None
    replay.predict_delivery(88, 0.0)
    np.testing.assert_array_equal(replay.score, 0.0)
    with pytest.raises(RuntimeError):
        replay.prime_delivery(0.8)


def test_open_loop_coast_keeps_fuel_in_transit_without_consuming_the_next_frame():
    hot, cold = (HybridMPC.from_profile(CookProfile(dead_s=80), maximum=0.8) for _ in range(2))
    for model, duty in ((hot, 0.8), (cold, 0)):
        with pytest.raises(RuntimeError):
            model.coast_forecast(6)
        model.predict_delivery(90, duty)
        model.predict_delivery(90, 0.0)
    with pytest.raises(ValueError):
        hot.coast_forecast(0)
    forecast = hot.coast_forecast(6)
    baseline = cold.coast_forecast(6)
    assert forecast[:3] == baseline[:3]
    assert forecast[3] > baseline[3]
    assert hot.coast_forecast(6) == forecast
    assert hot.predict_delivery(91, 0.0) == cold.predict_delivery(91, 0.0)


@pytest.mark.parametrize("plant_type", [GrillSim, MAKGrillSim])
@pytest.mark.parametrize("controller_type", [HybridMPC, TrimmedHybridMPC])
def test_archive_free_controller_reaches_and_holds_target_with_physical_pulses(plant_type, controller_type):
    plant = plant_type(seed=0)
    controller = controller_type(default_profiles(), ambient_c=plant.T_amb, maximum=0.8)
    result = _feedback_trial(plant, controller, target_f=225, duration_s=1500, max_duty=0.8)
    assert result["first_crossing_s"] is not None
    assert result["tail_mae_f"] < 5
    assert result["overshoot_f"] < 15


@pytest.mark.parametrize(
    ("controller_type", "final_duty"),
    [
        (CoastController, 0.581176415171679),
        (AdaptiveMPC, 0.08888888888888889),
        (HybridMPC, 0.2621488985451961),
        (TrimmedHybridMPC, 0.26964350840756246),
    ],
)
def test_supplied_profiles_preserve_experimental_decisions(controller_type, final_duty):
    priors = [CookProfile(), CookProfile(burn_s=55, initial_load=0.1, fan_loss=0.15)]
    controller = controller_type(priors, ambient_c=20, maximum=0.8)
    for temp, delivered in [(75, 0), (85, 0.35), (95, 0.1), (95, 0.1), (95, 0.15), (95, 0.15), (95, 0.15)]:
        controller.request(temp, 100)
        controller.observe_delivery(delivered)
    assert controller.request(96, 100) == pytest.approx(final_duty, abs=1e-12)


@pytest.mark.parametrize("controller_type", [HybridMPC, TrimmedHybridMPC])
def test_refresh_changes_move_without_consuming_frame_or_penalizing_intermediate_moves(controller_type):
    priors = [CookProfile(), CookProfile(burn_s=55, initial_load=0.1, fan_loss=0.15)]
    live = controller_type(priors, ambient_c=20, maximum=0.8)
    reference = controller_type(priors, ambient_c=20, maximum=0.8)
    with pytest.raises(RuntimeError):
        live.refresh(75, 100)
    for controller in (reference, live):
        controller.request(75, 100)
        controller.observe_delivery(0)
    original = reference.request(79, 101)
    assert live.request(79, 101) == original
    assert live.refresh(110, 101) == 0
    assert live.refresh(79, 65) == 0
    assert live.refresh(79, 101) == live.last == original
    assert live.refresh(90, 101) < original
    with pytest.raises(RuntimeError):
        live.request(90, 101)
    for controller in (reference, live):
        controller.observe_delivery(0.12)
    with pytest.raises(RuntimeError):
        live.refresh(90, 101)
    np.testing.assert_array_equal(live.expected, reference.expected)
    np.testing.assert_array_equal(live.score, reference.score)
    np.testing.assert_array_equal(live.burning, reference.burning)
    np.testing.assert_array_equal(live.history, reference.history)


def test_refresh_uses_existing_plateau_trim_only_for_its_target():
    trimmed = TrimmedHybridMPC([CookProfile()], ambient_c=20, maximum=0.8)
    plain = HybridMPC([CookProfile()], ambient_c=20, maximum=0.8)
    for controller in (plain, trimmed):
        for _ in range(5):
            controller.request(95, 100)
            controller.observe_delivery(0.15)
        controller.request(96, 100)
    trim = trimmed.trim_c
    assert trim > 0
    for _ in range(8):
        assert trimmed.refresh(96, 100) > plain.refresh(96, 100)
        assert trimmed.refresh(96, 99) == pytest.approx(plain.refresh(96, 99))
    assert trimmed.trim_c == trim
    trimmed.observe_delivery(0.15)
    trimmed.request(96, 100)
    assert trimmed.trim_c == pytest.approx(trim + (100 - (4 * 95 + 2 * 96) / 6) * MPC_OBSERVATION_FRAME_S / 300)


@pytest.mark.parametrize("controller_type", [CoastController, HybridMPC, TrimmedHybridMPC])
def test_already_delivered_heat_changes_the_next_request_at_identical_temperature(controller_type):
    profile = CookProfile(initial_load=0.0, dead_s=120, burn_s=100)
    hot = controller_type([profile], ambient_c=20, maximum=0.8)
    cold = controller_type([profile], ambient_c=20, maximum=0.8)
    for controller in (hot, cold):
        assert controller.request(70, 100) == pytest.approx(0.8)
    for _ in range(7):
        hot.observe_delivery(0.8)
        cold.observe_delivery(0.0)
        hot.request(70, 100)
        cold.request(70, 100)
    hot.observe_delivery(0.8)
    cold.observe_delivery(0.0)
    # Step down the target into the braking region: at 100 both still
    # need a full pulse, even after all the preceding delivery.
    hot_request = hot.request(70, 90)
    cold_request = cold.request(70, 90)
    assert hot_request < cold_request
    assert hot_request >= 0
    assert cold_request <= 0.8


def test_observed_temperature_corrects_fire_and_a_hot_chamber_stops_feed():
    profile = CookProfile(heat_c_s=0.4, burn_s=80, cool_s=1000, initial_load=0.2)
    hot = CoastController([profile], ambient_c=20, maximum=0.9)
    cold = CoastController([profile], ambient_c=20, maximum=0.9)
    for controller in (hot, cold):
        controller.request(90, 100)
        controller.observe_delivery(0.3)
    assert hot.request(98, 100) < cold.request(87, 100)
    hot.observe_delivery(0.0)
    assert hot.request(150, 110) == 0


def test_hybrid_brakes_only_for_uncertain_overshoot_and_remembers_the_blended_move():
    priors = [CookProfile()]
    coast = CoastController(priors, ambient_c=20, maximum=0.8)
    adaptive = AdaptiveMPC(priors, ambient_c=20, maximum=0.8)
    hybrid = HybridMPC(priors, ambient_c=20, maximum=0.8)
    # The lag hypotheses disagree, but even a full move poses no overshoot risk.
    assert adaptive.request(75, 100) < hybrid.request(75, 100) == coast.request(75, 100)
    for controller in (coast, adaptive, hybrid):
        controller.observe_delivery(0.0)
    move = hybrid.request(85, 100)
    assert adaptive.request(85, 100) < move < coast.request(85, 100)
    assert hybrid.last == move
    hybrid.observe_delivery(0.0)
    assert hybrid.request(150, 100) == hybrid.last == 0


def test_predictive_move_cannot_override_the_coast_ceiling():
    priors = [CookProfile(initial_load=load, heat_c_s=0.15) for load in (0, 0.4)]
    coast, adaptive, hybrid = (
        cls(priors, ambient_c=20, maximum=0.8).request(95, 100) for cls in (CoastController, AdaptiveMPC, HybridMPC)
    )
    assert 0 < hybrid == coast < adaptive


def test_trim_changes_demand_but_not_delivery_evidence_or_the_observer():
    priors = [CookProfile()]
    plain = HybridMPC(priors, ambient_c=20, maximum=0.8)
    trimmed = TrimmedHybridMPC(priors, ambient_c=20, maximum=0.8)
    for _ in range(5):
        assert trimmed.request(95, 100) == plain.request(95, 100)
        with pytest.raises(RuntimeError):
            trimmed.request(95, 100)
        for controller in (plain, trimmed):
            controller.observe_delivery(0.15)
    assert trimmed.request(96, 100) > plain.request(96, 100)
    assert trimmed.trim_c == pytest.approx((100 - (5 * 95 + 96) / 6) * MPC_OBSERVATION_FRAME_S / 300)
    for controller in (plain, trimmed):
        controller.observe_delivery(0.15)
    np.testing.assert_array_equal(trimmed.expected, plain.expected)
    np.testing.assert_array_equal(trimmed.score, plain.score)
    np.testing.assert_array_equal(trimmed.history, plain.history)


@pytest.mark.parametrize("error_c", [-6, 6])
def test_trim_requires_a_near_target_plateau_and_resets_after_steps(error_c):
    controller = TrimmedHybridMPC([CookProfile()], ambient_c=20, maximum=0.65)

    def frame(measured, target=100):
        assert 0 <= controller.request(measured, target) <= 0.65
        controller.observe_delivery(0.1)
        return controller.trim_c

    for measured in [80] * 6 + [94, 97] * 4:
        assert frame(measured) == 0
    plateau = 100 - error_c
    for _ in range(30):
        trim = frame(plateau)
    assert trim == pytest.approx(np.sign(error_c) * 10 / 1.8)
    assert frame(plateau, 101) == 0
    for _ in range(4):
        assert frame(plateau, 101) == 0
    assert frame(plateau, 101) != 0
    assert frame(100, 101) == 0
