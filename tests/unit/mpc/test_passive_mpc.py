"""Inactive grey fits consume the shared physical journal without control authority."""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from threading import Event

import pytest

from common.control_trace import ControllerType, ControlTraceRecord, SessionPayload, TraceEventKind
from common.controller_model_state import ControllerModelStore
from common.model_evidence import ConfidenceDecisionEvidence, EvidenceKind, FitLifecycleEvidence, ModelEvidenceRecord
from common.persistence.control_trace import append_control_trace, read_control_trace_cook
from common.persistence.learning_trajectory import LearningTrajectoryRepository
from common.persistence.model_challenger import read_model_challenger, retire_model_challenger
from common.persistence.model_evidence import commit_model_activation_phase, read_model_activation, read_model_evidence
from controller import mpc_core
from controller.model_learning.activation import ActivationPhase, GreyControlPairDescriptor, PreparedActivationRecord
from controller.model_learning.contracts import ActivationPolicy, CandidateOrigin
from controller.model_learning.migration import migrate_mpc_learning_authority
from controller.model_learning.passive_mpc import PassiveMpcLearner
from controller.mpc import Controller
from controller.mpc_config import normalize_config
from controller.mpc_factory import OwnedMpcPair
from controller.mpc_snapshot import new_grey_learning_snapshot
from controller.runtime.model_persistence import ModelPersistenceWorker
from tests.unit.common._learning_trajectory_helpers import _finalize_segment, _segment
from tests.unit.mpc._grey_learning_runtime_helpers import (
    _frame,
    _ProbeSolver,
    _reopened_replayable_passive_corpus,
)
from tests.unit.mpc._solver_fixtures import CYCLE

pytestmark = pytest.mark.usefixtures("ds")
_LOGGER = logging.getLogger(__name__)


@pytest.fixture
def persistence():
    class ErrorLog:
        def error(self, message: str) -> None:
            _LOGGER.error(message)

    worker = ModelPersistenceWorker(ControllerModelStore(), ErrorLog())
    try:
        yield worker
    finally:
        assert worker.close(timeout=2.0)


def _settings(*, online=True, identification=True):
    return {
        "controller": {
            "selected": "pid",
            "config": {
                "mpc": {
                    "h_amb": 0.65,
                    "T_amb": 18.0,
                    "enable_online_adaptation": online,
                    "enable_identification": identification,
                },
            },
        },
        "globals": {"units": "C"},
        "cycle_data": CYCLE,
    }


def _physical_corpus(tmp_path, repository=None):
    source, partition = _reopened_replayable_passive_corpus(tmp_path)
    if repository is None:
        repository = LearningTrajectoryRepository(str(tmp_path / "physical.sqlite"))
    segments = source.snapshot_fit_corpus(partition).segments
    for segment, controller in zip(segments, ("adaptive_hybrid", "pid"), strict=True):
        _finalize_segment(
            repository,
            replace(
                segment,
                state="open",
                terminal_break_reason=None,
                trace_session_ids=(("pid-session",) if controller == "pid" else segment.trace_session_ids),
                configuration_provenance={"controller": controller, "physical_evidence_version": 1},
            ),
        )
    return repository, partition


def _learner(persistence, repository, partition, settings, **kwargs):
    return PassiveMpcLearner(
        settings=settings,
        repository=repository,
        persistence=persistence,
        partition=partition,
        session_id=kwargs.pop("session_id", "pid-session"),
        cook_id=kwargs.pop("cook_id", "cook-passive-replay-1"),
        logger=_LOGGER,
        **kwargs,
    )


def _fit_evidence():
    return [
        (record.payload.status, record.session_id, record.cook_id)
        for record in read_model_evidence()
        if isinstance(record.payload, FitLifecycleEvidence)
    ]


def _activated_checkpoint(config, persistence):
    previous = Controller(dict(config, C_c=340.0), "C", CYCLE, activation_persistence=persistence)
    try:
        checkpoint = previous.get_model_snapshot()
    finally:
        previous.close()
    assert checkpoint is not None
    active = replace(
        GreyControlPairDescriptor.from_dict(checkpoint["active_pair"]),
        role_generation=3,
        candidate_generation=3,
        ownership_digest="",
    )
    configured = Controller(config, "C", CYCLE, activation_persistence=persistence)
    try:
        rollback = configured.active_control_pair.descriptor
    finally:
        configured.close()
    record = PreparedActivationRecord.prepared(
        timestamp_ms=1,
        incumbent=rollback,
        candidate=active,
        origin=CandidateOrigin.PASSIVE_ONLINE,
        policy=ActivationPolicy.CAUSAL_AUTO,
        decision_id="previous-activation",
    )
    decision = ModelEvidenceRecord(
        evidence_id="previous-confidence",
        kind=EvidenceKind.CONFIDENCE_DECISION,
        session_id="previous-session",
        cook_id="previous-cook",
        timestamp_ms=1,
        role_generation=rollback.role_generation,
        model_digest=active.model_digest,
        provenance_digest=rollback.model_digest,
        payload=ConfidenceDecisionEvidence(decision_id=record.decision_id, blocked=False, reason=None),
    )
    assert persistence.submit_evidence(decision).accepted and persistence.barrier()
    commit_model_activation_phase(record)
    commit_model_activation_phase(record.transition(ActivationPhase.ACTIVE), expected_phase=ActivationPhase.PREPARED)
    checkpoint["active_pair"] = active.to_dict()
    checkpoint["identities"].update(
        active_generation=active.role_generation,
        rollback_digest=rollback.model_digest,
        rollback_generation=rollback.role_generation,
    )
    checkpoint["revision"] = 7
    checkpoint["activation"]["phase"] = "active"
    checkpoint["evidence"]["confidence_decision_id"] = record.decision_id
    checkpoint["origin"] = record.origin.value
    checkpoint["policy"] = record.policy.value
    checkpoint["active"]["metadata"].update(samples=140, rmse=0.5)
    checkpoint["identification"]["status"] = "identified"
    assert ControllerModelStore().save("mpc", checkpoint)
    return checkpoint


@pytest.mark.parametrize("online", [True, False])
def test_non_mpc_cooks_fit_and_replay_into_mpc_without_authorizing_output(tmp_path, persistence, monkeypatch, online):
    repository, partition = _physical_corpus(tmp_path)
    settings = _settings(online=online, identification=not online)
    physical_session = ControlTraceRecord(
        ts_ms=1,
        session_id="pid-session",
        cook_id="cook-passive-replay-1",
        controller=ControllerType.PID,
        event_kind=TraceEventKind.SESSION,
        payload=SessionPayload(
            controller=ControllerType.PID,
            controller_config=(),
            temperature_unit="C",
            control_period_seconds=5.0,
            model_revision=None,
            model_provenance=None,
            pulse_slot_seconds=2.0,
            pulse_frame_seconds=20.0,
            fan_authority=False,
            fan_pwm_capable=False,
            fan_min_duty=0.0,
            fan_max_duty=1.0,
            setpoint=120.0,
            ambient_temperature=18.0,
            software_version="test",
            build_version="test",
        ),
    )
    append_control_trace([physical_session])
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    store = ControllerModelStore()
    config = settings["controller"]["config"]["mpc"]
    if online:
        original = _activated_checkpoint(config, persistence)
    else:
        # First MPC startup left no learned model or installation authority.
        defaults = migrate_mpc_learning_authority(defaults=normalize_config(config))
        assert defaults.source == "defaults"
        original = defaults.snapshot
    activation = read_model_activation()

    def forbid_output(_pair):
        pytest.fail("the passive learner cannot authorize output")

    with monkeypatch.context() as passive:
        passive.setattr(OwnedMpcPair, "authorize_output", forbid_output)
        learner = _learner(persistence, repository, partition, settings)
        try:
            frame = replace(_frame(139), role_generation=4)
            learner.observe(replace(frame, stale=True))
            learner.poll()
            learner.poll()
            assert persistence.barrier() and not _fit_evidence()
            learner.observe(frame)
            learner.poll()
            learner.poll()
            assert persistence.barrier()
            assert bool(_fit_evidence()) is online
            if online:
                deadline = time.monotonic() + 5.0
                while store.load_strict("mpc") == original:
                    assert time.monotonic() < deadline, "online fit never published its checkpoint"
                    learner.poll()
                    time.sleep(0.01)
            learner.finish()
        finally:
            learner.close()
        durable = read_model_challenger()
        assert durable is not None and durable.phase == "evaluating"
        assert durable.consecutive_wins == 0 and durable.evaluation_round == 0
        assert durable.candidate.model_digest != durable.incumbent.model_digest
        assert durable.incumbent.role_generation == (3 if online else 0)
        assert durable.candidate.configuration["C_c"] == pytest.approx(410.0, rel=1e-3)
        assert read_model_activation() == activation
        assert _fit_evidence() == [
            ("queued", "pid-session", "cook-passive-replay-1"),
            ("succeeded", "pid-session", "cook-passive-replay-1"),
        ]
        replay = repository.replay_fit(durable.fit_lineage.request_id)
        assert [s.configuration_provenance["controller"] for s in replay.segments] == ["adaptive_hybrid", "pid"]
        checkpoint = store.load_strict("mpc")
        assert checkpoint is not None
        assert checkpoint["active_pair"] == durable.incumbent.to_dict()
        if online:
            assert checkpoint == dict(original, revision=8, challenger_authority=checkpoint["challenger_authority"])
        else:
            assert checkpoint["revision"] == 1
            assert checkpoint["installation_identity_digest"] is not None
        # Another inactive cook must leave the challenger and its evaluation epoch alone.
        another = _learner(persistence, repository, partition, settings)
        try:
            another.observe(frame)
            another.finish()
        finally:
            another.close()
        assert read_model_challenger() == durable
        assert store.load_strict("mpc") == checkpoint

    migrated = migrate_mpc_learning_authority(defaults=normalize_config(config))
    assert migrated.source == ("active" if online else "controller")
    assert migrated.snapshot == checkpoint == store.load_strict("mpc")
    assert read_model_challenger() == durable
    active = Controller(
        config,
        "C",
        CYCLE,
        activation_persistence=persistence,
        trajectory_repository=repository,
        fit_partition_digest=lambda: partition,
    )
    try:
        assert active.restore_model(migrated.snapshot)
        recovered = read_model_challenger()
        assert recovered is not None and recovered.phase == "evaluating"
        assert recovered.evaluation_epoch == durable.evaluation_epoch + 1
        assert recovered.candidate == durable.candidate
        assert read_control_trace_cook("cook-passive-replay-1") == [physical_session]
        assert active.active_control_pair.descriptor == durable.incumbent
        restored_activation = read_model_activation()
        if online:
            assert restored_activation is not None and restored_activation.active_pair == durable.incumbent
        else:
            assert restored_activation is None
    finally:
        active.close()


@pytest.mark.parametrize("promoted", [False, True])
@pytest.mark.parametrize("changed", [False, True])
def test_discount_only_checkpoint_requires_exact_original_calibration_settings(
    tmp_path, persistence, monkeypatch, promoted, changed
):
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    repository, partition = _physical_corpus(tmp_path)
    settings = _settings(online=False)
    config = settings["controller"]["config"]["mpc"]
    config.update(C_c=380.0, K_Q=360.0, theta=59.0, R_dQ=0.7, fit_forecast_mse_c2=4.0)

    # Before redistribution the identical fit discounted equilibrium alone.
    def discount_only(*, capacity, heat_gain, temperature_weight, base_move_weight, forecast_mse_c2, **_kwargs):
        band = (5 / 1.8) ** 2
        confidence = band / (band + forecast_mse_c2)
        return temperature_weight * (heat_gain / capacity) ** 2 * (625.0 / 12 * confidence), base_move_weight

    with monkeypatch.context() as previous:
        previous.setattr(mpc_core, "learned_fuel_weights", discount_only)
        if promoted:
            _activated_checkpoint(config, persistence)
        learner = _learner(persistence, repository, partition, settings)
        try:
            learner.finish()
        finally:
            learner.close()
    durable = read_model_challenger()
    assert durable is not None and durable.phase == "evaluating"
    assert durable.incumbent.configuration["move_weight"] == 0.7
    if changed:
        config["R_dQ"] = 0.8
    checkpoint = migrate_mpc_learning_authority(defaults=normalize_config(config)).snapshot
    active = Controller(
        config,
        "C",
        CYCLE,
        activation_persistence=persistence,
        trajectory_repository=repository,
        fit_partition_digest=lambda: partition,
    )
    try:
        assert active.active_control_pair.solver.config.move_weight > config["R_dQ"]
        assert active.restore_model(checkpoint) is (promoted or not changed)
        restored = read_model_challenger()
        assert restored is not None and restored.challenger_id == durable.challenger_id
        if changed:
            assert restored.phase == "retired"
        else:
            assert restored.phase == "evaluating"
            assert restored.evaluation_epoch == durable.evaluation_epoch + 1
            assert restored.candidate == durable.candidate
            assert active.active_control_pair.descriptor == durable.incumbent
    finally:
        active.close()


@pytest.mark.parametrize("mismatch", ["installation", "decision", "pending"])
def test_activation_cannot_adopt_incompatible_passive_checkpoint(tmp_path, persistence, monkeypatch, mismatch):
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    repository, partition = _physical_corpus(tmp_path)
    settings = _settings(online=False)
    config = settings["controller"]["config"]["mpc"]
    original = _activated_checkpoint(config, persistence)
    learner = _learner(persistence, repository, partition, settings)
    try:
        learner.finish()
    finally:
        learner.close()
    store = ControllerModelStore()
    checkpoint = store.load_strict("mpc")
    assert checkpoint is not None and checkpoint["challenger_authority"] is not None
    checkpoint["revision"] += 1
    if mismatch == "installation":
        checkpoint["installation_identity_digest"] = "f" * 64
    elif mismatch == "decision":
        checkpoint["evidence"]["confidence_decision_id"] = "unrelated"
    else:
        checkpoint["activation"]["pending_swap"] = True
    assert store.save("mpc", checkpoint)

    migrated = migrate_mpc_learning_authority(defaults=normalize_config(config))
    assert migrated.source == "active"
    assert migrated.snapshot["identities"]["active_digest"] == original["identities"]["active_digest"]
    assert migrated.snapshot["challenger_authority"] is None
    assert migrated.snapshot["installation_identity_digest"] is None
    retired = read_model_challenger()
    assert retired is not None and retired.phase == "retired"


@pytest.mark.parametrize("setting,value", [("theta", 55.0), ("est_r_meas", 1.75)])
def test_cold_passive_fit_cannot_authorize_obsolete_tuning(tmp_path, persistence, monkeypatch, setting, value):
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    repository, partition = _physical_corpus(tmp_path)
    settings = _settings(online=False)
    learner = _learner(persistence, repository, partition, settings)
    try:
        learner.finish()
    finally:
        learner.close()
    durable = read_model_challenger()
    assert durable is not None and durable.phase == "evaluating"
    config = dict(settings["controller"]["config"]["mpc"], **{setting: value})
    migrated = migrate_mpc_learning_authority(defaults=normalize_config(config))
    active = Controller(
        config,
        "C",
        CYCLE,
        activation_persistence=persistence,
        trajectory_repository=repository,
        fit_partition_digest=lambda: partition,
    )
    try:
        configured = active.active_control_pair
        assert configured.descriptor != durable.incumbent
        assert not active.restore_model(migrated.snapshot)
        assert active.active_control_pair is configured
        assert configured.descriptor.configuration[setting] == value
        retired = read_model_challenger()
        assert retired is not None and retired.phase == "retired"
        assert retired.challenger_id == durable.challenger_id
        assert read_model_activation() is None
    finally:
        active.close()


@pytest.mark.parametrize("field", ["revision", "evidence", "installation", "authority", "parameters"])
def test_only_pristine_startup_defaults_can_be_replaced(tmp_path, persistence, monkeypatch, field):
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    settings = _settings()
    snapshot = new_grey_learning_snapshot(
        revision=0, parameters=normalize_config(settings["controller"]["config"]["mpc"]), metadata=None
    )
    if field == "revision":
        snapshot["revision"] = 1
    elif field == "evidence":
        snapshot["evidence"]["eligible"] = 1
    elif field == "installation":
        snapshot["installation_identity_digest"] = "e" * 64
    elif field == "authority":
        snapshot["challenger_authority"] = {"challenger_id": "stale", "revision": 0}
    else:
        snapshot["active"]["parameters"]["theta"] += 1.0
    assert ControllerModelStore().save("mpc", snapshot)
    repository = LearningTrajectoryRepository(str(tmp_path / "empty.sqlite"))
    with pytest.raises(ValueError, match="revalidation|incumbent"):
        _learner(persistence, repository, "a" * 64, settings)
    assert ControllerModelStore().load_strict("mpc") == snapshot
    assert read_model_challenger() is None


@pytest.mark.parametrize("identity", [{"cook_id": "unrecorded-cook"}, {"session_id": "unrecorded-session"}])
def test_old_partition_cannot_trigger_fit_for_an_unadmitted_identity(tmp_path, persistence, monkeypatch, identity):
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    repository, partition = _physical_corpus(tmp_path)
    learner = _learner(persistence, repository, partition, _settings(), **identity)
    try:
        learner.observe(_frame())
        learner.poll()
        learner.finish()
    finally:
        learner.close()
    assert not _fit_evidence()
    assert read_model_challenger() is None
    assert ControllerModelStore().load_strict("mpc") is None


def test_online_trigger_waits_for_current_session_to_reach_journal(tmp_path, persistence, monkeypatch):
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    repository, partition = _physical_corpus(tmp_path)
    segment = _segment("delayed", epoch_ms=8_000_000, scored_count=2)
    learner = _learner(
        persistence,
        repository,
        partition,
        _settings(identification=False),
        cook_id=segment.cook_id,
        session_id=segment.trace_session_ids[0],
    )
    try:
        learner.observe(_frame())
        learner.poll()
        learner.poll()
        assert persistence.barrier() and not _fit_evidence()
        _finalize_segment(repository, segment)
        learner.finish()
    finally:
        learner.close()
    durable = read_model_challenger()
    assert durable is not None and durable.phase == "evaluating"
    replay = repository.replay_fit(durable.fit_lineage.request_id)
    assert replay.segments[-1].segment_id == segment.segment_id


def test_disabled_or_missing_native_solver_cannot_affect_active_controller(tmp_path, persistence, monkeypatch):
    repository = LearningTrajectoryRepository(str(tmp_path / "empty.sqlite"))

    def unavailable(_config):
        raise OSError("native solver missing")

    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", unavailable)
    disabled = _learner(persistence, repository, "a" * 64, _settings(online=False, identification=False))
    disabled.observe(_frame())
    disabled.finish()
    disabled.close()
    with pytest.raises(OSError, match="native solver missing"):
        _learner(persistence, repository, "a" * 64, _settings())
    assert read_model_activation() is None
    assert read_model_challenger() is None
    assert ControllerModelStore().load_strict("mpc") is None


def test_stop_does_not_bypass_passive_evidence_thresholds(tmp_path, persistence, monkeypatch):
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    repository = LearningTrajectoryRepository(str(tmp_path / "short.sqlite"))
    segment = _segment("short", scored_count=2)
    _finalize_segment(repository, segment)
    learner = _learner(
        persistence,
        repository,
        segment.fit_partition_digest,
        _settings(online=False),
        cook_id=segment.cook_id,
        session_id=segment.trace_session_ids[0],
    )
    try:
        learner.finish()
    finally:
        learner.close()
    assert not _fit_evidence()
    assert read_model_challenger() is None


def test_changed_incumbent_before_publication_is_never_overwritten(tmp_path, persistence, monkeypatch):
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    repository, partition = _physical_corpus(tmp_path)
    learner = _learner(persistence, repository, partition, _settings())
    store = ControllerModelStore()
    try:
        learner.observe(_frame())
        learner.poll()
        active = Controller({"theta": 55.0}, "C", CYCLE, activation_persistence=persistence)
        try:
            replacement = active.get_model_snapshot()
        finally:
            active.close()
        assert replacement is not None
        assert store.save("mpc", replacement)
        with pytest.raises(RuntimeError, match="challenger-persistence-failed"):
            learner.finish()
    finally:
        learner.close()
    assert store.load_strict("mpc") == replacement
    assert read_model_challenger() is None
    assert read_model_activation() is None


def test_failed_checkpoint_releases_only_the_passive_challenger(tmp_path, persistence, monkeypatch):
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    repository, partition = _physical_corpus(tmp_path)
    cancelled = Event()
    learner = _learner(persistence, repository, partition, _settings(online=False), cancelled=cancelled.is_set)
    submit = persistence.submit_durable_checkpoint

    def invalidate_before_save(*args, **kwargs):
        cancelled.set()
        return submit(*args, **kwargs)

    monkeypatch.setattr(persistence, "submit_durable_checkpoint", invalidate_before_save)
    try:
        with pytest.raises(RuntimeError, match="checkpoint not durable"):
            learner.finish()
    finally:
        learner.close()
    challenger = read_model_challenger()
    assert challenger is not None and challenger.phase == "retired"
    assert challenger.retirement_reason == "passive-checkpoint-failed"
    assert ControllerModelStore().load_strict("mpc") is None
    assert read_model_activation() is None


def test_checkpoint_cancellation_preserves_concurrent_terminal_decision(tmp_path, persistence, monkeypatch):
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    repository, partition = _physical_corpus(tmp_path)
    learner = _learner(persistence, repository, partition, _settings(online=False))
    submit = persistence.submit_durable_checkpoint
    terminal = None

    def retire_before_save(*args, **kwargs):
        nonlocal terminal
        challenger = read_model_challenger()
        assert challenger is not None
        terminal = retire_model_challenger(
            expected_revision=challenger.revision, reason="operator-retired", retired_ms=challenger.updated_ms + 1
        )
        return submit(*args, **kwargs)

    monkeypatch.setattr(persistence, "submit_durable_checkpoint", retire_before_save)
    try:
        with pytest.raises(RuntimeError, match="checkpoint not durable"):
            learner.finish()
    finally:
        learner.close()
    assert terminal is not None and read_model_challenger() == terminal
    assert ControllerModelStore().load_strict("mpc") is None


def test_cancellation_with_outstanding_fit_is_bounded_and_cannot_publish(tmp_path, persistence, monkeypatch):
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    repository = LearningTrajectoryRepository(str(tmp_path / "growing.sqlite"))
    constant = _segment("not-excited", scored_count=40)
    _finalize_segment(repository, constant)
    cancelled = Event()
    learner = _learner(persistence, repository, constant.fit_partition_digest, _settings(), cancelled=cancelled.is_set)
    learner.observe(_frame())
    learner.poll()
    learner.poll()
    assert persistence.barrier() and not _fit_evidence()
    # A not-ready trigger must not disable fitting when later cooks add excitation.
    _physical_corpus(tmp_path, repository)
    learner.observe(_frame(1))
    learner.poll()
    cancelled.set()
    started = time.monotonic()
    learner.finish()
    learner.close()
    assert time.monotonic() - started < 2.0
    assert persistence.barrier()
    assert _fit_evidence() == [("stale", "pid-session", "cook-passive-replay-1")]
    assert read_model_challenger() is None
    assert ControllerModelStore().load_strict("mpc") is None
    assert read_model_activation() is None
