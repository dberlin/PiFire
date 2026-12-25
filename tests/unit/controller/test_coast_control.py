import numpy as np
import pytest

from common.mpc_learning import MPC_OBSERVATION_FRAME_S
from tools.experiments.coast_control import AdaptiveMPC, CoastController, HybridMPC, TrimmedHybridMPC
from tools.experiments.cook_sim import CookProfile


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
