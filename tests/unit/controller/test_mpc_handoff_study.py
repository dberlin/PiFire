"""Timing at a solve is distinct from pulse latching, plant steps and OCP stages."""

import numpy as np
import pytest

from controller.acados.contracts import GreyBoxMPCConfig
from controller.hybrid_control import CookProfile
from tools.experiments.cook_inputs import CookTrace
from tools.experiments.cook_sim import CookGrillSim
from tools.experiments.mpc_coast_comparison import _configs, _Plant, _scenario
from tools.experiments.mpc_handoff_study import _forecast, _fuel_off, _peak, _run, _window


def test_native_approach_survives_a_flat_probe_renewed_rise_and_cooling(ds):
    class PausedProbe(_Plant):
        frozen = None

        def measured(self):
            reading = super().measured()
            # Align the flat interval to the 5 s solve grid so both ends of
            # the 20 s half-window are actually seen by the governor.
            if self.frozen is None and self.sim.t % 5 == 0 and reading * 1.8 + 32 >= 375:
                self.frozen = self.sim.t, reading
            if self.frozen and self.sim.t <= self.frozen[0] + 20:
                return self.frozen[1]
            return reading

    trace = CookTrace(
        source="synthetic",
        t_s=np.arange(151) * 20.0,
        temp_c=np.full(151, 32.6),
        auger_s=np.zeros(150),
        fan=np.ones(150),
        target_c=np.full(150, (375 - 32) / 1.8),
    )
    profile = CookProfile(
        dead_s=27,
        burn_s=166,
        heat_c_s=0.306,
        cool_s=1794,
        initial_load=0.68,
        ambient_c=33,
        fan_loss=1,
    )
    plant = PausedProbe(profile, trace, {1800: -12.0})
    result = _run(_scenario(trace), plant, _configs({}), {1800, 2300}, 0.4)
    assert plant.frozen is not None
    assert plant.frozen[0] < result["handoff_s"] <= plant.frozen[0] + 25
    handoff, dip, recovered = result["origins"]
    assert handoff["peaks"]["actual"]["rise_f"] > 0
    assert handoff["fuel"]["first_minute"]["delivered_s"] < 36
    assert result["overshoot_f"] < 15
    assert dip["probe_f"] < 370 and dip["reference_f"] == pytest.approx(375)
    # The recovery itself can overshoot. Require re-entry during the first
    # forecast horizon and sustained settling after the rebound.
    assert np.any(np.abs(np.array(dip["actual_f"]) - 375) <= 5)
    assert np.all(np.abs(np.array(recovered["actual_f"])[-12:] - 375) <= 5)


def test_cutoff_keeps_pending_fuel_and_only_applies_shocks_after_the_solve():
    profile = CookProfile(dead_s=5.0, initial_load=0.0, ambient_c=20.0)
    plant = CookGrillSim(profile, T0=20.0)
    for _ in range(3):
        plant.step(1.0, 0.4)
    free = _fuel_off(plant, 8, 0.4, {})
    matched = _fuel_off(plant, 8, 0.4, {3: -50.0, 8: 2.0})
    assert plant.t == 3 and plant.measured() == 20.0
    assert free[:3] == pytest.approx([68.0] * 3)
    assert free[3] > 68.0  # Fuel fed before the cutoff arrives at t=5.
    np.testing.assert_array_equal(free[:5], matched[:5])
    assert matched[5] - free[5] == pytest.approx(3.6)
    assert _fuel_off(plant, 8, 0.4, {}) == pytest.approx(free)


def test_midframe_request_changes_air_but_cannot_rewrite_latched_fuel():
    # Solve at t=5; delivery spans [5,25), including five seconds of the next frame.
    requests = np.repeat([0.8, 0.0, 0.0, 0.0, 0.6, 0.9], 5)
    pulses = np.r_[np.ones(10), np.zeros(15), np.ones(5)]
    fans = np.full(30, 0.4)
    row = _window(5, 20, requests, pulses, fans)
    assert row["requested_s"] == pytest.approx(3.0)
    assert row["latched_s"] == pytest.approx(15.0)
    assert row["delivered_s"] == 5.0


def test_frozen_estimate_forecasts_at_stage_ends_not_control_ticks():
    config = GreyBoxMPCConfig(T_amb=20.0)
    state = np.array([0.0] * 8 + [20.0, 0.0])
    q = np.array([0.0, 0.7, 0.7])
    forecast = _forecast(config, state, 120.0, 0.0, 0.3, q)
    assert forecast[:2] == pytest.approx([68.0, 68.0])
    assert forecast[2] > forecast[1]
    assert _peak(forecast, 25)["after_s"] == 75
    assert _peak(forecast[::-1], 25)["rise_f"] == 0.0
    assert _forecast(config, state, 120.0, 0.0, 0.3, np.zeros(3)) == pytest.approx([68.0] * 4)


def test_pulse_replay_preserves_timing_instead_of_smoothing_or_clipping():
    config = GreyBoxMPCConfig(T_amb=20.0, theta=100.0)
    state = np.array([0.0] * 8 + [20.0, 0.0])
    front = np.r_[np.ones(10), np.zeros(15)]
    back = front[::-1]
    common = config, state, 120.0, 0.0, 0.3
    early = _forecast(*common, front / 0.9, per_second=True)
    late = _forecast(*common, back / 0.9, per_second=True)
    assert early[-1] > late[-1]
    assert late[:16] == pytest.approx([68.0] * 16)
    # With constant input, only RK4 truncation error distinguishes the grids.
    dense = _forecast(*common, np.ones(100) / 0.9, per_second=True)
    coarse = _forecast(*common, np.ones(4) / 0.9)
    assert dense[::25] == pytest.approx(coarse, abs=0.002)
