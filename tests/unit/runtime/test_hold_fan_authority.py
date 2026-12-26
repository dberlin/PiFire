"""A controller may only own the fan when its command can reach the hardware."""

import logging

import pytest

import controller.runtime.runner as runner_module
from common.control_trace import ActuationMode, SafetyEventType, TraceEventKind
from common.controller_model_state import ControllerModelStore
from common.persistence.learning_trajectory import LearningTrajectoryRepository
from controller.mpc_calibration import CalibrationCommand
from controller.runtime.actuation_delivery import ActuationDeliveryJournal, DeliveredGrillPlatform
from controller.runtime.clock import ManualClock
from controller.runtime.learning_trajectory import LearningTrajectoryRuntime
from controller.runtime.model_persistence import ModelPersistenceWorker
from controller.runtime.runner import SyncControllerRunner, build_runner
from tests.fakes.runner import FakeControllerRunner


def _grant(hold, *, dc_fan, pwm_control):
    hold.settings["platform"]["dc_fan"] = dc_fan
    hold.control["pwm_control"] = pwm_control


@pytest.fixture
def hybrid_hold(ds, hold_cycle, monkeypatch, request):
    def build(*, dc_fan=True, pwm_control=True):
        clock = ManualClock(wall_start=1_700_000_000.0, monotonic_start=100.0)
        hold = hold_cycle(None, controller="adaptive_hybrid", dc_fan=dc_fan, clock=clock)
        monkeypatch.setattr(runner_module, "build_runner", build_runner)
        hold.control.update(pwm_control=pwm_control, cook_id="hybrid-fan")
        hold.settings["controller"]["config"]["mpc"].update(enable_fan_input=True, fan_min_pct=35, fan_max_pct=45)
        hold.settings["pwm"].update(
            min_duty_cycle=50,
            max_duty_cycle=85,
            temp_range_list=[100],
            profiles=[{"duty_cycle": 71}],
            update_time=0,
        )
        hold.ctx.store._settings = hold.settings
        journal = ActuationDeliveryJournal(
            monotonic_clock=lambda: round(clock.monotonic() * 1_000),
            wall_clock=lambda: round(clock.wall_time() * 1_000),
        )
        hold.grill = DeliveredGrillPlatform(hold.grill, journal=journal, readback_authoritative=True)
        hold.setup()
        request.addfinalizer(lambda: hold.teardown(220.0, acquired_at_s=None))
        assert isinstance(hold._runner, SyncControllerRunner)
        return hold

    return build


def _tick(hold, *, elapsed=2.0, temperature=220.0):
    hold.ctx.clock.advance(elapsed)
    hold.on_tick(hold.ctx.clock.monotonic(), temperature, hold.grill.get_output_status())


def test_hybrid_controls_pwm_and_restores_profile_on_shared_settings_change(hybrid_hold):
    hold = hybrid_hold()
    _tick(hold)
    assert hold.state.controller.controls_fan
    assert 35 <= hold.state.controller.pulse_requested_fan_duty <= 45
    assert hold.grill.get_output_status()["pwm"] == hold.control["duty_cycle"] == 50
    context = hold._trace_session_context()
    assert context.fan_authority
    assert (context.fan_min_duty, context.fan_max_duty) == (35, 45)
    assert context.controller_config["enable_fan_input"] is True
    assert "estimator" not in context.controller_config

    # A PWM readback change between solves must not persist until the next solve.
    revision = hold.state.controller.pulse_result_revision
    hold.grill.set_duty_cycle(82)
    _tick(hold, elapsed=0.25)
    assert hold.state.controller.pulse_result_revision == revision
    assert hold.grill.get_output_status()["pwm"] == 50

    hold.ctx.store._settings["controller"]["config"]["mpc"]["enable_fan_input"] = False
    hold.settings = hold.ctx.store.read_settings()
    hold.on_settings_reload()
    _tick(hold)
    assert not hold.state.controller.controls_fan
    assert hold.grill.get_output_status()["pwm"] == 71
    assert hold._trace_session_context().controller_config["enable_fan_input"] is False

    hold.ctx.store._settings["controller"]["config"]["mpc"].update(
        enable_fan_input=True, fan_min_pct=90, fan_max_pct=95
    )
    hold.control["controller_update"] = True
    _tick(hold)
    assert hold.state.controller.controls_fan
    assert hold.grill.get_output_status()["pwm"] == 85
    assert hold._trace_session_context().fan_min_duty == 90


@pytest.mark.parametrize(("dc_fan", "pwm_control"), [(False, True), (True, False)])
def test_hybrid_cannot_drive_pwm_without_hardware_authority(hybrid_hold, dc_fan, pwm_control):
    hold = hybrid_hold(dc_fan=dc_fan, pwm_control=pwm_control)
    _tick(hold)
    assert not hold.state.controller.controls_fan
    assert hold.grill.get_output_status()["fan"]
    if dc_fan:
        assert hold.grill.get_output_status()["pwm"] == 85
    else:
        assert not any(name == "set_duty_cycle" for name, _ in hold.grill.calls)


@pytest.mark.parametrize("manual", ["fan", "pwm"])
def test_hybrid_respects_manual_fan_until_release_and_never_restarts_under_open_lid(hybrid_hold, manual):
    hold = hybrid_hold()
    _tick(hold, temperature=225.0)
    hold.state.manual_override[manual] = hold.ctx.clock.monotonic() + 3
    if manual == "fan":
        hold.grill.fan_off()
    else:
        hold.grill.set_duty_cycle(78)
    _tick(hold)
    status = hold.grill.get_output_status()
    assert status["fan"] is (manual != "fan")
    if manual == "pwm":
        assert status["pwm"] == 78
    _tick(hold)
    assert hold.grill.get_output_status()["fan"]
    assert hold.grill.get_output_status()["pwm"] == 50

    hold.settings["cycle_data"].update(LidOpenDetectEnabled=True, LidOpenThreshold=10)
    _tick(hold, temperature=150.0)
    assert hold.state.lid.open_detected
    assert not hold.grill.get_output_status()["fan"]
    _tick(hold, temperature=150.0)
    assert not hold.grill.get_output_status()["fan"]


def test_hybrid_releases_and_reclaims_fan_when_pwm_control_changes(hybrid_hold):
    hold = hybrid_hold()
    _tick(hold)
    hold.control["pwm_control"] = False
    _tick(hold, elapsed=0.25)
    assert not hold.state.controller.controls_fan
    assert hold.grill.get_output_status()["pwm"] == 85
    hold.control["pwm_control"] = True
    _tick(hold, elapsed=0.25)
    assert hold.state.controller.controls_fan
    assert hold.grill.get_output_status()["pwm"] == 50


def test_hybrid_fan_driver_failure_is_not_mistaken_for_delivery(hybrid_hold, monkeypatch):
    hold = hybrid_hold()

    def fail(_duty):
        raise OSError("PWM driver failure")

    with monkeypatch.context() as patch:
        patch.setattr(hold.grill._platform, "set_duty_cycle", fail)
        with pytest.raises(OSError, match="PWM driver failure"):
            _tick(hold)
    assert hold.grill.get_output_status()["pwm"] == 100
    _tick(hold, elapsed=0.25)
    assert hold.grill.get_output_status()["pwm"] == 50
    _tick(hold, elapsed=0.25)
    assert hold.grill.journal.mean_fan_duty(102_000, 102_250) is None
    assert hold.grill.journal.mean_fan_duty(102_250, 102_500) == 50


@pytest.mark.parametrize("manual", ["fan", "pwm"])
def test_hybrid_rejects_every_manual_air_frame_through_release(hybrid_hold, monkeypatch, manual):
    hold = hybrid_hold()
    hold.settings["safety"].update(allow_manual_changes=True, manual_override_time=24)
    observations = []
    interventions = []
    record = hold._control_trace.record

    def capture(kind, payload, timestamp_ms):
        if kind is TraceEventKind.MODEL_OBSERVATION:
            observations.append(payload)
        elif kind is TraceEventKind.SAFETY_EVENT and payload.manual_fan:
            interventions.append((payload.event, payload.monotonic_ms))
        return record(kind, payload, timestamp_ms)

    monkeypatch.setattr(hold._control_trace, "record", capture)
    for second in range(1, 65):
        if second == 5:
            hold.control["manual"].update(change=manual, output=False, pwm=74)
            hold._apply_manual_overrides(hold.control, hold.ctx.clock.monotonic(), hold.grill.get_output_status())
        if manual == "pwm" and second == 41:
            # The release frame closes before its post-boundary sample arrives.
            # Its manual history must survive deferred observation publication.
            hold.ctx.clock.advance(1.0)
            now = hold.ctx.clock.monotonic()
            hold.on_tick(now, 220.0, hold.grill.get_output_status(), acquired_at_s=now - 0.1)
        else:
            _tick(hold, elapsed=1.0)

    assert interventions == [(SafetyEventType.MANUAL_TAKEOVER, 104_000), (SafetyEventType.MANUAL_RELEASE, 129_000)]
    assert [(frame.manual_override, frame.eligible) for frame in observations] == [
        (True, False),
        (True, False),
        (False, True),
    ]
    assert [frame.rejection_reasons for frame in observations[:2]] == [("manual",), ("manual",)]


@pytest.mark.parametrize(
    ("chip", "minimum", "quantized"),
    [("emc2301", 50, 128 / 255 * 100), ("emc2101", 48, 50.0)],
)
def test_hybrid_repairs_lost_pwm_write_but_not_normal_quantization(hybrid_hold, monkeypatch, chip, minimum, quantized):
    hold = hybrid_hold()
    hold.settings["pwm"]["min_duty_cycle"] = minimum
    driver = hold.grill._platform
    driver.chip = chip
    driver.frequency = 25_000
    actual = {"fan": True, "auger": False, "pwm": 80.0}
    monkeypatch.setattr(driver, "get_output_readback", lambda: dict(actual), raising=False)
    _tick(hold)
    assert driver.get_output_status()["pwm"] == minimum
    driver.calls.clear()

    _tick(hold, elapsed=0.25)
    assert ("set_duty_cycle", (minimum,)) in driver.calls
    driver.calls.clear()
    actual["pwm"] = quantized
    _tick(hold, elapsed=0.25)
    assert not any(name == "set_duty_cycle" for name, _ in driver.calls)

    del actual["pwm"]
    _tick(hold, elapsed=0.25)
    assert not any(name == "set_duty_cycle" for name, _ in driver.calls)
    actual["pwm"] = 80.0
    _tick(hold, elapsed=0.25)
    assert ("set_duty_cycle", (minimum,)) in driver.calls
    assert hold.grill.journal.mean_fan_duty(102_750, 103_000) is None


def test_hybrid_readback_fault_does_not_invent_an_off_fan_or_block_the_next_command(hybrid_hold, monkeypatch):
    hold = hybrid_hold()
    _tick(hold)
    driver = hold.grill._platform
    driver.calls.clear()

    def unavailable():
        raise OSError("relay read failed")

    monkeypatch.setattr(driver, "get_output_readback", unavailable, raising=False)
    _tick(hold, elapsed=0.25)
    assert not any(name in ("fan_on", "set_duty_cycle") for name, _ in driver.calls)
    hold.settings["pwm"]["min_duty_cycle"] = 60
    _tick(hold, elapsed=0.25)
    assert driver.get_output_status()["pwm"] == 60
    assert hold.grill.journal.mean_fan_duty(102_250, 102_500) is None


@pytest.mark.parametrize("source", ["pid", "pid_sp"])
def test_passive_hybrid_withholds_manual_pwm_attestation_without_losing_native_frames(
    ds, hold_cycle, monkeypatch, source
):
    clock = ManualClock(wall_start=1_700_000_000.0, monotonic_start=100.0)
    hold = hold_cycle(None, controller=source, dc_fan=True, clock=clock, bind_learning_inputs=False)
    monkeypatch.setattr(runner_module, "build_runner", build_runner)
    hold.control.update(cook_id=f"manual-air-{source}", pwm_control=True)
    hold.settings["safety"].update(allow_manual_changes=True, manual_override_time=24)
    journal = ActuationDeliveryJournal(
        monotonic_clock=lambda: round(clock.monotonic() * 1_000),
        wall_clock=lambda: round(clock.wall_time() * 1_000),
    )
    hold.grill = DeliveredGrillPlatform(hold.grill, journal=journal, readback_authoritative=True)
    repository = LearningTrajectoryRepository()
    worker = ModelPersistenceWorker(ControllerModelStore(), hold.ctx.event_log, trajectory_repository=repository)
    hold.ctx.trajectory_repository = repository
    hold.ctx.model_persistence = worker
    trajectory = LearningTrajectoryRuntime(journal, worker)
    hold.ctx.learning_trajectory = trajectory
    hold._emit_trajectory_mode_entered(*hold._trajectory_clock_pair())
    hold.setup()
    try:
        # The initial two PID frames precede the first latched result. Start
        # manual air after an independently verified controller frame.
        for second in range(0, 126, 2):
            now = clock.monotonic()
            if second == 64:
                hold.control["manual"].update(change="pwm", pwm=67)
                hold._apply_manual_overrides(hold.control, now, hold.grill.get_output_status())
            hold._emit_trajectory_temperature({"primary": {"pit": 220.0}}, 220.0, *hold._trajectory_clock_pair())
            hold.on_tick(now, 220.0, hold.grill.get_output_status())
            if second % 20 == 2:
                assert trajectory.barrier()
            clock.advance(2.0)
        partition = hold._trajectory_mode_event(0, 0).fit_partition_digest
    finally:
        try:
            hold.teardown(220.0, acquired_at_s=clock.monotonic())
        finally:
            worker.close()

    corpus = repository.snapshot_fit_corpus(partition)
    frames = [frame for segment in corpus.segments for frame in segment.scored_hold_frames]
    assert [(frame.monotonic_end_ms, frame.independent_readback) for frame in frames] == [
        (160_000, True),
        (180_000, False),
        (200_000, False),
        (220_000, True),
    ]
    assert all(frame.chamber_temperature_c == pytest.approx((220.0 - 32) / 1.8) for frame in frames)


def test_ownership_is_granted_when_the_command_can_reach_the_fan(hold_cycle):
    runner = FakeControllerRunner(period=0.01, commands_fan=True, actuation_mode=ActuationMode.FRAMED_PULSE)
    hold = hold_cycle(runner, controller="mpc", dc_fan=True)
    _grant(hold, dc_fan=True, pwm_control=True)
    hold.setup()
    assert hold.state.controller.controls_fan is True

    runner.request_calibration(CalibrationCommand("start", 1, 20.0, "configured", True, True))
    assert hold.state.controller.controls_fan is True


@pytest.mark.parametrize("takeover", ["pwm_control", "fan", "pwm"])
def test_mpc_stops_using_startup_air_forecast_after_ownership_change(hold_cycle, takeover):
    runner = FakeControllerRunner(period=5, commands_fan=True, actuation_mode=ActuationMode.FRAMED_PULSE)
    hold = hold_cycle(runner, controller="mpc", dc_fan=True)
    _grant(hold, dc_fan=True, pwm_control=True)
    hold.setup()

    def submit_probe():
        hold.ctx.clock.advance(2.0)
        now = hold.ctx.clock.monotonic()
        hold.on_tick(now, 180.0, hold.grill.get_output_status(), acquired_at_s=now - 0.2)
        return now - 0.2

    try:
        measured = submit_probe()
        assert runner.acquired_at_s == measured
        if takeover == "pwm_control":
            hold.control["pwm_control"] = False
        else:
            hold.state.manual_override[takeover] = hold.ctx.clock.monotonic() + 3
        submit_probe()
        assert runner.acquired_at_s is None
        hold.control["pwm_control"] = True
        submit_probe()
        assert runner.acquired_at_s is None
        assert runner.submitted_temps[-1] == 180.0
    finally:
        hold.teardown(180.0, acquired_at_s=None)


def test_ownership_is_refused_when_pwm_control_is_off(hold_cycle):
    runner = FakeControllerRunner(period=0.01, commands_fan=True, actuation_mode=ActuationMode.FRAMED_PULSE)
    hold = hold_cycle(runner, controller="mpc", dc_fan=True)
    _grant(hold, dc_fan=True, pwm_control=False)
    hold.setup()
    # False, not True: the claim would suppress the temp-profile and fan-assist
    # paths, leaving nothing at all able to move the fan.
    assert hold.state.controller.controls_fan is False


def test_refusing_ownership_logs_an_error_naming_the_controller(hold_cycle, caplog):
    runner = FakeControllerRunner(period=0.01, commands_fan=True, actuation_mode=ActuationMode.FRAMED_PULSE)
    hold = hold_cycle(runner, controller="mpc", dc_fan=True)
    _grant(hold, dc_fan=True, pwm_control=False)
    with caplog.at_level(logging.ERROR):
        hold.setup()
    errors = [r.message for r in caplog.records if r.levelno == logging.ERROR]
    assert any("mpc" in m and "PWM" in m for m in errors)


def test_a_controller_that_does_not_command_the_fan_logs_nothing(hold_cycle, caplog):
    runner = FakeControllerRunner(period=0.01, commands_fan=False)
    hold = hold_cycle(runner, controller="pid_sp", dc_fan=True)
    _grant(hold, dc_fan=True, pwm_control=False)
    with caplog.at_level(logging.ERROR):
        hold.setup()
    assert hold.state.controller.controls_fan is False
    assert [r for r in caplog.records if r.levelno == logging.ERROR] == []


def test_hold_without_a_controller_remains_safe_and_reports_no_pulse(
    hold_cycle,
) -> None:
    hold = hold_cycle(None, controller="pid_sp")

    hold.setup()
    hold._on_safety_event("temperature_guard", 1.0)
    status_after_event = hold.status_fragment()
    output_after_event = hold.grill.get_output_status()
    hold.teardown(200.0, acquired_at_s=None)

    assert "pulse" not in status_after_event
    assert output_after_event["auger"] is False
    assert output_after_event["power"] is True
    assert hold.state.controller.controls_fan is False
    assert hold.grill.get_output_status() == {
        "dc_fan": False,
        "auger": False,
        "fan": False,
        "igniter": False,
        "power": False,
    }


def test_non_pwm_hold_tick_accepts_status_without_pwm_keys_after_manual_release(
    hold_cycle,
) -> None:
    runner = FakeControllerRunner(period=999, commands_fan=False)
    hold = hold_cycle(runner, controller="pid_sp")
    _grant(hold, dc_fan=False, pwm_control=False)
    hold.setup()
    hold._last_now = 1.0
    hold._last_ptemp = 220.0
    hold._on_manual_output("auger", True)
    hold.state.manual_override["auger"] = 1.0
    hold.grill._status.pop("pwm", None)
    hold.grill._status.pop("frequency", None)
    status = hold.grill.get_output_status()

    hold.on_tick(2.0, 220.0, status)

    assert hold.state.manual_override["auger"] == 0
    assert "pwm" not in hold.grill.get_output_status()
    assert all(name != "set_duty_cycle" for name, _args in hold.grill.calls)


def test_temperature_profile_updates_unowned_dc_fan_duty(
    hold_cycle,
) -> None:
    runner = FakeControllerRunner(period=999, commands_fan=False)
    hold = hold_cycle(runner, controller="pid_sp", dc_fan=True)
    _grant(hold, dc_fan=True, pwm_control=True)
    hold.settings["pwm"]["temp_range_list"] = [100.0]
    hold.settings["pwm"]["profiles"] = [{"duty_cycle": 42}]
    hold.setup()
    hold.control["duty_cycle"] = 17

    hold.on_tick(100.0, 220.0, hold.grill.get_output_status())

    assert hold.control["duty_cycle"] == 42
    assert hold.state.fan.update_time == 100.0


def test_empty_temperature_profile_preserves_existing_dc_fan_duty(
    hold_cycle,
) -> None:
    runner = FakeControllerRunner(period=999, commands_fan=False)
    hold = hold_cycle(runner, controller="pid_sp", dc_fan=True)
    _grant(hold, dc_fan=True, pwm_control=True)
    hold.settings["pwm"]["temp_range_list"] = []
    hold.settings["pwm"]["profiles"] = []
    hold.setup()
    hold.control["duty_cycle"] = 17

    hold.on_tick(100.0, 220.0, hold.grill.get_output_status())

    assert hold.control["duty_cycle"] == 17
    assert hold.state.fan.update_time == 100.0
