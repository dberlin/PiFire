from dataclasses import replace

import pytest

from common.control_trace import ResultStaleState
from common.modes import StatusState
from common.sear import thermistors_only
from controller.applied_output import OutputSource
from controller.runtime.transitions import over_max_temp_guard
from tests.fakes.runner import FakeControllerRunner
from tests.unit.runtime.conftest import _output


def _running(hold_cycle, *, dc=False, maximum=0.9):
    result = replace(
        _output(0.0),
        revision=1,
        solve_start_monotonic=0.1,
        solve_end_monotonic=0.2,
        solve_duration_seconds=0.1,
        completed_wall_time=0.2,
    )
    runner = FakeControllerRunner(period=0.5).script([result])
    hold = hold_cycle(runner, dc_fan=dc, cycle_data_extra={"u_max": maximum})
    hold.setup()
    hold.control.update(status=StatusState.ACTIVE, updated=False, cook_id="hold-test-cook")
    return hold, runner


def _tick(hold, now, temp):
    hold.ctx.clock.advance(now - hold.ctx.clock.monotonic())
    hold.on_tick(now, temp, hold.grill.get_output_status())
    return hold.grill.get_output_status()["auger"]


@pytest.mark.parametrize(("units", "at_target", "trip"), [("F", 650, 800), ("C", 343, 427)])
def test_max_feed_to_sear_target_only_and_restores_hold(hold_cycle, units, at_target, trip):
    hold, runner = _running(hold_cycle)
    hold.settings["globals"]["units"] = units
    hold.settings["safety"]["maxtemp"] = 550 if units == "F" else 288
    saved = hold.settings["safety"]["maxtemp"]
    assert not _tick(hold, 1.0, 200)
    hold.control["sear"] = True
    assert _tick(hold, 2.0, at_target - 1)
    assert runner.safety_ceiling_c == pytest.approx(427 if units == "C" else (800 - 32) / 1.8)
    assert not over_max_temp_guard(hold, None, hold.control, trip - 1, 2.0)
    assert over_max_temp_guard(hold, None, hold.control, trip, 2.0)
    assert not _tick(hold, 3.0, at_target)
    assert not _tick(hold, 4.0, at_target + 2)
    assert _tick(hold, 5.0, at_target - 2)
    hold.control["sear"] = False
    assert not _tick(hold, 6.0, 220)
    assert hold.control["primary_setpoint"] == runner.target == 225
    assert hold.settings["safety"]["maxtemp"] == saved
    assert over_max_temp_guard(hold, None, hold.control, at_target, 6.0)


def test_sear_preserves_pulse_limit_and_never_claims_controller_learning(hold_cycle):
    hold, runner = _running(hold_cycle, dc=True, maximum=0.6)
    hold.settings["pwm"]["max_duty_cycle"] = 85
    hold.control.update(sear=True, pwm_control=True, s_plus=True)
    hold.grill.fan_off()
    states = [_tick(hold, t, 225) for t in range(1, 22)]
    assert states == [True] * 12 + [False] * 8 + [True]
    outputs = hold.grill.get_output_status()
    assert outputs["fan"] and outputs["pwm"] == 85
    assert runner.observations
    observed = runner.observations[-1]
    assert observed.manual_override and not observed.continuous
    assert observed.output_source == OutputSource.MANUAL_OVERRIDE.value
    assert observed.delivered_on_s == pytest.approx(12)
    assert any(item.source == OutputSource.MANUAL_OVERRIDE for item in runner.applied)
    hold.teardown(225)
    assert hold.control["sear"] is False
    assert not hold.grill.get_output_status()["auger"]


def test_stale_sear_bit_cannot_raise_limit_for_a_transition_or_before_a_fresh_solve(hold_cycle):
    hold, runner = _running(hold_cycle)
    hold.control.update(sear=True, updated=True)
    assert over_max_temp_guard(hold, None, hold.control, 600, 1)
    hold.control["updated"] = False
    runner.script([])
    assert not _tick(hold, 1, 210)
    assert not _tick(hold, 2, 210)


def test_sear_honors_manual_fan_and_auger_off(hold_cycle):
    hold, _ = _running(hold_cycle)
    hold.control["sear"] = True
    hold.state.manual_override.update(fan=9, auger=9)
    hold.grill.fan_off()
    assert not _tick(hold, 1, 210)
    assert not hold.grill.get_output_status()["fan"]


def test_sear_does_not_reenable_lid_pause_or_stale_output(hold_cycle):
    hold, runner = _running(hold_cycle)
    hold.control["sear"] = True
    assert _tick(hold, 1.0, 225)
    hold.control["lid_open_toggle"] = True
    assert not _tick(hold, 2.0, 225)
    assert not hold.grill.get_output_status()["fan"]
    assert not _tick(hold, 3.0, 225)
    hold.control["lid_open_toggle"] = True
    _tick(hold, 4.0, 225)
    assert _tick(hold, 5.0, 225)
    latest = runner.latest()
    assert latest is not None
    runner.script([replace(latest, revision=2, stale_state=ResultStaleState.STALE)])
    assert not _tick(hold, 6.0, 225)


@pytest.mark.parametrize(
    "module", ["thermoworks_cloud", "max31856_adafruit", "mcp9600_adafruit", "max31865", "unknown"]
)
def test_only_known_thermistor_installations_get_the_notice(module):
    device = {"device": "adc", "module_filename": "ads1115"}
    probe = {"device": "adc", "enabled": True, "profile": {"B": 0.0002}}
    mapping = {"probe_devices": [device], "probe_info": [probe]}
    settings = {"probe_settings": {"probe_map": mapping}}
    assert thermistors_only(settings)
    mapping["probe_devices"].append({"device": "other", "module_filename": module})
    mapping["probe_info"].append({"device": "other", "enabled": True})
    assert not thermistors_only(settings)
    mapping["probe_info"][-1]["enabled"] = False
    assert thermistors_only(settings)
    probe["profile"]["B"] = -0.01  # PT-1000 RTD on the same ADC.
    assert not thermistors_only(settings)
    assert not thermistors_only({})
