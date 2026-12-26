"""Causality, transient energy and identifiable recovery for the transport shadows."""

from dataclasses import replace

import numpy as np
import pytest

from controller.mpc_config import DEFAULT_MPC_CONFIG
from controller.mpc_model import simulate_grey_box_intervals
from tools.experiments.cook_inputs import CookTrace
from tools.experiments.mpc_transport_study import _coasts, _forecast, _response, _series, fit_grey


def _trace(loads: np.ndarray) -> CookTrace:
    return CookTrace(
        source="synthetic",
        t_s=np.arange(len(loads) + 1) * 20.0,
        temp_c=np.full(len(loads) + 1, 20.0),
        auger_s=loads * 18.0,
        fan=np.full(len(loads), 0.6),
        target_c=np.full(len(loads), 110.0),
    )


def test_fractional_delay_and_residual_inventory_conserve_pulse_energy():
    sharp = _response("sharp", {"theta": 25.0}, 100)
    inventory = _response("inventory", {"theta": 25.0, "burn_s": 80.0}, 100)
    np.testing.assert_allclose(sharp[:3], [0.0, 0.75, 1.0])
    assert inventory[0] == 0 < inventory[1] < sharp[1]
    assert 0 < inventory[5] < 1
    # The integrated step deficit equals transport time plus mean residence time.
    assert (1 - inventory).sum() * 20 == pytest.approx(105.0)


@pytest.mark.parametrize("model", ["erlang8", "sharp", "inventory"])
def test_early_forecast_does_not_use_later_temperatures_or_delivery(model):
    first = _trace(np.r_[np.ones(5), np.zeros(20)])
    other = _trace(np.ones(25))
    other.temp_c[6:] = 250.0
    params = {"C_c": 520.0, "K_Q": 280.0, "theta": 35.0, "burn_s": 100.0}
    predicted = _forecast(_series(first), model, params, causal=True)[0]
    np.testing.assert_allclose(predicted, _forecast(_series(other), model, params, causal=True)[0])
    assert predicted[-1] > _forecast(_series(first), model, params, causal=False)[0, -1]


def test_recover_physics_from_independent_grey_simulator_and_normalized_load():
    loads = np.repeat([1.0, 0.0, 0.7, 0.2, 0.9, 0.1], 12)
    trace = _trace(loads)
    params = {"C_c": 750.0, "K_Q": 300.0, "theta": 95.0}
    trace.temp_c[1:] = simulate_grey_box_intervals(
        np.diff(trace.t_s),
        loads,
        np.full(len(loads), 20.0),
        T0=20.0,
        h_amb=DEFAULT_MPC_CONFIG["h_amb"],
        sigma=DEFAULT_MPC_CONFIG["sigma"],
        n_delay=8,
        initial_delay_states=np.zeros(8),
        **params,
    )
    assert fit_grey([trace]) == pytest.approx(params, rel=0.01)


def test_cut_scores_exclude_relight_and_count_one_origin_per_run():
    trace = _trace(np.r_[np.ones(5), np.zeros(5), 1.0, 0.0])
    trace.temp_c[6:] = [22.0, 26.0, 25.0, 23.0, 22.0, 100.0, 99.0]
    scores = _coasts(_series(trace), np.full((7, 7), 20.0))
    assert scores["cuts"] == 2
    assert scores["long_cuts"] == [
        {
            "start_s": 100,
            "duration_s": 100,
            "observed_rise_f": pytest.approx(10.8),
            "predicted_rise_f": 0.0,
            "observed_peak_s": 40,
            "predicted_peak_s": 0,
        }
    ]


def test_noncausal_probe_and_unexcited_training_are_not_evidence():
    trace = _trace(np.ones(40))
    with pytest.raises(ValueError, match="causal"):
        _series(replace(trace, sample_offsets_ms=np.ones(41)))
    with pytest.raises(ValueError, match="excitation"):
        fit_grey([trace])
