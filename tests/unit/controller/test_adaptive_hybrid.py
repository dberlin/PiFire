import pytest

from common.control_trace import ControllerType
from controller.adaptive_hybrid import Controller
from controller.applied_output import AppliedOutput, FrameFeedbackDisposition, OutputSource
from controller.hybrid_control import HybridMPC, TrimmedHybridMPC, default_profiles
from controller.runtime.clock import ManualClock
from controller.runtime.runner import SyncControllerRunner, build_runner
from tests.characterization.fixtures import base_control, base_settings
from tools.experiments.controller_matrix import Scenario, run_scenario


def _delivered(t, ratio, *, disposition=FrameFeedbackDisposition.COMPLETE):
    return AppliedOutput(
        ratio=ratio,
        requested=0.9,
        source=OutputSource.CONTROLLER,
        timestamp=t,
        feedback_disposition=disposition,
        sample_complete=disposition is FrameFeedbackDisposition.COMPLETE,
    )


@pytest.mark.parametrize("trim", [False, True])
def test_controller_tracks_benchmarked_policy_only_on_real_frame_boundaries(trim):
    config = {"plateau_trim": True} if trim else {}
    core = Controller(config, "F", {"u_max": 0.8})
    core.set_target(212)
    policy = TrimmedHybridMPC if trim else HybridMPC
    reference = policy(default_profiles(), ambient_c=20, maximum=0.8)
    for frame, delivered in enumerate((0, 0.7, 0, 0, 0.1, 0.2, 0.1, 0, 0, 0, 0), start=1):
        assert core.update(203) == pytest.approx(reference.request(95, 100))
        core.set_output(_delivered(20 * frame - 2, 1, disposition=FrameFeedbackDisposition.PROGRESS))
        for _ in range(3):
            assert core.update(203) == pytest.approx(reference.refresh(95, 100))
        report = _delivered(20 * frame, delivered)
        core.set_output(report)
        reference.observe_delivery(delivered)
    assert (core.get_status()["trim_c"] > 0) is trim


def test_duplicate_completion_does_not_advance_or_replace_delivery_and_discard_restarts_observer():
    core = Controller({}, "C", {"u_max": 0.8})
    core.set_target(100)
    core.update(90)
    core.set_output(_delivered(20, 0.25))
    core.update(91)
    core.set_output(_delivered(20, 0.8))
    assert core.get_status()["delivered_duty"] == 0.25
    core.set_output(_delivered(30, 0, disposition=FrameFeedbackDisposition.DISCARDED))
    assert core.get_status()["delivered_duty"] is None
    reference = HybridMPC(default_profiles(), ambient_c=20, maximum=0.8)
    assert core.update(94) == pytest.approx(reference.request(94, 100))


def test_running_hold_can_switch_to_hybrid_without_falling_back_or_restarting():
    settings = base_settings()
    control = base_control(mode="Hold")
    control["primary_setpoint"] = 400
    clock = ManualClock()
    runner, status = build_runner(settings, control, clock=clock)
    assert status == "Active" and isinstance(runner, SyncControllerRunner)
    try:
        settings["controller"]["selected"] = "adaptive_hybrid"
        settings["cycle_data"]["u_max"] = 0.6
        assert runner.reconfigure(settings, control) == "Active"
        assert runner.controller_type() is ControllerType.ADAPTIVE_HYBRID
        result = runner.latest_from(100.0)
        assert result.allocation is not None
        assert 0 < result.cycle_ratio == result.allocation.auger_duty <= 0.6
        assert result.allocation.u_max == 0.6
        assert result.fan is None
        assert result.learning is not None
        assert runner.get_model_snapshot() is None
        assert runner.controller_state()["role_generation"] == 0
        runner.set_target(180)
        assert runner.latest_from(250).cycle_ratio == 0
        runner.set_target(400)
        runner.set_safety_ceiling_c(100)
        assert runner.latest_from(212).cycle_ratio == 0
    finally:
        runner.stop()


def test_trim_is_reset_by_manual_takeover_and_invalid_measurements_do_not_feed():
    core = Controller({"plateau_trim": True}, "C", {"u_max": 0.9})
    core.set_target(100)
    for t in range(20, 161, 20):
        core.update(96)
        core.set_output(_delivered(t, 0.1))
    assert core.get_status()["trim_c"] > 0
    core.set_output(AppliedOutput(1.0, OutputSource.MANUAL_OVERRIDE, 161))
    assert core.get_status()["trim_c"] == 0
    assert core.update(float("nan")) == 0
    assert core.trace_allocation().auger_duty == 0
    assert core.update(25) > 0


def test_hybrid_pwm_uses_the_mpc_load_axis_even_when_auger_is_limited():
    core = Controller({"enable_fan_input": True, "fan_min_pct": 40, "fan_max_pct": 90}, "C", {"u_max": 0.6})
    core.set_target(150)
    assert core.commands_fan()
    for current in (30, 149, 240):
        duty = core.update(current)
        allocation = core.trace_allocation()
        assert allocation is not None
        assert allocation.fan_duty == pytest.approx(40 + 50 * duty / 0.6)


def test_simulator_applies_hybrid_pwm_and_returns_the_integral_not_the_final_request():
    from controller.grill_sim import GrillSim

    class RecordingGrill(GrillSim):
        def step(self, auger_on, fan_frac, lid_open=False):
            delivered.append(fan_frac)
            return super().step(auger_on, fan_frac, lid_open)

    delivered, feedback = [], []

    def setup(core):
        apply = core.set_output

        def record(output):
            if output.sample_complete:
                feedback.append(output.actual_fan_duty)
            apply(output)

        core.set_output = record

    run_scenario(
        "adaptive_hybrid",
        Scenario("pwm-step", duration_s=60, setpoints=[(0, 400), (9, 50)]),
        plant=RecordingGrill(seed=1),
        seed=1,
        config={"enable_fan_input": True, "fan_min_pct": 40, "fan_max_pct": 90},
        core_setup=setup,
    )
    assert min(delivered) == pytest.approx(0.4)
    assert max(delivered) == pytest.approx(0.9)
    assert feedback == pytest.approx([sum(delivered[i : i + 20]) / 20 for i in range(0, 60, 20)])


def test_production_comparison_closes_frames_instead_of_replaying_requested_fuel():
    observed = []
    run_scenario(
        "adaptive_hybrid",
        Scenario("hybrid-delivery", duration_s=60, setpoints=[(0, 350)]),
        seed=1,
        core_setup=observed.append,
        output_transform=lambda _: 0.1,
    )
    assert observed[0].get_status()["delivered_duty"] == pytest.approx(0.1)
