import numpy as np
import pytest

from tools.experiments.cook_forecast import audit, delivered_steps
from tools.experiments.cook_inputs import CookTrace


def test_future_diagnostic_integrates_delivery_across_unequal_clocks():
    # Four prediction steps overlap five physical frames, with no loss of energy.
    loads = np.array([0, 1, 0, 0.5, 1])
    steps = delivered_steps(loads)
    np.testing.assert_allclose(steps, [0.2, 0.6, 0.3, 0.9])
    assert steps.sum() * 25 == pytest.approx(loads.sum() * 20)


def test_single_origin_causal_forecasts_ignore_future_fuel_and_exclude_longer_windows():
    def replay(tail):
        trace = CookTrace(
            source="synthetic",
            t_s=np.arange(7) * 20,
            temp_c=np.full(7, 80.0),
            auger_s=np.array([2] + [tail] * 5),
            fan=np.full(6, 0.5),
            target_c=np.full(6, 120.0),
        )
        return audit(trace, {}, max_duty=1.0)

    coast, feed = replay(0), replay(18)
    assert list(coast) == [100]
    assert coast[100]["samples"] == 1
    for key in ("legacy", "clock_only", "causal_mean"):
        assert coast[100][key] == feed[100][key]
    assert coast[100]["retrospective"] != feed[100]["retrospective"]
