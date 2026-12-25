"""Structural test for `ControlMode.run()`'s shared skeleton: a trivial
subclass records every hook invocation and we assert the ORDER matches the
template method's sense -> health -> safety -> act -> publish contract:
setup -> setup_safety -> [loop: check_safety -> on_tick -> status_fragment
(only when the 0.5s publish gate fires, AFTER the merged on_tick) ->
should_exit] -> teardown.

This complements (does not replace) the characterization oracle in
tests/characterization/, which is the real behavior-preservation gate.
"""

import json
from dataclasses import replace

import pytest

import controller.runtime.modes.base as base_mode
from common.clock_domain import RuntimeClockDomain
from common.control_delta import control_delta
from controller.runtime.clock import ManualClock
from controller.runtime.context import ControllerContext, Devices
from controller.runtime.modes.base import ControlMode
from controller.runtime.modes.prime import PrimeMode
from controller.runtime.modes.startup import StartupMode
from controller.runtime.state import WorkCycleState
from controller.runtime.store import InMemoryStore
from probes.thermocouple_health import (
    ThermocoupleEvidence,
    ThermocoupleFault,
    ThermocoupleHealthReport,
    ThermocoupleHealthState,
)
from probes.thermocouple_inference import (
    ThermocoupleInferencePolicy,
    fuse_thermocouple_health,
)
from tests.characterization.fixtures import base_control, base_pellet_db, base_settings
from tests.fakes.clock import clock_stamp
from tests.fakes.distance import FakeDistance
from tests.fakes.grill import FakeGrillPlatform
from tests.fakes.notifier import FakeNotifier
from tests.fakes.probes import FakeProbes


class _RecordingMode(ControlMode):
    name = "Recording"

    def __init__(self, ctx, state):
        super().__init__(ctx, state)
        self.calls = []
        self.teardown_ptemps = []

    def setup(self):
        self.calls.append("setup")

    def setup_safety(self, ptemp):
        self.calls.append("setup_safety")
        return "Active"

    def on_tick(self, now, ptemp, current_output_status):
        self.calls.append("on_tick")

    def check_safety(self, now, ptemp):
        self.calls.append("check_safety")
        return False

    def status_fragment(self):
        self.calls.append("status_fragment")
        return {}

    def should_exit(self, now, ptemp):
        self.calls.append("should_exit")
        # Bound the loop to exactly one iteration.
        return True

    def teardown(self, ptemp, *, acquired_at_s=None):
        self.calls.append("teardown")
        self.teardown_ptemps.append(ptemp)

    def _on_safety_event(self, event, now):
        self.calls.append(("safety_event", event))


class _RecordingEventLog:
    def __init__(self):
        self.messages = []

    def debug(self, message):
        self.messages.append(str(message))

    def info(self, message):
        self.messages.append(str(message))

    def warning(self, message):
        self.messages.append(str(message))

    def error(self, message):
        self.messages.append(str(message))

    def setLevel(self, _level):
        pass


def _make_ctx(*, temperatures=None, health_reports=None, inference_policy=None):
    settings = base_settings()
    if inference_policy is not None:
        settings["thermocouple_health"]["inference_policy"] = inference_policy
    control_data = base_control(mode="Recording")
    pellet_db = base_pellet_db()
    probes = FakeProbes().script(temperatures or [120])
    if health_reports is not None:
        probes.script_health(health_reports)
    store = InMemoryStore(control=control_data, settings=settings, pellet_db=pellet_db)
    grill = FakeGrillPlatform(outputs=tuple(settings["platform"]["outputs"]))
    notifier = FakeNotifier()
    return ControllerContext(
        devices=Devices(grill_platform=grill, probe_complex=probes, dist_device=FakeDistance()),
        store=store,
        event_log=_RecordingEventLog(),
        notifications=notifier,
        clock=ManualClock(),
    )


def _healthy():
    return ThermocoupleHealthReport.healthy(now=0.0)


def _confirmed(fault):
    return ThermocoupleHealthReport.confirmed_hardware(
        faults=(fault,),
        now=0.0,
        status=fault.value,
    )


def _inferred(policy, *, primary=True):
    inferred = ThermocoupleHealthReport(
        state=ThermocoupleHealthState.CONFIRMED,
        faults=(ThermocoupleFault.MALFUNCTION,),
        evidence=(
            ThermocoupleEvidence.JUNCTION_COLLAPSE,
            ThermocoupleEvidence.EXCITATION_RESPONSE,
        ),
        temperature_valid=False,
        observed_monotonic_s=0.0,
        detail={
            "policy_version": 1,
            "sample_count": 25,
            "coverage_seconds": 240.0,
            "max_gap_seconds": 10.0,
            "hot_span_c": 0.25,
            "cold_span_c": 12.5,
            "delta_span_c": 12.25,
            "collapse_fraction": 0.96,
            "heat_on_seconds": 75.0,
            "witness_source": ["peer-device", "P0"],
            "witness_rise_c": 12.0,
            "asserted_channels": [
                ThermocoupleEvidence.JUNCTION_COLLAPSE.value,
                ThermocoupleEvidence.EXCITATION_RESPONSE.value,
            ],
        },
    )
    return fuse_thermocouple_health(
        hardware=None,
        inferred=inferred,
        policy=ThermocoupleInferencePolicy(policy),
        is_primary=primary,
    )


def _transition_message(report, *, label, role, authority=None):
    detail = report.detail
    payload = {
        "label": label,
        "role": role,
        "state": report.state.value,
        "faults": [fault.value for fault in report.faults],
        "evidence": [evidence.value for evidence in report.evidence],
        "policy": detail.get("policy"),
        "authority": authority if authority is not None else detail.get("authority"),
        "policy_version": detail.get("policy_version"),
        "sample_count": detail.get("sample_count"),
        "coverage_seconds": detail.get("coverage_seconds"),
        "max_gap_seconds": detail.get("max_gap_seconds"),
        "hot_span_c": detail.get("hot_span_c"),
        "cold_span_c": detail.get("cold_span_c"),
        "delta_span_c": detail.get("delta_span_c"),
        "collapse_fraction": detail.get("collapse_fraction"),
        "heat_on_seconds": detail.get("heat_on_seconds"),
        "witness_source": detail.get("witness_source"),
        "witness_rise_c": detail.get("witness_rise_c"),
    }
    if "status" in detail:
        payload["hardware_status"] = detail["status"]
    return "Thermocouple health transition " + json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    )


def _transition_messages(ctx):
    return [message for message in ctx.event_log.messages if message.startswith("Thermocouple health transition ")]


def _suspected():
    return ThermocoupleHealthReport(
        state=ThermocoupleHealthState.SUSPECTED,
        faults=(ThermocoupleFault.MALFUNCTION,),
        evidence=(ThermocoupleEvidence.JUNCTION_COLLAPSE,),
        observed_monotonic_s=0.0,
    )


def _sensor(primary):
    return {
        "primary": {"Grill": primary},
        "food": {},
        "aux": {},
        "tr": {},
    }


def _positive_actuator_calls(calls):
    positive_names = {"igniter_on", "auger_on", "fan_on", "power_on", "pwm_fan_ramp"}
    return [call for call in calls if call[0] in positive_names]


def test_excitation_uses_actual_auger_igniter_union_without_double_counting():
    mode = _make_mode()
    mode.name = "Hold"
    mode.control["primary_setpoint"] = 212.0
    grill = mode.grill
    clock = mode.ctx.clock

    mode._read_probes_with_excitation()
    mode.state.cycle.ratio = 100.0
    clock.advance(2.0)
    mode._read_probes_with_excitation()
    grill.auger_on()
    clock.advance(3.0)
    mode._read_probes_with_excitation()
    grill.igniter_on()
    clock.advance(4.0)
    mode._read_probes_with_excitation()
    grill.auger_off()
    clock.advance(5.0)
    mode._read_probes_with_excitation()
    grill.igniter_off()
    clock.advance(6.0)
    mode._read_probes_with_excitation()

    contexts = [call["excitation"] for call in mode.probe_complex.read_calls]
    assert [context.delivered_heat_on_s for context in contexts] == [
        0.0,
        0.0,
        3.0,
        4.0,
        5.0,
        0.0,
    ]


@pytest.mark.parametrize("settings_update", [True, False])
def test_active_map_reload_preserves_excitation_time_and_auger(settings_update):
    mode = _make_mode()
    mode.name = "Hold"
    mode.grill.auger_on()
    mode._read_probes_with_excitation()
    mode.ctx.clock.advance(2.0)
    mode.control.update(settings_update=settings_update, probe_map_update=True)
    settings = mode.ctx.store._settings
    edited = settings["probe_settings"]["probe_map"]
    edited["probe_info"].append({"label": "Brisket", "type": "Food"})
    mode._process_control_flags(mode.control, 2.0, mode.grill.get_input_status(), base_pellet_db())

    assert mode.probe_complex.request_probe_map_calls == [edited]
    assert mode.probe_complex.update_probe_map_calls == []
    assert not mode.ctx.store.read_control()["probe_map_update"]
    assert not mode.ctx.store.read_control()["settings_update"]
    assert mode.grill.get_output_status()["auger"]
    mode._read_probes_with_excitation()
    assert [c["monotonic_s"] for c in mode.probe_complex.read_calls] == [0.0, 2.0]
    assert mode.probe_complex.read_calls[-1]["excitation"].delivered_heat_on_s == 2.0


def test_excitation_wall_regression_does_not_change_heat_duration():
    mode = _make_mode()
    mode.name = "Hold"
    mode.grill.auger_on()

    mode._read_probes_with_excitation()
    mode.ctx.clock.advance(5.0)
    mode._read_probes_with_excitation()
    mode.ctx.clock.jump_wall(-10.0)
    mode._read_probes_with_excitation()

    contexts = [call["excitation"] for call in mode.probe_complex.read_calls]
    assert [context.delivered_heat_on_s for context in contexts] == [0.0, 5.0, 0.0]


@pytest.mark.parametrize(
    ("mode_name", "active_cook"),
    [
        ("Startup", True),
        ("Reignite", True),
        ("Smoke", True),
        ("Hold", True),
        ("Manual", True),
        ("Recipe", True),
        ("Monitor", False),
        ("Prime", False),
        ("Shutdown", False),
        ("Stop", False),
        ("Error", False),
    ],
)
def test_excitation_context_uses_active_mode_set_and_celsius_setpoint(mode_name, active_cook):
    mode = _make_mode()
    mode.name = mode_name
    mode.settings["globals"]["units"] = "F"
    mode.control["primary_setpoint"] = 212.0

    mode._read_probes_with_excitation()

    call = mode.probe_complex.read_calls[-1]
    assert call["monotonic_s"] == 0.0
    assert call["wall_s"] == 0.0
    assert call["clock_domain"] is mode.ctx.get_clock_domain()
    assert call["excitation"].active_cook is active_cook
    assert call["excitation"].primary_setpoint_c == pytest.approx(100.0)


@pytest.mark.parametrize(
    "report",
    [
        pytest.param(_suspected(), id="suspected"),
        pytest.param(_inferred("observe"), id="confirmed"),
    ],
)
def test_active_cook_read_publishes_current_fused_device_info_same_tick(report):
    mode = _make_mode()
    mode.name = "Hold"
    probes = mode.probe_complex
    probes.script_health([{"Grill": report}])
    probes.get_device_info = lambda: [
        {
            "device": "test",
            "status": {
                "thermocouple_health": {
                    label: current.as_dict() for label, current in probes.get_thermocouple_health().items()
                }
            },
        }
    ]
    mode.ctx.store.write_generic_key("probe_device_info", [{"stale": True}])

    mode._read_probes_with_excitation()

    assert mode.ctx.store.read_generic_key("probe_device_info") == [
        {
            "device": "test",
            "status": {
                "thermocouple_health": {
                    "Grill": replace(report, clock_stamp=probes.last_clock_stamp).as_dict(),
                }
            },
        }
    ]


def test_run_passes_excitation_context_at_preflight_post_setup_and_tick():
    ctx = _make_ctx(temperatures=[225.0, 225.0, 225.0])
    mode = _RecordingMode(ctx, WorkCycleState())

    mode.run()

    assert len(ctx.devices.probe_complex.read_calls) == 3
    assert all(call["excitation"] is not None for call in ctx.devices.probe_complex.read_calls)
    assert [call["monotonic_s"] for call in ctx.devices.probe_complex.read_calls] == [0.0, 0.0, 0.0]


def test_confirmed_primary_fault_preflight_skips_mode_setup_and_positive_actuation(monkeypatch):
    monitor_events = []

    class RecordingMonitor:
        def __init__(self, *args, **kwargs):
            pass

        def start_monitor(self):
            monitor_events.append("start")

        def stop_monitor(self):
            monitor_events.append("stop")

    monkeypatch.setattr(base_mode, "Process_Monitor", RecordingMonitor)
    ctx = _make_ctx(
        temperatures=[None],
        health_reports=[{"Grill": _confirmed(ThermocoupleFault.OPEN)}],
    )
    ctx.devices.probe_complex.consume_thermocouple_health_transitions = lambda: ()
    mode = _RecordingMode(ctx, WorkCycleState())

    mode.run()

    assert ctx.store.read_control()["mode"] == "Error"
    assert "setup" not in mode.calls
    assert "teardown" not in mode.calls
    assert "on_tick" not in mode.calls
    assert ctx.store.read_all_metrics() == []
    assert ctx.notifications.sent == []
    assert not _positive_actuator_calls(ctx.devices.grill_platform.calls)
    assert monitor_events == ["start", "stop"]


def test_observed_inferred_primary_remains_numeric_notifies_once_and_runs_tick():
    report = {"Grill": _inferred("observe")}
    ctx = _make_ctx(
        temperatures=[225.0, 225.0, 225.0],
        health_reports=[report, report, report],
    )
    mode = _RecordingMode(ctx, WorkCycleState())

    mode.run()

    assert ctx.store.read_control()["mode"] == "Recording"
    assert mode.calls.count("on_tick") == 1
    assert mode.calls.count("setup_safety") == 1
    assert ctx.notifications.sent == ["Thermocouple_Fault_Primary_Observed"]
    assert _transition_messages(ctx) == [
        _transition_message(
            report["Grill"],
            label="Grill",
            role="primary",
        )
    ]


def test_enforced_inferred_primary_preflight_stops_before_setup_and_numeric_guards(
    monkeypatch,
):
    evaluated = []
    monkeypatch.setattr(
        base_mode,
        "evaluate_phase",
        lambda *_args: evaluated.append(_args) or False,
    )
    ctx = _make_ctx(
        temperatures=[None],
        health_reports=[{"Grill": _inferred("enforce")}],
    )
    mode = _RecordingMode(ctx, WorkCycleState())

    mode.run()

    assert ctx.store.read_control()["mode"] == "Error"
    assert "setup" not in mode.calls
    assert "setup_safety" not in mode.calls
    assert "on_tick" not in mode.calls
    assert evaluated == []
    assert ctx.notifications.sent == ["Thermocouple_Fault_Primary"]
    assert _transition_messages(ctx) == [
        _transition_message(
            ctx.devices.probe_complex.get_thermocouple_health()["Grill"],
            label="Grill",
            role="primary",
        )
    ]


def test_enforced_inferred_primary_after_setup_stops_before_setup_safety(monkeypatch):
    evaluated = []
    monkeypatch.setattr(
        base_mode,
        "evaluate_phase",
        lambda *_args: evaluated.append(_args) or False,
    )
    ctx = _make_ctx(
        temperatures=[225.0, None],
        health_reports=[
            {"Grill": _healthy()},
            {"Grill": _inferred("enforce")},
        ],
    )
    mode = _RecordingMode(ctx, WorkCycleState())

    mode.run()

    assert ctx.store.read_control()["mode"] == "Error"
    assert "setup" in mode.calls
    assert "setup_safety" not in mode.calls
    assert "on_tick" not in mode.calls
    assert evaluated == []


def test_enforced_inferred_primary_tick_stops_before_guards_manual_and_on_tick(monkeypatch):
    evaluated = []

    def reject_none(_mode, _ctx, phase, _now, ptemp):
        assert ptemp is not None
        evaluated.append(phase)
        return False

    monkeypatch.setattr(base_mode, "evaluate_phase", reject_none)
    ctx = _make_ctx(
        temperatures=[225.0, 225.0, None],
        health_reports=[
            {"Grill": _healthy()},
            {"Grill": _healthy()},
            {"Grill": _inferred("enforce")},
        ],
    )
    control = ctx.store.read_control()
    control["manual"]["change"] = "auger"
    control["manual"]["output"] = True
    ctx.store.write_control_snapshot(control, origin="test")
    mode = _RecordingMode(ctx, WorkCycleState())

    mode.run()

    assert ctx.store.read_control()["mode"] == "Error"
    assert mode.calls.count("on_tick") == 0
    assert evaluated == ["pre_loop"]
    assert not _positive_actuator_calls(ctx.devices.grill_platform.calls)


@pytest.mark.parametrize("policy", ("off", "observe", "enforce"))
def test_hardware_primary_stops_under_every_inference_policy(policy):
    ctx = _make_ctx(
        temperatures=[None],
        health_reports=[{"Grill": _confirmed(ThermocoupleFault.OPEN)}],
        inference_policy=policy,
    )

    _RecordingMode(ctx, WorkCycleState()).run()

    assert ctx.store.read_control()["mode"] == "Error"


def test_suspected_primary_stays_numeric_without_notification_or_stop():
    report = {"Grill": _suspected()}
    ctx = _make_ctx(
        temperatures=[225.0, 225.0, 225.0],
        health_reports=[report, report, report],
    )
    mode = _RecordingMode(ctx, WorkCycleState())

    mode.run()

    assert ctx.store.read_control()["mode"] == "Recording"
    assert mode.calls.count("on_tick") == 1
    assert ctx.notifications.sent == []
    assert _transition_messages(ctx) == []


def test_observe_to_enforce_stops_existing_confirmation_without_duplicate_notification():
    observed = {"Grill": _inferred("observe")}
    enforced = {"Grill": _inferred("enforce")}
    ctx = _make_ctx(
        temperatures=[225.0, 225.0, None],
        health_reports=[observed, observed, enforced],
    )
    mode = _RecordingMode(ctx, WorkCycleState())

    mode.run()

    assert ctx.store.read_control()["mode"] == "Error"
    assert ctx.notifications.sent == ["Thermocouple_Fault_Primary_Observed"]
    assert _transition_messages(ctx) == [
        _transition_message(
            observed["Grill"],
            label="Grill",
            role="primary",
        )
    ]


def test_mode_reentry_does_not_repeat_consumed_confirmation_notification():
    observed = {"Grill": _inferred("observe")}
    ctx = _make_ctx(
        temperatures=[225.0] * 6,
        health_reports=[observed] * 6,
    )

    _RecordingMode(ctx, WorkCycleState()).run()
    _RecordingMode(ctx, WorkCycleState()).run()

    assert ctx.notifications.sent == ["Thermocouple_Fault_Primary_Observed"]
    assert _transition_messages(ctx) == [
        _transition_message(
            observed["Grill"],
            label="Grill",
            role="primary",
        )
    ]


def test_confirmed_primary_fault_after_setup_skips_none_safety_paths(monkeypatch):
    evaluated = []

    def record_evaluate_phase(mode, ctx, phase, now, ptemp):
        evaluated.append((phase, ptemp))
        return False

    monkeypatch.setattr(base_mode, "evaluate_phase", record_evaluate_phase)
    ctx = _make_ctx(
        temperatures=[225.0, None],
        health_reports=[
            {"Grill": _healthy()},
            {"Grill": _confirmed(ThermocoupleFault.OPEN)},
        ],
    )
    mode = _RecordingMode(ctx, WorkCycleState())

    mode.run()

    assert ctx.store.read_control()["mode"] == "Error"
    assert "setup" in mode.calls
    assert "setup_safety" not in mode.calls
    assert "on_tick" not in mode.calls
    assert evaluated == []
    assert ("safety_event", "thermocouple_fault") in mode.calls
    assert ctx.notifications.sent == ["Thermocouple_Fault_Primary"]
    assert _transition_messages(ctx) == [
        _transition_message(
            ctx.devices.probe_complex.get_thermocouple_health()["Grill"],
            label="Grill",
            role="primary",
            authority="stop",
        )
    ]


def test_startup_post_setup_fault_persists_last_valid_primary_temperature():
    fault_sample = _sensor(None)
    ctx = _make_ctx(
        temperatures=[225.0, fault_sample],
        health_reports=[
            {"Grill": _healthy()},
            {"Grill": _confirmed(ThermocoupleFault.OPEN)},
        ],
    )
    control = ctx.store.read_control()
    control["mode"] = "Startup"
    ctx.store.write_control_snapshot(control, origin="test")

    StartupMode(ctx, WorkCycleState()).run()

    saved_control = ctx.store.read_control()
    safety = saved_control["safety"]
    assert isinstance(safety, dict)
    after_start_temp = safety["afterstarttemp"]
    assert after_start_temp == 225.0
    assert isinstance(after_start_temp, (int, float))
    assert fault_sample["primary"]["Grill"] is None


def test_confirmed_primary_fault_on_tick_breaks_before_numeric_guards_and_actuation(monkeypatch):
    evaluated = []

    def reject_none(mode, ctx, phase, now, ptemp):
        assert ptemp is not None
        evaluated.append((phase, ptemp))
        return False

    monkeypatch.setattr(base_mode, "evaluate_phase", reject_none)
    ctx = _make_ctx(
        temperatures=[225.0, 225.0, None],
        health_reports=[
            {"Grill": _healthy()},
            {"Grill": _healthy()},
            {"Grill": _confirmed(ThermocoupleFault.SHORT)},
        ],
    )
    mode = _RecordingMode(ctx, WorkCycleState())

    mode.run()

    assert ctx.store.read_control()["mode"] == "Error"
    assert mode.calls.count("on_tick") == 0
    assert evaluated == [("pre_loop", 225.0)]
    assert ("safety_event", "thermocouple_fault") in mode.calls
    assert ctx.notifications.sent == ["Thermocouple_Fault_Primary"]
    assert not _positive_actuator_calls(ctx.devices.grill_platform.calls)
    assert mode.teardown_ptemps == [225.0]
    assert isinstance(ctx.store, InMemoryStore)
    assert ctx.store.read_current()["P"]["Grill"] is None


def test_tick_health_fence_blocks_pending_positive_manual_override():
    ctx = _make_ctx(
        temperatures=[225.0, 225.0, None],
        health_reports=[
            {"Grill": _healthy()},
            {"Grill": _healthy()},
            {"Grill": _confirmed(ThermocoupleFault.SHORT)},
        ],
    )
    control = ctx.store.read_control()
    manual = control["manual"]
    assert isinstance(manual, dict)
    manual["change"] = "auger"
    manual["output"] = True
    ctx.store.write_control_snapshot(control, origin="test")
    mode = _RecordingMode(ctx, WorkCycleState())
    mode.name = "Manual"

    mode.run()

    assert ctx.store.read_control()["mode"] == "Error"
    assert mode.calls.count("on_tick") == 0
    assert not _positive_actuator_calls(ctx.devices.grill_platform.calls)


@pytest.mark.parametrize(
    ("group", "label"),
    [
        pytest.param("food", "Food", id="food"),
        pytest.param("aux", "Aux", id="aux"),
    ],
)
def test_inferred_secondary_fault_continues_and_repeated_sample_notifies_once(
    group,
    label,
):
    sensor = _sensor(225.0)
    sensor[group][label] = None
    report = {"Grill": _healthy(), label: _inferred("observe", primary=False)}
    ctx = _make_ctx(
        temperatures=[sensor, sensor, sensor],
        health_reports=[report, report, report],
    )
    mode = _RecordingMode(ctx, WorkCycleState())

    mode.run()

    assert ctx.store.read_control()["mode"] == "Recording"
    assert mode.calls.count("on_tick") == 1
    assert ctx.notifications.sent == ["Thermocouple_Fault_Secondary"]
    assert _transition_messages(ctx) == [
        _transition_message(
            report[label],
            label=label,
            role="secondary",
        )
    ]


def test_secondary_recovery_clears_current_report_without_notification_or_log():
    sensor = _sensor(225.0)
    sensor["food"]["Food"] = None
    confirmed = {"Grill": _healthy(), "Food": _inferred("observe", primary=False)}
    recovered = {"Grill": _healthy(), "Food": ThermocoupleHealthReport.healthy(now=60.0)}
    ctx = _make_ctx(
        temperatures=[sensor, sensor, sensor],
        health_reports=[confirmed, recovered, recovered],
    )
    probe_complex = ctx.devices.probe_complex
    probe_complex.get_device_info = lambda: [
        {
            "device": "test",
            "status": {
                "thermocouple_health": {
                    label: report.as_dict() for label, report in probe_complex.get_thermocouple_health().items()
                }
            },
        }
    ]
    mode = _RecordingMode(ctx, WorkCycleState())

    mode.run()

    assert ctx.notifications.sent == ["Thermocouple_Fault_Secondary"]
    assert _transition_messages(ctx) == [
        _transition_message(
            confirmed["Food"],
            label="Food",
            role="secondary",
        )
    ]
    recovered = {
        label: replace(
            report,
            observed_monotonic_s=probe_complex.last_clock_stamp.observed_monotonic_s,
            clock_stamp=probe_complex.last_clock_stamp,
        )
        for label, report in recovered.items()
    }
    assert probe_complex.get_thermocouple_health() == recovered
    assert ctx.store.read_generic_key("probe_device_info") == [
        {
            "device": "test",
            "status": {
                "thermocouple_health": {
                    "Grill": recovered["Grill"].as_dict(),
                    "Food": recovered["Food"].as_dict(),
                }
            },
        }
    ]


def _elapse_during_preloop_checks(monkeypatch, ctx):
    """Spend elapsed time on pre-loop work, never as a side effect of reading time."""
    evaluate_phase = base_mode.evaluate_phase

    def evaluate_with_elapsed_time(mode, context, phase, now, ptemp):
        result = evaluate_phase(mode, context, phase, now, ptemp)
        if phase == "pre_loop":
            ctx.clock.advance(0.6)
        return result

    monkeypatch.setattr(base_mode, "evaluate_phase", evaluate_with_elapsed_time)


def test_preloop_identity_refresh_does_not_shift_mode_timer_origin(monkeypatch):
    ctx = _make_ctx()
    _elapse_during_preloop_checks(monkeypatch, ctx)
    mode = _RecordingMode(ctx, WorkCycleState())
    tick_times = []
    on_tick = mode.on_tick

    def record_on_tick(now, ptemp, current_output_status):
        tick_times.append((now, ctx.clock.monotonic()))
        return on_tick(now, ptemp, current_output_status)

    mode.on_tick = record_on_tick

    mode.run()

    assert mode.state.timers.start_time == 0.0
    assert "status_fragment" in mode.calls
    assert tick_times == [(0.6, 0.6)]


def test_loop_identity_refresh_rotates_with_supplied_loop_time():
    mode = _make_mode()
    mode.control["cook_id"] = "old-session"
    refreshed = mode.control.copy()
    refreshed["cook_id"] = "new-session"
    rotations = []
    mode.on_cook_identity_rotated = lambda previous, current, now: rotations.append((previous, current, now))

    assert mode._refresh_cook_identity(refreshed, now=12.5) is refreshed
    assert rotations == [("old-session", "new-session", 12.5)]


def test_status_publishes_duty_fields(monkeypatch):
    ctx = _make_ctx()
    _elapse_during_preloop_checks(monkeypatch, ctx)
    mode = _RecordingMode(ctx, WorkCycleState())
    mode.run()
    status = ctx.store.read_status()
    assert "cycle_ratio" in status
    assert "fan_duty" in status
    # Default state: no auger ratio set, DC fan disabled, fan output off.
    assert status["cycle_ratio"] == 0.0
    assert status["fan_duty"] == 0


def _make_mode():
    """Build a ControlMode the way run() does before entering the loop, so
    _apply_manual_overrides can be exercised directly without running the
    full work-cycle loop."""
    ctx = _make_ctx()
    mode = _RecordingMode(ctx, WorkCycleState())
    mode.settings = ctx.store.read_settings()
    mode.control = ctx.store.read_control()
    mode.state.manual_override = {"igniter": 0, "auger": 0, "fan": 0, "power": 0, "pwm": 0}
    return mode


@pytest.mark.parametrize("actuator", ["auger", "fan", "igniter", "power"])
def test_on_manual_output_is_called_with_the_change_and_output(actuator):
    """The hook fires while control['manual'] still names the actuator, for
    each of the four boolean actuators -- each has its own branch and its own
    call site, so this must be parametrized rather than covering "auger" alone."""
    mode = _make_mode()
    seen = []
    mode._on_manual_output = lambda name, output: seen.append((name, output))
    control = mode.control
    control["manual"]["change"] = actuator
    control["manual"]["output"] = True
    mode.settings["safety"]["allow_manual_changes"] = True

    mode._apply_manual_overrides(
        control,
        now=100.0,
        current_output_status={"auger": False, "fan": False, "igniter": False, "power": False, "pwm": 100},
    )

    assert seen == [(actuator, True)]
    # and the reset still happened afterwards
    assert control["manual"]["change"] is False


def test_on_manual_output_is_not_called_when_no_change_is_pending():
    mode = _make_mode()
    seen = []
    mode._on_manual_output = lambda name, output: seen.append((name, output))
    control = mode.control
    control["manual"]["change"] = False

    mode._apply_manual_overrides(
        control,
        now=100.0,
        current_output_status={"auger": False, "fan": False, "igniter": False, "power": False, "pwm": 100},
    )

    assert seen == []


def test_on_manual_output_fires_even_when_no_physical_toggle_is_needed():
    """The hook marks override application, not a change in actuator state:
    it must still fire when the requested output already matches the current
    one (no fan_on()/fan_off() call happens)."""
    mode = _make_mode()
    seen = []
    mode._on_manual_output = lambda name, output: seen.append((name, output))
    control = mode.control
    control["manual"]["change"] = "auger"
    control["manual"]["output"] = True
    mode.settings["safety"]["allow_manual_changes"] = True

    mode._apply_manual_overrides(
        control,
        now=100.0,
        # auger already on and matches the requested output: no actuation call
        current_output_status={"auger": True, "fan": False, "igniter": False, "power": False, "pwm": 100},
    )

    assert seen == [("auger", True)]


def test_on_manual_output_is_not_called_when_a_pwm_request_is_rejected():
    """A pwm change is only "present" in control['manual'] until its own gate
    (dc_fan enabled, fan currently on, speed actually differing) decides
    whether it is applied. With dc_fan disabled the request is never applied,
    so the hook must not fire even though control['manual']['change'] == 'pwm'."""
    mode = _make_mode()
    seen = []
    mode._on_manual_output = lambda name, output: seen.append((name, output))
    control = mode.control
    control["manual"]["change"] = "pwm"
    control["manual"]["pwm"] = 50
    mode.settings["safety"]["allow_manual_changes"] = True
    mode.settings["platform"]["dc_fan"] = False

    mode._apply_manual_overrides(
        control,
        now=100.0,
        current_output_status={"auger": False, "fan": True, "igniter": False, "power": False, "pwm": 100},
    )

    assert seen == []


def test_on_manual_output_reports_the_resolved_speed_for_an_accepted_pwm_change():
    """An accepted pwm change (dc_fan enabled, fan on, speed differing from
    current) is the fifth call site, and its `output` argument is the
    resolved duty-cycle speed -- not control['manual']['output'], which pwm
    requests never populate. Reverting the argument to control['manual']['output']
    (False here) must fail this."""
    mode = _make_mode()
    seen = []
    mode._on_manual_output = lambda name, output: seen.append((name, output))
    control = mode.control
    control["manual"]["change"] = "pwm"
    control["manual"]["pwm"] = 50
    control["manual"]["output"] = False
    mode.settings["safety"]["allow_manual_changes"] = True
    mode.settings["platform"]["dc_fan"] = True

    mode._apply_manual_overrides(
        control,
        now=100.0,
        current_output_status={"auger": False, "fan": True, "igniter": False, "power": False, "pwm": 100},
    )

    assert seen == [("pwm", 50)]
    assert control["manual"]["pwm"] == 100  # reset after being applied


def test_on_manual_output_default_is_a_no_op():
    assert _make_mode()._on_manual_output("auger", True) is None


def test_last_now_defaults_to_zero_before_any_tick():
    assert _make_mode()._last_now == 0.0


def test_apply_manual_overrides_refreshes_last_now_unconditionally():
    """`_last_now` is the loop-consistent `now` a mode's `_on_manual_output`
    override reads (the hook has no `now` parameter of its own -- see its
    docstring). It must be refreshed even when no manual change is pending:
    `run()` samples `now` once per iteration and passes that same value to
    `_apply_manual_overrides` and `on_tick`, so gating the refresh behind a
    pending change would let it go stale on every no-op tick."""
    mode = _make_mode()
    control = mode.control
    control["manual"]["change"] = False

    mode._apply_manual_overrides(
        control,
        now=123.0,
        current_output_status={"auger": False, "fan": False, "igniter": False, "power": False, "pwm": 100},
    )

    assert mode._last_now == 123.0


def _status_with_dc_fan(monkeypatch, *, fan_on: bool, duty: int):
    settings = base_settings()
    settings["platform"]["dc_fan"] = True
    control_data = base_control(mode="Recording")
    control_data["duty_cycle"] = duty
    store = InMemoryStore(control=control_data, settings=settings, pellet_db=base_pellet_db())
    grill = FakeGrillPlatform(dc_fan=True, outputs=tuple(settings["platform"]["outputs"]))
    if fan_on:
        grill.fan_on(duty)
    ctx = ControllerContext(
        devices=Devices(grill_platform=grill, probe_complex=FakeProbes().script([120]), dist_device=FakeDistance()),
        store=store,
        notifications=FakeNotifier(),
        clock=ManualClock(),
    )
    _elapse_during_preloop_checks(monkeypatch, ctx)
    _RecordingMode(ctx, WorkCycleState()).run()
    return ctx.store.read_status()


def test_a_dc_fan_that_is_not_running_reports_no_duty(monkeypatch):
    """control['duty_cycle'] is the duty the fan WOULD be given. Reporting it
    while the fan is off puts "FAN IDLE" next to "FAN DUTY 100%" on the
    dashboard. The AC branch and the Manual branch both gate on the output."""
    assert _status_with_dc_fan(monkeypatch, fan_on=False, duty=100)["fan_duty"] == 0


def test_a_running_dc_fan_still_reports_its_commanded_duty(monkeypatch):
    assert _status_with_dc_fan(monkeypatch, fan_on=True, duty=100)["fan_duty"] == 100


class _FuelMode(_RecordingMode):
    def setup(self):
        self.grill.power_on()
        self.grill.auger_on()

    def should_exit(self, now, ptemp):
        return now >= 13.0


def _physical_context():
    ctx = _make_ctx()
    clock = ManualClock(wall_start=1_800_000_000.0, monotonic_start=10.0)
    ctx.clock = clock
    ctx.clock_domain = RuntimeClockDomain(
        monotonic=clock.monotonic,
        wall_time=clock.wall_time,
        boot_id="9c898927-5e50-4c98-9e50-ae092e623629",
        boottime=clock.monotonic,
    )
    return ctx, clock


@pytest.mark.parametrize("wall_jump", [0.0, -3600.0, 3600.0])
def test_real_loop_delivery_and_elapsed_ignore_wall_corrections(monkeypatch, wall_jump):
    ctx, clock = _physical_context()
    jumped = False

    def sleep(_seconds):
        nonlocal jumped
        clock.advance(1.0)
        if not jumped:
            clock.jump_wall(wall_jump)
            jumped = True

    monkeypatch.setattr(clock, "sleep", sleep)
    mode = _FuelMode(ctx, WorkCycleState())
    mode.run()

    metrics = ctx.store.read_metrics()
    status = ctx.store.read_status()
    assert metrics["augerontime"] == pytest.approx(3.0)
    assert metrics["elapsed_seconds"] == pytest.approx(3.0)
    assert metrics["delivery_complete"] is True
    assert status["start_time"] == 1_800_000_000.0
    assert status["elapsed_seconds"] == pytest.approx(3.0)
    assert not ctx.devices.grill_platform.get_output_status()["auger"]
    assert metrics["endtime"] == pytest.approx((1_800_000_003.0 + wall_jump) * 1000)


def test_history_clear_preserves_physical_elapsed_but_restarts_cook_metrics(monkeypatch):
    ctx, clock = _physical_context()
    monkeypatch.setattr(clock, "sleep", lambda _seconds: clock.advance(1.0))
    mode = _FuelMode(ctx, WorkCycleState())
    tick = mode.on_tick

    def clear_during_tick(now, ptemp, outputs):
        tick(now, ptemp, outputs)
        if now == 11.0:
            mode._handle_history_clear(now=now)

    monkeypatch.setattr(mode, "on_tick", clear_during_tick)
    mode.run()
    assert ctx.store.read_status()["elapsed_seconds"] == 3.0
    assert ctx.store.read_status()["cook_elapsed_seconds"] == 2.0
    assert ctx.store.read_metrics()["elapsed_seconds"] == 2.0
    assert ctx.store.read_status()["start_time"] == 1_800_000_000.0
    assert ctx.store.read_metrics()["starttime"] == 1_800_000_001_000.0
    assert ctx.store.read_metrics()["augerontime"] == 2.0


def test_history_clear_mid_prime_does_not_extend_actuator_deadline(monkeypatch):
    ctx, clock = _physical_context()
    control = ctx.store.read_control()
    control.update(mode="Prime", prime_amount=5 * ctx.store.read_settings()["globals"]["augerrate"])
    ctx.store.write_control_snapshot(control, origin="test")
    monkeypatch.setattr(clock, "sleep", lambda _seconds: clock.advance(1.0))
    mode = PrimeMode(ctx, WorkCycleState())
    tick = mode.on_tick

    def clear_during_tick(now, ptemp, outputs):
        tick(now, ptemp, outputs)
        if now == 12.0:
            mode._handle_history_clear(now=now)

    monkeypatch.setattr(mode, "on_tick", clear_during_tick)
    mode.run()

    assert clock.monotonic() == 16.0
    assert ctx.store.read_status()["elapsed_seconds"] == 6.0
    assert ctx.store.read_status()["remaining_seconds"] == 0.0
    assert ctx.store.read_status()["cook_elapsed_seconds"] == 4.0
    assert ctx.store.read_metrics()["elapsed_seconds"] == 4.0
    assert not mode.grill.get_output_status()["auger"]


def test_delayed_preflight_does_not_consume_prime_actuator_window(monkeypatch):
    ctx, clock = _physical_context()
    control = ctx.store.read_control()
    control.update(mode="Prime", prime_amount=5 * ctx.store.read_settings()["globals"]["augerrate"])
    ctx.store.write_control_snapshot(control, origin="test")
    monkeypatch.setattr(clock, "sleep", lambda _seconds: clock.advance(1.0))
    probes = ctx.devices.probe_complex
    read_probes = probes.read_probes

    def delayed_preflight(**kwargs):
        result = read_probes(**kwargs)
        if len(probes.read_calls) == 1:
            clock.advance(4.0)
        return result

    monkeypatch.setattr(probes, "read_probes", delayed_preflight)
    mode = PrimeMode(ctx, WorkCycleState())
    mode.run()

    assert clock.monotonic() == 20.0
    assert ctx.store.read_status()["start_time"] == 1_800_000_004.0
    assert ctx.store.read_metrics()["elapsed_seconds"] == 6.0
    assert ctx.store.read_metrics()["augerontime"] == pytest.approx(6.0)
    assert not mode.grill.get_output_status()["auger"]


def test_blocking_control_flags_retire_before_another_probe_read(monkeypatch):
    ctx, clock = _physical_context()
    mode = _FuelMode(ctx, WorkCycleState())
    process_flags = mode._process_control_flags

    def delayed_flags(*args):
        result = process_flags(*args)
        clock.advance(61.0)
        return result

    monkeypatch.setattr(mode, "_process_control_flags", delayed_flags)
    mode.run()
    assert len(ctx.devices.probe_complex.read_calls) == 2
    assert ctx.store.read_control()["mode"] == "Error"
    assert ctx.store.read_metrics()["delivery_complete"] is False
    assert ctx.store.read_metrics()["augerontime"] == 0.0
    assert not ctx.devices.grill_platform.get_output_status()["auger"]


@pytest.mark.parametrize("suspend", [False, True])
def test_large_gap_retires_before_next_observation_or_manual_on(monkeypatch, suspend):
    ctx, clock = _physical_context()
    suspended = 0.0
    ctx.clock_domain = RuntimeClockDomain(
        monotonic=clock.monotonic,
        wall_time=clock.wall_time,
        boot_id="9c898927-5e50-4c98-9e50-ae092e623629",
        boottime=lambda: clock.monotonic() + suspended,
    )
    sleeps = 0

    def sleep(_seconds):
        nonlocal sleeps, suspended
        sleeps += 1
        clock.advance(1.0)
        if sleeps == 2:
            if suspend:
                suspended = 120.0
            else:
                clock.advance(120.0)
            control = ctx.store.read_control()
            control["manual"].update(change="auger", output=True)
            ctx.store.write_control_snapshot(control, origin="test")
            ctx.store.enqueue_control_delta(
                control_delta(set_values={"mode": "Startup", "updated": True}), origin="pre-gap"
            )

    monkeypatch.setattr(clock, "sleep", sleep)
    mode = _FuelMode(ctx, WorkCycleState())
    mode.run()

    assert mode.calls.count("on_tick") == 2
    assert ctx.store.read_metrics()["augerontime"] == pytest.approx(1.0)
    assert ctx.store.read_metrics()["elapsed_seconds"] == pytest.approx(1.0)
    assert ctx.store.read_metrics()["delivery_complete"] is False
    assert ctx.store.read_control()["mode"] == "Error"
    assert ctx.store.read_control()["manual"]["change"] is False
    assert not ctx.devices.grill_platform.get_output_status()["auger"]
    assert not ctx.devices.grill_platform.get_output_status()["igniter"]
    assert mode._excitation_last_read_at is None
    ctx.store.execute_control_writes(timer_now=clock_stamp())
    assert ctx.store.read_control()["mode"] == "Error"


def test_unknown_boot_prevents_positive_setup():
    ctx, clock = _physical_context()
    ctx.clock_domain = RuntimeClockDomain(
        monotonic=clock.monotonic,
        wall_time=clock.wall_time,
        boot_id=None,
        boottime=clock.monotonic,
    )
    mode = _FuelMode(ctx, WorkCycleState())
    mode.run()
    assert "on_tick" not in mode.calls
    assert not ctx.devices.grill_platform.get_output_status()["auger"]
    assert ctx.store.read_control()["mode"] == "Error"


def test_exception_always_finishes_known_delivery_and_turns_hardware_off(monkeypatch):
    ctx, clock = _physical_context()
    monkeypatch.setattr(clock, "sleep", lambda _seconds: clock.advance(1.0))
    mode = _FuelMode(ctx, WorkCycleState())

    def fail_tick(now, _ptemp, _outputs):
        if now >= 11.0:
            raise RuntimeError("control tick failure")

    monkeypatch.setattr(mode, "on_tick", fail_tick)
    with pytest.raises(RuntimeError, match="control tick failure"):
        mode.run()
    assert ctx.store.read_metrics()["augerontime"] == pytest.approx(1.0)
    assert not ctx.devices.grill_platform.get_output_status()["auger"]
    assert not ctx.devices.grill_platform.get_output_status()["igniter"]


def test_partial_prime_stop_preserves_only_observed_delivery_once(monkeypatch):
    ctx, clock = _physical_context()
    control = ctx.store.read_control()
    control["mode"] = "Prime"
    control["prime_amount"] = 100
    ctx.store.write_control_snapshot(control, origin="test")

    def sleep(_seconds):
        clock.advance(1.0)
        if clock.monotonic() == 13.0:
            ctx.store.enqueue_control_delta(
                control_delta(set_values={"mode": "Stop", "updated": True}), origin="operator"
            )

    monkeypatch.setattr(clock, "sleep", sleep)
    mode = PrimeMode(ctx, WorkCycleState())
    mode.run()
    before = ctx.store.read_pellet_db()["current"]["est_usage"]
    clock.advance(120.0)
    mode._finish_cycle(failed=False)
    assert ctx.store.read_metrics()["augerontime"] == pytest.approx(3.0)
    assert ctx.store.read_metrics()["elapsed_seconds"] == pytest.approx(3.0)
    assert ctx.store.read_pellet_db()["current"]["est_usage"] == before
    assert not ctx.devices.grill_platform.get_output_status()["auger"]


def test_startup_teardown_cannot_restore_running_timer_after_stop():
    from common.timer import start_timer

    ctx = _make_ctx()
    ctx.last_clock_stamp = clock_stamp(monotonic_s=103)
    control = ctx.store.read_control()
    control["mode"] = "Startup"
    control["timer"] = start_timer(10, clock_stamp())
    mode = StartupMode(ctx, WorkCycleState())
    mode.settings = ctx.store.read_settings()
    mode.control = control
    mode._mode_setup_started = True
    mode._terminal_monotonic_s = 103
    mode._last_valid_ptemp = 120
    stopped = dict(control, mode="Stop")
    ctx.store.write_control_snapshot(stopped)

    mode._finish_cycle(failed=False)

    persisted = ctx.store.read_control()
    assert persisted["mode"] == "Stop"
    assert persisted["timer"]["state"] == "paused"
    assert persisted["timer"]["remaining_s"] == 7
    assert persisted["timer"]["action_armed"] is False
