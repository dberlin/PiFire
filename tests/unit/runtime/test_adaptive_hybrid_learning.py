"""Cross-cook Hybrid learning through the actual Hold, journal, trace and SQLite workers."""

import math
from collections import deque
from types import SimpleNamespace

import pytest

import controller.runtime.runner as runner_module
from common.control_trace import FramedPulseFramePayload, ModelObservationPayload, SessionPayload
from common.controller_model_state import ControllerModelStore
from common.learning_trajectory import TrajectoryBreakReason
from common.model_evidence import FitLifecycleEvidence
from common.persistence.control_trace import read_control_trace_session
from common.persistence.learning_trajectory import LearningTrajectoryRepository
from common.persistence.model_evidence import read_model_evidence
from controller import mpc_core
from controller.control_trace_replay import validate_records
from controller.learning_report import controller_learning_report
from controller.runtime.actuation_delivery import ActuationDeliveryJournal, DeliveredGrillPlatform
from controller.runtime.clock import ManualClock
from controller.runtime.learning_trajectory import LearningTrajectoryRuntime
from controller.runtime.model_persistence import ModelPersistenceWorker
from controller.runtime.runner import SyncControllerRunner, build_runner
from tests.unit.mpc._grey_learning_runtime_helpers import _ProbeSolver


def _start(hold_cycle, monkeypatch, cook_id, *, trim=False, maximum=0.4, controller="adaptive_hybrid", grey=None):
    clock = ManualClock(wall_start=1_700_000_000.0, monotonic_start=100.0)
    mode = hold_cycle(None, controller=controller, clock=clock, dc_fan=True, bind_learning_inputs=False)
    monkeypatch.setattr(runner_module, "build_runner", build_runner)
    mode.settings["controller"]["config"]["adaptive_hybrid"]["plateau_trim"] = trim
    mode.settings["cycle_data"]["u_max"] = maximum
    if grey is not None:
        mode.settings["controller"]["config"]["mpc"].update(grey)
        if grey.get("enable_fan_input"):
            mode.settings["pwm"].update(pwm_control=True, min_duty_cycle=20, max_duty_cycle=100)
            mode.control["pwm_control"] = True
    mode.control["cook_id"] = cook_id
    journal = ActuationDeliveryJournal(
        monotonic_clock=lambda: round(clock.monotonic() * 1_000),
        wall_clock=lambda: round(clock.wall_time() * 1_000),
    )
    mode.grill = DeliveredGrillPlatform(mode.grill, journal=journal, readback_authoritative=True)
    repository = LearningTrajectoryRepository()
    store = ControllerModelStore()
    worker = ModelPersistenceWorker(store, mode.ctx.event_log, trajectory_repository=repository)
    mode.ctx.trajectory_repository = repository
    mode.ctx.model_persistence = worker
    mode.ctx.learning_trajectory = LearningTrajectoryRuntime(journal, worker)
    mode._model_store = store
    mode._emit_trajectory_mode_entered(*mode._trajectory_clock_pair())
    mode.setup()
    assert isinstance(mode._runner, SyncControllerRunner)
    return mode


def _tick(mode, temp_c):
    temp_f = temp_c * 1.8 + 32
    mode._emit_trajectory_temperature({"primary": {"chamber": temp_f}}, temp_f, *mode._trajectory_clock_pair())
    mode.on_tick(mode.ctx.clock.monotonic(), temp_f, mode.grill.get_output_status())


def _finish(mode, temperature):
    try:
        mode.teardown(temperature * 1.8 + 32, acquired_at_s=mode.ctx.clock.monotonic())
    finally:
        mode.ctx.model_persistence.close()


def test_hybrid_coast_uses_hardware_minimum_only_with_pwm_authority(ds, hold_cycle, monkeypatch):
    curve = {"enable_fan_input": True, "fan_min_pct": 10, "fan_max_pct": 100}
    mode = _start(hold_cycle, monkeypatch, "hybrid-coast", grey=curve)
    try:
        assert mode._trace_session_context().controller_config["coast_fan"] == pytest.approx(0.2)
        mode.ctx.store._settings = mode.settings
        mode.control["pwm_control"] = False
        _tick(mode, 90)
        assert not mode.state.controller.controls_fan
        assert mode._trace_session_context().controller_config["coast_fan"] is None
    finally:
        _finish(mode, 90)


def test_hybrid_records_pwm_as_delivered_and_replays_the_same_physical_frames(ds, hold_cycle, monkeypatch):
    curve = {"enable_fan_input": True, "fan_min_pct": 40, "fan_max_pct": 100}
    mode = _start(hold_cycle, monkeypatch, "hybrid-pwm", maximum=0.9, grey=curve)
    measured = []
    try:
        for i in range(61):
            mode.control["primary_setpoint"] = 350 if i % 20 < 8 else 150
            _tick(mode, 96.0)
            measured.append(mode.grill.get_output_status()["pwm"] / 100)
            mode.ctx.clock.advance(2)
            if i % 10 == 0:
                assert mode.ctx.learning_trajectory.barrier()
        session = mode._control_trace.identity.session_id
        partition = mode._resolve_fit_partition_digest()
    finally:
        _finish(mode, 96.0)
    archive = read_control_trace_session(session)
    assert (replay := validate_records(archive)).valid, replay.issues[:3]
    corpus = LearningTrajectoryRepository().snapshot_fit_corpus(partition)
    frames = [frame for segment in corpus.segments for frame in segment.scored_hold_frames]
    assert len(frames) == 6
    assert all(frame.independent_readback for frame in frames)
    expected = [sum(measured[i : i + 10]) / 10 for i in range(0, 60, 10)]
    assert min(expected) == pytest.approx(0.4)
    assert max(expected) > 0.6
    assert [frame.mean_actual_fan_duty for frame in frames] == pytest.approx(expected)
    assert any(isinstance(r.payload, SessionPayload) and r.payload.fan_authority for r in archive)


def test_real_hold_records_physical_duty_and_restores_only_qualified_same_grill_dynamics(ds, hold_cycle, monkeypatch):
    first = _start(hold_cycle, monkeypatch, "hybrid-plant-a")
    # Delayed plant driven by readback, never the requested duty. Each setpoint
    # cycle creates a fresh feed/cut episode; no frame or fit outcome is injected.
    temperature = 120.8
    fire = 0.16
    path = deque([fire] * 4)
    cool = math.exp(-20 / 1400)
    decay = math.exp(-20 / 60)
    fire_gain = 0.45 * (cool - decay) / (1 / 60 - 1 / 1400)
    feed_gain = 0.45 * (1 - cool) * 1400 - fire_gain
    delivered = []
    try:
        for index in range(180):
            first.control["primary_setpoint"] = 425 if index % 15 < 6 else 150
            on_seconds = 0
            for _ in range(10):
                _tick(first, temperature)
                on_seconds += 2 * int(first.grill.get_output_status()["auger"])
                first.ctx.clock.advance(2.0)
            # ManualClock advances a whole frame in milliseconds of wall time.
            # Let the SQLite worker return the cursor before the next boundary.
            assert first.ctx.learning_trajectory.barrier()
            delivered.append(on_seconds / 20)
            path.append(delivered[-1])
            arriving = path.popleft()
            temperature = 20 + cool * (temperature - 20) + fire_gain * fire + feed_gain * arriving
            fire = decay * fire + (1 - decay) * arriving
        _tick(first, temperature)
        assert first._runner.get_model_snapshot() is None
        partition = first._resolve_fit_partition_digest()
        first_session_id = first._control_trace.identity.session_id
    finally:
        _finish(first, temperature)

    status = first.ctx.learning_trajectory.status()
    assert not status.gap, status
    corpus = LearningTrajectoryRepository().snapshot_fit_corpus(partition)
    frames = [frame for segment in corpus.segments for frame in segment.scored_hold_frames]
    assert [frame.realized_auger_duty for frame in frames] == pytest.approx(delivered)
    assert all(frame.mean_actual_fan_duty == 1 for frame in frames)
    first_replay = validate_records(read_control_trace_session(first_session_id))
    assert first_replay.valid, first_replay.issues[:3]
    saved = ControllerModelStore().load_strict("adaptive_hybrid")
    report = controller_learning_report("adaptive_hybrid")
    assert report is not None
    assert saved is not None, report.report
    assert saved["profile"]["dead_s"] == 80

    # An attempted write that never committed cannot displace the incumbent.
    store = ControllerModelStore()
    staged = {**saved, "revision": saved["revision"] + 1}
    assert store.stage_owned("adaptive_hybrid", staged)
    assert store.load("adaptive_hybrid") == staged
    second = _start(hold_cycle, monkeypatch, "hybrid-plant-b", trim=True)
    try:
        assert second._runner.get_model_snapshot() == saved
        second.control["cook_id"] = "hybrid-plant-b-rotated"
        second._emit_trajectory_boundary(
            TrajectoryBreakReason.HISTORY_CLEARED, second.ctx.clock.wall_time(), "history cleared", replacement=True
        )
        second.on_cook_identity_rotated("hybrid-plant-b", second.control["cook_id"], second.ctx.clock.monotonic())
        for _ in range(13):
            _tick(second, 105.0)
            second.ctx.clock.advance(2.0)
        assert second._runner.controller_state()["trim_c"] == 0
        session_id = second._control_trace.identity.session_id
        assert second._control_trace.status.pending_model_events == 0
    finally:
        _finish(second, 105.0)
    records = read_control_trace_session(session_id)
    assert isinstance(records[0].payload, SessionPayload)
    assert records[0].payload.model_revision == saved["revision"]
    observations = [row.payload for row in records if isinstance(row.payload, ModelObservationPayload)]
    assert any(obs.eligible and obs.model_digest == saved["model_digest"] for obs in observations)
    assert (replay := validate_records(records)).valid, replay.issues

    changed = _start(hold_cycle, monkeypatch, "hybrid-changed-feed", maximum=0.7)
    try:
        assert changed._runner.get_model_snapshot() is None
        _tick(changed, 85.0)
        assert changed._runner.controller_state()["role_generation"] == 0
        assert changed._control_trace.status.pending_model_events == 0
        changed_session_id = changed._control_trace.identity.session_id
    finally:
        _finish(changed, 85.0)
    changed_records = read_control_trace_session(changed_session_id)
    assert isinstance(changed_records[0].payload, SessionPayload)
    assert changed_records[0].payload.model_revision is None
    assert (changed_replay := validate_records(changed_records)).valid, changed_replay.issues
    retained = ControllerModelStore().load_strict("adaptive_hybrid")
    assert retained is not None and retained["profile"] == saved["profile"]


def test_hybrid_history_clear_mid_pulse_keeps_feedback_but_never_scores_the_previous_cooks_command(
    ds, hold_cycle, monkeypatch
):
    mode = _start(hold_cycle, monkeypatch, "hybrid-pre-clear")
    clock = mode.ctx.clock
    try:
        mode.control["primary_setpoint"] = 425
        for _ in range(4):
            _tick(mode, 85.0)
            clock.advance(2.0)
        previous = mode.state.controller.pulse_frame_result_revision
        assert previous > 0
        mode.control["cook_id"] = "hybrid-post-clear"
        mode._emit_trajectory_boundary(
            TrajectoryBreakReason.HISTORY_CLEARED, clock.wall_time(), "history cleared", replacement=True
        )
        mode.on_cook_identity_rotated("hybrid-pre-clear", mode.control["cook_id"], clock.monotonic())
        session_id = mode._control_trace.identity.session_id
        for _ in range(18):
            _tick(mode, 85.0)
            clock.advance(2.0)
        assert mode._runner.controller_state()["delivered_duty"] is not None
    finally:
        _finish(mode, 85.0)
    records = read_control_trace_session(session_id)
    observed = [row.payload for row in records if isinstance(row.payload, ModelObservationPayload)]
    assert any(obs.eligible for obs in observed)
    assert all(obs.result_revision > previous and obs.frame_start_ms >= 120_000 for obs in observed)
    assert (replay := validate_records(records)).valid, replay.issues


@pytest.mark.parametrize("retiring", ["mpc", "adaptive_hybrid", "pid", "pid_sp"])
def test_mpc_resolves_current_physical_partition_before_first_segment(hold_cycle, retiring):
    mode = hold_cycle(None, controller="mpc", bind_learning_inputs=False)
    mode._controller_name = retiring
    original = mode._trajectory_mode_event(0, 0).fit_partition_digest
    assert mode._resolve_fit_partition_digest() == original
    mode.settings["cycle_data"]["u_max"] = 0.31
    assert mode._resolve_fit_partition_digest() not in (None, original)


@pytest.mark.parametrize("source", ["pid", "pid_sp", "mpc", "adaptive_hybrid"])
def test_policy_selection_does_not_change_physical_corpus_identity(hold_cycle, source):
    mode = hold_cycle(None, controller=source, bind_learning_inputs=False)
    event = mode._trajectory_mode_event(0, 0)
    assert event.configuration_provenance["controller"] == source
    mode.settings["controller"]["selected"] = "adaptive_hybrid"
    mode.settings["controller"]["config"]["adaptive_hybrid"]["plateau_trim"] = True
    assert mode._trajectory_mode_event(1, 1).fit_partition_digest == event.fit_partition_digest
    mode.settings["cycle_data"]["u_max"] = 0.31
    assert mode._trajectory_mode_event(2, 2).fit_partition_digest != event.fit_partition_digest


@pytest.mark.parametrize("source", ["pid", "pid_sp"])
def test_pid_family_feeds_passive_learning_without_acquiring_model_authority(ds, hold_cycle, monkeypatch, source):
    first = _start(hold_cycle, monkeypatch, f"physical-{source}", controller=source)
    try:
        for i in range(64):
            _tick(first, 100.0 + i * 0.03)
            first.ctx.clock.advance(2.0)
            if i % 10 == 1:
                assert first.ctx.learning_trajectory.barrier()
        session = first._control_trace.identity.session_id
        partition = first._trajectory_mode_event(0, 0).fit_partition_digest
    finally:
        _finish(first, 102.0)
    corpus = LearningTrajectoryRepository().snapshot_fit_corpus(partition)
    assert all(segment.configuration_provenance["controller"] == source for segment in corpus.segments)
    assert any(segment.configuration_provenance["hybrid_readback"] for segment in corpus.segments)
    frames = [frame for segment in corpus.segments for frame in segment.scored_hold_frames]
    assert any(frame.realized_auger_duty > 0 and frame.independent_readback for frame in frames)
    for frame in frames:
        assert frame.normalized_combustion_load == pytest.approx(min(frame.realized_auger_duty / 0.4, 1.0))
    archive = read_control_trace_session(session)
    assert {record.controller.value for record in archive} == {source}
    assert (replay := validate_records(archive)).valid, replay.issues
    saved = ControllerModelStore().load_strict("adaptive_hybrid")
    assert saved is not None
    assert saved["fit"]["reason"] == "insufficient-evidence"
    assert saved["fit"]["corpus_digest"] == corpus.identity.corpus_digest
    assert saved["profile"] is None


def test_hybrid_hold_identifies_mpc_from_its_own_durable_session(ds, hold_cycle, monkeypatch):
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    mode = _start(
        hold_cycle,
        monkeypatch,
        "hybrid-both",
        maximum=0.45,
        grey={"enable_identification": True, "enable_online_adaptation": False, "T_amb": 18.0},
    )
    try:
        # Forty measured frames exceed the ten-minute trigger. Alternating
        # demand at a fractional pulse ceiling gives three distinct inputs.
        for i in range(405):
            mode.control["primary_setpoint"] = 425 if i % 100 < 60 else 150
            _tick(mode, 85.0 + 0.05 * i)
            mode.ctx.clock.advance(2.0)
            if i % 10 == 1:
                assert mode.ctx.learning_trajectory.barrier()
        session = mode._control_trace.identity.session_id
        partition = mode._resolve_fit_partition_digest()
    finally:
        _finish(mode, 105.25)
    corpus = LearningTrajectoryRepository().snapshot_fit_corpus(partition)
    assert corpus.segments
    assert all(
        frame.ambient_temperature_c == pytest.approx(18) for s in corpus.segments for frame in s.scored_hold_frames
    )
    hybrid = ControllerModelStore().load_strict("adaptive_hybrid")
    assert hybrid is not None and hybrid["fit"]["corpus_digest"] == corpus.identity.corpus_digest
    assert any(
        isinstance(record.payload, FitLifecycleEvidence)
        and record.payload.fit_corpus_digest == corpus.identity.corpus_digest
        and record.cook_id == "hybrid-both"
        and record.session_id == session
        for record in read_model_evidence()
    )
    assert {r.controller.value for r in read_control_trace_session(session)} == {"adaptive_hybrid"}


@pytest.mark.parametrize("source", ["pid", "pid_sp"])
def test_pid_history_clear_excludes_already_latched_pulses_from_next_cook(ds, hold_cycle, monkeypatch, source):
    mode = _start(hold_cycle, monkeypatch, f"before-{source}", controller=source)
    try:
        for i in range(24):
            _tick(mode, 85.0)
            mode.ctx.clock.advance(2.0)
            if i % 10 == 1:
                assert mode.ctx.learning_trajectory.barrier()
        assert mode.state.controller.pulse_frame_result_revision > 0
        mode.control["cook_id"] = f"after-{source}"
        mode._emit_trajectory_boundary(
            TrajectoryBreakReason.HISTORY_CLEARED, mode.ctx.clock.wall_time(), "history cleared", replacement=True
        )
        mode.on_cook_identity_rotated(f"before-{source}", f"after-{source}", mode.ctx.clock.monotonic())
        session = mode._control_trace.identity.session_id
        partition = mode._trajectory_mode_event(0, 0).fit_partition_digest
        for i in range(42):
            _tick(mode, 85.0)
            mode.ctx.clock.advance(2.0)
            if i % 10 == 7:
                assert mode.ctx.learning_trajectory.barrier()
    finally:
        _finish(mode, 85.0)
    corpus = LearningTrajectoryRepository().snapshot_fit_corpus(partition)
    frames = [f for s in corpus.segments if s.cook_id == f"after-{source}" for f in s.scored_hold_frames]
    assert frames and all(f.monotonic_start_ms >= 160_000 for f in frames)
    assert (replay := validate_records(read_control_trace_session(session))).valid, replay.issues


def test_pid_sp_missing_independent_sample_cuts_hybrid_not_the_estimator_history(ds, hold_cycle, monkeypatch):
    mode = _start(hold_cycle, monkeypatch, "late-publication", controller="pid_sp")
    try:
        for i in range(64):
            if i == 40:
                # This temperature was acquired 100 ms before the boundary.
                # Hold can still reconcile its own synchronized observation.
                mode.probe_complex.last_clock_stamp = mode.ctx.get_clock_domain().capture(
                    monotonic_s=mode.ctx.clock.monotonic() - 0.1, wall_s=mode.ctx.clock.wall_time() - 0.1
                )
                mode._emit_probe_temperature({"primary": {"pit": 188.0}}, 188.0)
                mode.on_tick(mode.ctx.clock.monotonic(), 188.0, mode.grill.get_output_status())
            else:
                _tick(mode, 85.0 + i * 0.03)
            mode.ctx.clock.advance(2.0)
            if i % 10 == 1:
                assert mode.ctx.learning_trajectory.barrier()
        partition = mode._trajectory_mode_event(0, 0).fit_partition_digest
    finally:
        _finish(mode, 88.0)
    (segment,) = LearningTrajectoryRepository().snapshot_fit_corpus(partition).segments
    attested = {f.monotonic_end_ms: f.independent_readback for f in segment.scored_hold_frames}
    assert attested[160_000] and not attested[180_000] and attested[200_000]


@pytest.mark.parametrize("invalid", [{"T_amb": None}, {"T_amb": "bad"}, None])
def test_malformed_inactive_mpc_settings_disable_shared_capture_not_control(hold_cycle, invalid):
    mode = hold_cycle(None, controller="adaptive_hybrid", bind_learning_inputs=False)
    mode.settings["controller"]["config"]["mpc"] = invalid
    event = mode._trajectory_mode_event(0, 0)
    assert event.configuration_provenance["physical_evidence_version"] is None
    samples = []
    mode.ctx.learning_trajectory = SimpleNamespace(observe_temperature=samples.append)
    mode._emit_trajectory_temperature({"primary": {"pit": 185.0}}, 185.0, 0, 0)
    assert not samples


def test_hybrid_partition_tracks_primary_sensor_hardware_but_not_live_reader_status(hold_cycle):
    mode = hold_cycle(None, controller="adaptive_hybrid", bind_learning_inputs=False)
    probe_map = mode.settings["probe_settings"]["probe_map"]
    primary = next(probe for probe in probe_map["probe_info"] if probe["type"] == "Primary")
    reader = next(device for device in probe_map["probe_devices"] if device["device"] == primary["device"])
    initial = mode._trajectory_mode_event(0, 0).fit_partition_digest
    reader["status"] = "online"
    assert mode._trajectory_mode_event(1, 1).fit_partition_digest == initial
    reader["config"]["address"] = "another-sensor"
    assert mode._trajectory_mode_event(2, 2).fit_partition_digest != initial


@pytest.mark.parametrize("hardware", [True, False])
def test_only_independent_readback_closes_delivery_between_polls(ds, hold_cycle, monkeypatch, hardware):
    mode = _start(hold_cycle, monkeypatch, "irregular-polls")
    if hardware:
        mode.grill.get_output_readback = mode.grill.get_output_status
    try:
        mode.control["primary_setpoint"] = 425
        for elapsed in (0.0, 0.1, 8.0, 8.35, 20.0):
            mode.ctx.clock.advance(100.0 + elapsed - mode.ctx.clock.monotonic())
            _tick(mode, 85.0)
        session = mode._control_trace.identity.session_id
    finally:
        _finish(mode, 85.0)
    frames = [r.payload for r in read_control_trace_session(session) if isinstance(r.payload, FramedPulseFramePayload)]
    # Status alone observes [0.1, 8.35); independent relay edges [0, 8).
    assert frames[0].delivered_on_seconds == pytest.approx(8.0 if hardware else 8.25)


def test_hybrid_does_not_reuse_a_manual_command_when_the_override_expires(ds, hold_cycle, monkeypatch):
    mode = _start(hold_cycle, monkeypatch, "hybrid-manual-release")
    try:
        clock = mode.ctx.clock
        mode.control["primary_setpoint"] = 425
        mode.state.manual_override["auger"] = clock.monotonic() + 0.25
        _tick(mode, 85.0)
        blocked = mode.state.controller.pulse_result_revision
        assert blocked > 0
        clock.advance(0.5)
        _tick(mode, 85.0)
        assert mode.state.controller.pulse_frame_result_revision != blocked
        clock.advance(2.0)
        _tick(mode, 85.0)
        assert mode.state.controller.pulse_frame_result_revision > blocked
    finally:
        _finish(mode, 85.0)
