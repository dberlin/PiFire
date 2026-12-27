import subprocess
import sys
from types import SimpleNamespace

import pytest

import controller.mpc as mpc_module
import controller.mpc_core as mpc_core_module
from controller.acados import GreyBoxMPCConfig
from controller.mpc_config import DEFAULT_MPC_CONFIG, normalize_config
from tests.unit.mpc._solver_fixtures import CYCLE, _config, _Estimator, _Solver


@pytest.mark.parametrize("horizon", [5, 12, 24])
def test_live_build_maps_every_native_configuration_value(monkeypatch, horizon):
    _Solver.created.clear()
    monkeypatch.setattr(mpc_core_module, "GreyBoxEKF", _Estimator)
    monkeypatch.setattr(mpc_core_module, "AcadosGreyBoxMPC", _Solver)

    controller = mpc_module.Controller(_config(n_horizon=horizon), "C", dict(CYCLE))

    assert len(_Solver.created) == 1
    native = _Solver.created[0].config
    unresolved_s = max(0.0, 62.0 - horizon * 25.0 / 3.0)
    weight = 2.25 * (390.0 / 410.0) ** 2 * (25.0**2 / 12.0 + unresolved_s**2)
    assert native == GreyBoxMPCConfig(
        C_c=410.0,
        h_amb=0.65,
        T_amb=18.0,
        theta=62.0,
        K_Q=390.0,
        sigma=1.1e-9,
        horizon_steps=horizon,
        delay_states=8,
        state_size=10,
        timestep_s=25.0,
        temperature_weight=2.25,
        terminal_weight=2.25,
        move_weight=0.35,
        residual_weight=weight,
        max_iterations=10,
    )
    assert controller.estimator.kwargs == {
        "C_c": 410.0,
        "h_amb": 0.65,
        "T_amb": 18.0,
        "t_step": 3.5,
        "q_temp": 0.02,
        "q_dist": 0.07,
        "r_meas": 0.05,
        "theta": 62.0,
        "n_delay": 8,
        "K_Q": 390.0,
        "sigma": 1.1e-9,
    }
    assert controller.mpc is _Solver.created[0]


def test_kf_is_the_only_alternate_estimator_and_keeps_control_cadence(monkeypatch):
    seen = []

    def build_kf(**kwargs):
        seen.append(kwargs)
        return _Estimator(**kwargs)

    monkeypatch.setattr(mpc_core_module, "GreyBoxKF", build_kf)
    monkeypatch.setattr(mpc_core_module, "AcadosGreyBoxMPC", _Solver)
    controller = mpc_module.Controller(_config(estimator="kf"), "C", dict(CYCLE))

    assert len(seen) == 1
    assert seen[0]["t_step"] == 3.5
    assert seen[0]["n_delay"] == 8
    assert "sigma" not in seen[0]
    controller.close()


def test_transport_delay_beyond_the_prediction_window_increases_reliance_on_equilibrium():
    def penalty(theta, gain):
        settings = _config(C_c=2000.0, K_Q=gain, theta=theta, n_horizon=24, Q_w=1.0)
        return mpc_core_module.MpcCore.native_configuration(normalize_config(settings)).residual_weight

    covered = penalty(180.0, 400.0)
    assert 0 < covered < penalty(270.0, 400.0) < penalty(270.0, 600.0)
    assert penalty(180.0, 800.0) == pytest.approx(4 * covered)
    assert penalty(600.0, 800.0) == penalty(700.0, 800.0)


@pytest.mark.parametrize("move_weight", [0.0, 0.1])
def test_equilibrium_still_tracks_the_target_without_a_temperature_cost(move_weight):
    settings = normalize_config(_config(Q_w=0.0, R_dQ=move_weight))
    native = mpc_core_module.MpcCore.native_configuration(settings)
    assert native.temperature_weight == native.terminal_weight == 0.0
    assert native.move_weight == move_weight
    assert native.residual_weight == pytest.approx((390.0 / 410.0) ** 2 * 25.0**2 / 12.0)


@pytest.mark.parametrize("tracking", [0.0, 2.5])
@pytest.mark.parametrize("delay", [180.0, 270.0])
def test_forecast_uncertainty_moves_only_timing_cost_to_feed_changes(tracking, delay):
    settings = _config(C_c=2000.0, K_Q=400.0, theta=delay, n_horizon=24, Q_w=tracking, R_dQ=0.7)
    nominal = mpc_core_module.MpcCore.native_configuration(normalize_config(settings))
    settings["fit_forecast_mse_c2"] = (5 / 1.8) ** 2
    learned = mpc_core_module.MpcCore.native_configuration(normalize_config(settings))
    half_timing = (tracking or 1.0) * (400 / 2000) ** 2 * 25**2 / 24
    assert learned.move_weight == pytest.approx(0.7 + half_timing)
    assert learned.residual_weight == pytest.approx(nominal.residual_weight - half_timing)
    assert learned.temperature_weight == learned.terminal_weight == tracking


def test_positive_transfer_cannot_mask_negative_configured_move_weight():
    settings = _config(C_c=2000.0, K_Q=400.0, theta=180.0, R_dQ=-0.1, fit_forecast_mse_c2=(5 / 1.8) ** 2)
    with pytest.raises(ValueError, match="move_weight"):
        mpc_core_module.MpcCore.native_configuration(normalize_config(settings))


def test_neutral_calibration_metadata_keeps_older_learning_identity():
    assert normalize_config(_config(fit_forecast_mse_c2=0.0)) == normalize_config(_config())


@pytest.mark.parametrize("invalid", [-1.0, float("inf"), float("nan"), True, "0.5"])
def test_pasted_prediction_error_must_be_nonnegative_and_finite(invalid):
    with pytest.raises((TypeError, ValueError), match="fit_forecast_mse_c2"):
        mpc_core_module.MpcCore.native_configuration(normalize_config(_config(fit_forecast_mse_c2=invalid)))


def test_fresh_default_model_has_no_residual_regularization(monkeypatch):
    _Solver.created.clear()
    monkeypatch.setattr(mpc_core_module, "AcadosGreyBoxMPC", _Solver)
    controller = mpc_module.Controller(dict(DEFAULT_MPC_CONFIG), "C", dict(CYCLE))
    assert controller.mpc.config.residual_weight == 0.0
    controller.close()


def test_loading_the_live_mpc_module_does_not_import_retired_policy_stacks():
    code = """
import builtins

forbidden = (
    "do_mpc",
    "casadi",
    "controller.mpc_net",
    "controller.linear_mpc.state_space",
    "controller.linear_mpc.policy",
)
original_import = builtins.__import__

def guarded_import(name, *args, **kwargs):
    if any(name == item or name.startswith(item + ".") for item in forbidden):
        raise AssertionError(f"retired live import: {name}")
    return original_import(name, *args, **kwargs)

builtins.__import__ = guarded_import
import controller.mpc
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_snapshot_codec_is_not_reexported_from_the_live_controller_module():
    retired_exports = (
        "GreySnapshotInvalid",
        "migrate_grey_learning_snapshot",
        "normalize_grey_parameters",
        "GREY_BOX_KIND",
        "MODEL_PARAM_KEYS",
    )

    assert all(not hasattr(mpc_module, name) for name in retired_exports)
