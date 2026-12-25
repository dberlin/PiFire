from dataclasses import replace

import numpy as np
import pytest

from controller.hybrid_control import CookProfile
from tools.experiments.cook_benchmark import _excite
from tools.experiments.cook_sim import CookGrillSim
from tools.experiments.thermal_control import DisturbanceControl, LearnedMPC, SmithControl, conditional_rmse


@pytest.mark.parametrize("neural", [False, True])
def test_delivered_input_changes_forecast_without_reading_future_temperatures(neural):
    profile = CookProfile(initial_load=0.0, dead_s=80)
    training = _excite(CookGrillSim(profile, T0=25))
    controller = LearnedMPC([training], ambient_c=20, maximum=0.9, neural=neural)
    switched = np.zeros((2, 30))
    switched[1, :10] = 0.8
    predictions = controller.predict(70, switched)
    assert predictions[1, -1] > predictions[0, -1] + 5
    # Replaying alternative commands must leave the current fire untouched.
    np.testing.assert_allclose(controller.predict(70, switched), predictions)
    assert 0 <= controller.request(70, 100) <= 0.9
    controller.observe_delivery(0.2)
    original = conditional_rmse(controller, training)
    wrong = conditional_rmse(controller, replace(training, auger_s=np.zeros_like(training.auger_s)))
    assert original[600] < wrong[600]


def test_smith_uses_only_completed_delivery_and_removes_known_delay():
    control = SmithControl(CookProfile(dead_s=100, burn_s=50), ambient_c=20, maximum=0.9)
    control.request(70, 100)
    control.observe_delivery(0.9)
    control.request(70, 100)
    assert control.selected_c is not None and control.selected_c > 70
    assert control.predictor.active


def test_disturbance_observer_recognizes_uncommanded_heating():
    control = DisturbanceControl(CookProfile(), maximum=0.85)
    cold_request = control.request(95, 110)
    for t in range(1, 5):
        control.observe_delivery(0)
        control.request(95 + t * 3, 110)
    assert 0 < cold_request <= 0.85
    assert control.disturbance > 0
    assert control.request(107, 110) == 0
