from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from threading import Event, current_thread

import pytest

from common.controller_model_state import CheckpointSaveOutcome, ControllerModelStore
from common.learning_trajectory import canonical_trajectory_digest
from common.persistence.learning_trajectory import FitRun, LearningTrajectoryRepository
from controller.applied_output import AppliedOutput, FrameFeedbackDisposition, OutputSource
from controller.hybrid_control import CookProfile
from controller.model_learning import hybrid_runtime
from controller.model_learning.contracts import CandidateOrigin, FitRequest
from controller.model_learning.hybrid_fitting import HybridFitResult, hybrid_model_digest
from controller.model_learning.hybrid_runtime import (
    HybridLearner,
    diagnostic_learning_report,
    load_mpc_coast_profile,
    validated_hybrid_authority,
)
from controller.mpc_coast import MpcCoastGovernor
from controller.runtime.model_persistence import DurableCheckpointReceipt, ModelPersistenceWorker
from tests.unit.common._learning_trajectory_contract_fixtures import _digest
from tests.unit.controller._hybrid_corpus import _COLD, _cook

_ONLINE = CandidateOrigin.PASSIVE_ONLINE


class _Logger:
    @staticmethod
    def error(message: str) -> None:
        logging.getLogger(__name__).error(message)


_LOG = _Logger()


def _reported_fit() -> Mapping[str, object]:
    fit = diagnostic_learning_report().report["fit"]
    assert isinstance(fit, dict)
    return fit


@pytest.fixture
def worker(ds: object) -> Iterator[ModelPersistenceWorker]:
    persistence = ModelPersistenceWorker(ControllerModelStore(), _LOG)
    try:
        yield persistence
    finally:
        persistence.close()


def _learner(worker: ModelPersistenceWorker, partition: str) -> HybridLearner:
    return HybridLearner(
        trajectory_repository=LearningTrajectoryRepository(),
        model_persistence=worker,
        fit_partition_digest=lambda: partition,
        logger=_LOG,
    )


def _stop(learner: HybridLearner, index: int) -> None:
    learner.bind_learning_identity(f"trace-{index}", f"cook-{index}", 4)
    assert learner.schedule_corpus_fit(_ONLINE)
    learner.close()


def test_next_cook_restores_fan_sensitivity_but_not_last_fan_setting(worker: ModelPersistenceWorker) -> None:
    plant = CookProfile(dead_s=80, burn_s=60, heat_c_s=0.45, cool_s=1400, fan_loss=0.55)
    cook = _cook("1", generation=0, controller="adaptive_hybrid", plant=plant, fan_duties=(0.4, 0.7, 1.0))
    LearningTrajectoryRepository().import_finalized_segments((cook,))
    learner = _learner(worker, cook.fit_partition_digest)
    _stop(learner, 1)
    checkpoint = ControllerModelStore().load_strict("adaptive_hybrid")
    assert isinstance(checkpoint, dict)
    assert checkpoint["profile"]["fan_loss"] == pytest.approx(plant.fan_loss, abs=0.05)
    second = _learner(worker, cook.fit_partition_digest)
    assert second.restore(checkpoint)
    assert second.profile == learner.profile
    checkpoint["profile"]["fan_loss"] = 0.2
    assert not second.restore(checkpoint)


def test_mpc_only_inherits_qualified_dynamics_from_this_installation_and_partition(worker):
    plant = CookProfile(dead_s=80, burn_s=60, heat_c_s=0.45, cool_s=1400, fan_loss=0.55)
    cook = _cook("1", generation=0, controller="mpc", plant=plant, fan_duties=(0.4, 0.7, 1.0))
    LearningTrajectoryRepository().import_finalized_segments((cook,))
    partition = cook.fit_partition_digest
    assert load_mpc_coast_profile(lambda: partition) is None
    learner = _learner(worker, partition)
    learner.bind_learning_identity("trace-1", "cook-1", learner.generation)
    assert learner.schedule_corpus_fit(_ONLINE)
    learner.close()
    restored = load_mpc_coast_profile(lambda: partition)
    assert restored is not None and restored.profile == learner.profile
    assert restored.profile.dead_s == plant.dead_s
    assert restored.profile.fan_loss == pytest.approx(plant.fan_loss, abs=0.05)
    assert restored.profile.burn_s == pytest.approx(plant.burn_s, abs=10)
    assert restored.role_generation == 1 and restored.revision == 1
    checkpoint = ControllerModelStore().load_strict("adaptive_hybrid")
    assert isinstance(checkpoint, dict) and restored.digest == checkpoint["model_digest"]

    # Independently observed pulses in a later cook use the committed model,
    # without importing the training cook's fire state or requested PWM.
    governor = MpcCoastGovernor(restored, ambient_c=20, period_s=5, coast_fan=0.4)
    for t in range(0, 45, 5):
        if t and t % 20 == 0:
            governor.observe(
                AppliedOutput(
                    0.4,
                    OutputSource.CONTROLLER,
                    float(t),
                    feedback_disposition=FrameFeedbackDisposition.COMPLETE,
                    sample_complete=True,
                    verified_auger_duty=0.4,
                    actual_fan_duty=0.7,
                )
            )
        reference = governor.reference(86 + t * 0.1, 160)
    assert reference < 160
    authority = governor.evidence(reference)
    assert (authority.digest, authority.role_generation, authority.revision) == (restored.digest, 1, 1)
    assert load_mpc_coast_profile(lambda: _digest("another-plant")) is None
    assert load_mpc_coast_profile(lambda: partition, installation=lambda: b"another-device") is None
    assert load_mpc_coast_profile(lambda: None) is None


def test_next_cook_uses_only_durable_validated_dynamics(worker: ModelPersistenceWorker) -> None:
    cook = _cook("1", generation=0)
    repository = LearningTrajectoryRepository()
    repository.import_finalized_segments((cook,))
    first = _learner(worker, cook.fit_partition_digest)
    assert first.snapshot() is None
    _stop(first, 1)
    checkpoint = ControllerModelStore().load_strict("adaptive_hybrid")
    assert first.profile is not None
    assert first.generation == 1
    assert isinstance(checkpoint, dict)
    assert first.snapshot() == checkpoint
    assert validated_hybrid_authority(checkpoint) == (1, first.model_digest, checkpoint["revision"])
    assert set(checkpoint["profile"]) == {"dead_s", "burn_s", "heat_c_s", "cool_s"}
    report = diagnostic_learning_report().report
    assert report["status"] == "active"
    fit = report["fit"]
    assert isinstance(fit, dict) and fit["reason"] == "qualified"
    assert isinstance(fit["validation_frames"], int) and fit["validation_frames"] > 0
    assert isinstance(fit["request_id"], str)
    assert repository.replay_fit(fit["request_id"]).segments == (cook,)
    second = _learner(worker, cook.fit_partition_digest)
    assert second.restore(checkpoint)
    assert second.profile == first.profile
    assert second.model_digest == hybrid_model_digest(first.profile)
    other = _learner(worker, _digest("different-plant"))
    assert not other.restore(checkpoint)
    _stop(other, 2)
    assert other.snapshot() is None
    assert ControllerModelStore().load_strict("adaptive_hybrid") == checkpoint
    assert _learner(worker, cook.fit_partition_digest).restore(checkpoint)
    for change in (
        {"role_generation": True},
        {"model_digest": _digest("forged")},
        {"profile": {**checkpoint["profile"], "cool_s": -1.0}},
        {"trim": 5.0},
    ):
        forged = {**checkpoint, **change}
        assert validated_hybrid_authority(forged) is None
        assert not second.restore(forged)
        assert second.profile == first.profile

    pending = {**checkpoint, "revision": checkpoint["revision"] + 1}
    del pending["checkpoint_digest"]
    pending["checkpoint_digest"] = canonical_trajectory_digest(pending)
    store = ControllerModelStore()
    assert store.stage_owned("adaptive_hybrid", pending)
    assert store.load("adaptive_hybrid") == pending
    assert not second.restore(pending)
    assert second.snapshot() == checkpoint


def test_passive_fit_restores_across_sources_and_rejects_a_stale_hybrid_parent(
    worker: ModelPersistenceWorker,
) -> None:
    training = _cook("1", controller="mpc", frames=120, generation=15)
    validation = _cook("2", controller="pid_sp", frames=60, generation=8)
    repository = LearningTrajectoryRepository()
    # An unverified rollover under this same trace is part of the replay
    # manifest, not evidence or a veto on the later verified segment.
    skipped = replace(
        _cook("gap", controller="pid_sp", plant=_COLD),
        trace_session_ids=validation.trace_session_ids,
        cook_id=validation.cook_id,
        configuration_provenance={**validation.configuration_provenance, "hybrid_readback": False},
    )
    repository.import_finalized_segments((training, skipped, validation))
    first = _learner(worker, training.fit_partition_digest)
    first.bind_learning_identity("trace-2", "cook-2", first.generation)
    assert first.schedule_corpus_fit(_ONLINE)
    first.close()
    assert first.profile is not None and first.generation == 1
    fit = _reported_fit()
    assert fit["reason"] == "qualified" and fit["validation_frames"] == 59
    assert isinstance(fit["request_id"], str)
    assert repository.replay_fit(fit["request_id"]).segments == (training, skipped, validation)

    second = _learner(worker, training.fit_partition_digest)
    assert second.restore(first.snapshot())
    # The PID role coincides with the incumbent by accident; the bound Hybrid parent does not.
    stale = _cook("3", controller="pid", generation=1, hybrid_generation=0, plant=_COLD)
    repository.import_finalized_segments((stale,))
    second.bind_learning_identity("trace-3", "cook-3", second.generation)
    assert second.schedule_corpus_fit(_ONLINE)
    second.close()
    assert _reported_fit()["reason"] == "missing-cook-evidence"
    active = _learner(worker, training.fit_partition_digest)
    assert active.restore(second.snapshot())
    assert active.profile == first.profile and active.generation == 1


@pytest.mark.parametrize("defect", ["missing", "false", "wrong-binding", "isolated", "active-isolated"])
def test_earlier_qualifying_cook_cannot_substitute_for_current_evidence(
    worker: ModelPersistenceWorker, defect: str
) -> None:
    previous = _cook("1", generation=0)
    source = "adaptive_hybrid" if defect == "active-isolated" else "mpc"
    current = _cook("2", controller=source, generation=0, frames=6)
    if defect in ("missing", "false"):
        provenance = dict(current.configuration_provenance)
        if defect == "missing":
            del provenance["hybrid_readback"]
        else:
            provenance["hybrid_readback"] = False
        current = replace(current, configuration_provenance=provenance)
    elif defect in ("isolated", "active-isolated"):
        isolated = tuple(
            replace(frame, calibration_origin=bool(frame.sequence % 2)) for frame in current.scored_hold_frames
        )
        current = replace(current, scored_hold_frames=isolated)
    LearningTrajectoryRepository().import_finalized_segments((previous, current))
    learner = _learner(worker, previous.fit_partition_digest)
    learner.bind_learning_identity("trace-2", "cook-2", 1 if defect == "wrong-binding" else learner.generation)
    assert learner.schedule_corpus_fit(_ONLINE)
    learner.close()
    assert learner.profile is None and learner.generation == 0
    assert _reported_fit()["reason"] in ("request-segment-mismatch", "missing-cook-evidence")


def test_passive_close_timeout_cancels_late_qualification(
    worker: ModelPersistenceWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    cook = _cook("1", controller="pid", generation=7)
    repository = LearningTrajectoryRepository()
    repository.import_finalized_segments((cook,))
    learner = HybridLearner(
        trajectory_repository=repository,
        model_persistence=worker,
        fit_partition_digest=lambda: cook.fit_partition_digest,
        logger=_LOG,
    )
    learner.bind_learning_identity("trace-1", "cook-1", learner.generation)
    entered = Event()
    resume = Event()
    complete = repository.complete_fit

    def pause(request_id: str, *, candidate_digest: str | None, error: str | None) -> FitRun:
        run = complete(request_id, candidate_digest=candidate_digest, error=error)
        assert run.status == "succeeded"
        entered.set()
        assert resume.wait(3)
        return run

    monkeypatch.setattr(repository, "complete_fit", pause)
    try:
        assert learner.schedule_corpus_fit(_ONLINE)
        assert entered.wait(3)
        with monkeypatch.context() as local:
            local.setattr(hybrid_runtime, "_CLOSE_TIMEOUT_S", 0.0)
            learner.close()
    finally:
        resume.set()
        learner.close()
    assert learner.profile is None and learner.generation == 0
    assert ControllerModelStore().load_strict("adaptive_hybrid") is None


def test_failed_fit_retains_incumbent_and_rollback_retires_it(
    worker: ModelPersistenceWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = LearningTrajectoryRepository()
    cook = _cook("1", generation=0)
    repository.import_finalized_segments((cook,))
    first = _learner(worker, cook.fit_partition_digest)
    _stop(first, 1)
    assert first.profile is not None
    second = _learner(worker, cook.fit_partition_digest)
    assert second.restore(first.snapshot())
    repository.import_finalized_segments((_cook("2", frames=4, generation=1),))

    def fail(*args: object) -> HybridFitResult:
        raise ValueError("private details must not appear")

    monkeypatch.setattr(hybrid_runtime, "fit_hybrid_corpus", fail)
    _stop(second, 2)
    assert second.profile == first.profile
    assert second.generation == first.generation
    assert _reported_fit()["reason"] == "fit-failed"
    assert "private details" not in str(second.snapshot())
    third = _learner(worker, cook.fit_partition_digest)
    assert not third.restore(first.snapshot())
    assert third.restore(second.snapshot())
    repository.import_finalized_segments((_cook("3", plant=_COLD, generation=1),))
    monkeypatch.undo()
    _stop(third, 3)
    fourth = _learner(worker, cook.fit_partition_digest)
    assert fourth.restore(third.snapshot())
    assert fourth.generation == 2
    assert fourth.profile is None
    assert fourth.model_digest == hybrid_model_digest(None)
    assert _reported_fit()["reason"] == "rollback"


@pytest.mark.parametrize("interrupt", ["late-evidence", "runner-failure", "rebound"])
def test_stale_fit_cannot_publish_and_ticket_is_consumed_once(
    worker: ModelPersistenceWorker, monkeypatch: pytest.MonkeyPatch, interrupt: str
) -> None:
    repository = LearningTrajectoryRepository()
    cook = _cook("1", frames=3, generation=0)
    repository.import_finalized_segments((cook,))
    learner = _learner(worker, cook.fit_partition_digest)
    learner.bind_learning_identity("trace-1", "cook-1", 4)
    owner = current_thread()
    entered = Event()
    resume = Event()

    def pause(request: FitRequest, *args: object) -> HybridFitResult:
        assert current_thread() is not owner
        entered.set()
        assert resume.wait(3)
        return HybridFitResult(profile=None, reason="insufficient")

    monkeypatch.setattr(hybrid_runtime, "fit_hybrid_corpus", pause)
    ticket = learner._schedule_corpus_fit_ticket(_ONLINE)
    assert ticket is not None
    try:
        assert entered.wait(3)
        assert not learner.schedule_corpus_fit(_ONLINE)
        assert not learner._consume_terminal_corpus_fit_ticket(ticket, _ONLINE)
        assert learner.get_learning_diagnostics().state["status"] == "fitting"
        learner.fail_corpus_fit("unrelated-ticket", "must be ignored")
        if interrupt == "late-evidence":
            repository.import_finalized_segments((_cook("2", frames=3, generation=0),))
        elif interrupt == "rebound":
            learner.bind_learning_identity("trace-2", "cook-2", 5)
        else:
            learner.fail_corpus_fit("fit-poll-failed", ValueError("private details"))
    finally:
        resume.set()
        learner.close()
    reason = "fit-failed" if interrupt == "runner-failure" else "stale"
    assert learner.poll_learning_off_path() == reason
    assert learner._consume_terminal_corpus_fit_ticket(ticket, _ONLINE)
    assert not learner._consume_terminal_corpus_fit_ticket(ticket, _ONLINE)
    assert learner.profile is None
    if interrupt == "rebound":
        assert ControllerModelStore().load_strict("adaptive_hybrid") is None
    else:
        assert _reported_fit()["reason"] == reason
    assert not learner.schedule_corpus_fit(_ONLINE)


@pytest.mark.parametrize("boundary", ["complete-fit", "worker-queue"])
@pytest.mark.parametrize("change", ["cancel", "new-evidence", "rebind"])
def test_interruption_before_durable_publication_discards_qualification(
    ds: object, monkeypatch: pytest.MonkeyPatch, boundary: str, change: str
) -> None:
    interrupted = Event()
    resume = Event()

    class GatedStore(ControllerModelStore):
        def save_outcome(self, name: str, snapshot: dict[str, object]) -> CheckpointSaveOutcome:
            if name == "other-controller":
                assert resume.wait(3)
            return super().save_outcome(name, snapshot)

    repository = LearningTrajectoryRepository()
    cook = _cook("1", generation=0)
    repository.import_finalized_segments((cook,))
    worker = ModelPersistenceWorker(GatedStore(), _LOG)
    learner = HybridLearner(
        trajectory_repository=repository,
        model_persistence=worker,
        fit_partition_digest=lambda: cook.fit_partition_digest,
        logger=_LOG,
    )
    learner.bind_learning_identity("trace-1", "cook-1", 0)
    if boundary == "complete-fit":
        complete = repository.complete_fit

        def complete_fit(request_id: str, *, candidate_digest: str | None, error: str | None) -> FitRun:
            run = complete(request_id, candidate_digest=candidate_digest, error=error)
            assert run.status == "succeeded"
            interrupted.set()
            assert resume.wait(3)
            return run

        monkeypatch.setattr(repository, "complete_fit", complete_fit)
    else:
        submit = worker.submit_durable_checkpoint
        assert worker.submit_checkpoint("other-controller", {"revision": 1})

        def enqueue(name: str, snapshot: dict[str, object], **guards: Callable[[], bool]) -> DurableCheckpointReceipt:
            receipt = submit(name, snapshot, **guards)
            assert receipt.accepted
            interrupted.set()
            return receipt

        monkeypatch.setattr(worker, "submit_durable_checkpoint", enqueue)
    try:
        ticket = learner._schedule_corpus_fit_ticket(_ONLINE)
        assert ticket is not None and interrupted.wait(3)
        if change == "cancel":
            learner.fail_corpus_fit(ticket, "cancelled")
        elif change == "new-evidence":
            repository.import_finalized_segments((_cook("2", frames=3, generation=0),))
        else:
            learner.bind_learning_identity("trace-2", "cook-2", 1)
    finally:
        resume.set()
        learner.close()
        worker.close()
    assert learner.profile is None
    assert learner.snapshot() is None
    assert learner.poll_learning_off_path() == ("fit-failed" if change == "cancel" else "stale")
    assert ControllerModelStore().load_strict("adaptive_hybrid") is None
    assert ControllerModelStore().load("adaptive_hybrid") is None


def test_failed_save_cannot_restore_staged_checkpoint(ds: object) -> None:
    class BrokenStore(ControllerModelStore):
        def save_outcome(self, name: str, snapshot: dict[str, object]) -> CheckpointSaveOutcome:
            return CheckpointSaveOutcome.FAILED

    worker = ModelPersistenceWorker(BrokenStore(), _LOG)
    try:
        cook = _cook("1", generation=0)
        LearningTrajectoryRepository().import_finalized_segments((cook,))
        first = _learner(worker, cook.fit_partition_digest)
        _stop(first, 1)
        assert first.profile is None
        assert ControllerModelStore().load("adaptive_hybrid") is None
        assert diagnostic_learning_report().report["status"] == "cold"
    finally:
        worker.close()


def test_empty_or_foreign_evidence_cannot_establish_learning_authority(worker: ModelPersistenceWorker) -> None:
    cook = _cook("1", generation=0)
    empty = _learner(worker, cook.fit_partition_digest)
    assert not empty.schedule_corpus_fit(_ONLINE)
    _stop(empty, 1)
    assert _reported_fit()["reason"] == "fit-corpus-empty"
    LearningTrajectoryRepository().import_finalized_segments((cook,))
    foreign = _learner(worker, cook.fit_partition_digest)
    assert foreign.restore(empty.snapshot())
    _stop(foreign, 2)
    assert foreign.profile is None
    assert _reported_fit()["reason"] == "missing-cook-evidence"


def test_foreign_installation_or_partition_cannot_restore_or_block_new_learning(
    worker: ModelPersistenceWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _learner(worker, _digest("old-partition"))
    with monkeypatch.context() as local:
        local.setattr(hybrid_runtime, "installation_identity_digest", lambda: _digest("old-install"))
        _stop(first, 1)
    prior = first.snapshot()
    assert prior is not None
    assert not _learner(worker, _digest("old-partition")).restore(prior)
    assert _reported_fit()["reason"] == "checkpoint-invalid"
    cook = _cook("2", generation=0)
    LearningTrajectoryRepository().import_finalized_segments((cook,))
    next_cook = _learner(worker, cook.fit_partition_digest)
    _stop(next_cook, 2)
    current = next_cook.snapshot()
    assert current is not None and next_cook.profile is not None
    assert current["revision"] == 2
    assert _learner(worker, cook.fit_partition_digest).restore(current)


def test_invalid_evidence_and_barrier_failure_do_not_train(worker: ModelPersistenceWorker) -> None:
    cook = _cook("1", generation=0)
    foreign = replace(cook, configuration_provenance={"controller": "mpc"})
    LearningTrajectoryRepository().import_finalized_segments((foreign,))
    learner = _learner(worker, cook.fit_partition_digest)
    _stop(learner, 1)
    assert learner.profile is None
    assert _reported_fit()["reason"] == "request-segment-mismatch"
    second = _learner(worker, cook.fit_partition_digest)
    assert second.restore(learner.snapshot())
    second.bind_learning_identity("trace-1", "cook-1", 4)
    assert not second.schedule_corpus_fit(CandidateOrigin.OPERATOR_CALIBRATION)
    assert second.record_corpus_fit_failed(_ONLINE, "private failure details")
    second.close()
    assert _reported_fit()["reason"] == "corpus-barrier-failed"
    assert "private" not in str(second.snapshot())


@pytest.mark.parametrize("include_matching_segment", [False, True])
def test_bad_generation_cannot_reuse_previous_cook(
    worker: ModelPersistenceWorker, include_matching_segment: bool
) -> None:
    cook = _cook("1", generation=9)
    segments = [cook]
    if include_matching_segment:
        valid = replace(_cook("other", generation=0), cook_id=cook.cook_id, trace_session_ids=cook.trace_session_ids)
        segments.append(valid)
    LearningTrajectoryRepository().import_finalized_segments(tuple(segments))
    learner = _learner(worker, cook.fit_partition_digest)
    _stop(learner, 1)
    assert learner.profile is None
    assert _reported_fit()["reason"] == "missing-cook-evidence"


def test_missing_or_superseded_authority_is_never_recreated(worker: ModelPersistenceWorker) -> None:
    cook = _cook("1", frames=3, generation=0)
    LearningTrajectoryRepository().import_finalized_segments((cook,))
    first = _learner(worker, cook.fit_partition_digest)
    _stop(first, 1)
    checkpoint = first.snapshot()
    assert checkpoint is not None
    second = _learner(worker, cook.fit_partition_digest)
    assert second.restore(checkpoint)
    assert not second.restore(checkpoint)
    second.bind_learning_identity("trace-2", "cook-2", 0)
    assert not second.restore(checkpoint)
    later = _learner(worker, cook.fit_partition_digest)
    assert later.restore(checkpoint)
    _stop(later, 3)
    assert second.schedule_corpus_fit(_ONLINE)
    second.close()
    assert second.poll_learning_off_path() == "stale"
    assert ControllerModelStore().load_strict("adaptive_hybrid") == later.snapshot()
    detached = _learner(worker, cook.fit_partition_digest)
    _stop(detached, 4)
    assert detached.poll_learning_off_path() == "stale"
    assert detached.snapshot() is None


def test_missing_identity_and_unavailable_partition_never_schedule(worker: ModelPersistenceWorker) -> None:
    def unavailable() -> str:
        raise OSError("unavailable")

    for partition in (unavailable, lambda: None):
        learner = HybridLearner(
            trajectory_repository=LearningTrajectoryRepository(),
            model_persistence=worker,
            fit_partition_digest=partition,
            logger=_LOG,
        )
        learner.bind_learning_identity("trace-1", "cook-1", 0)
        assert not learner.schedule_corpus_fit(_ONLINE)
        learner.close()
    unbound = _learner(worker, _digest("partition"))
    unbound.bind_learning_identity("trace-1", None, 0)
    assert not unbound.schedule_corpus_fit(_ONLINE)
    assert not unbound.restore(None)
    assert validated_hybrid_authority({}) is None
    assert ControllerModelStore().load_strict("adaptive_hybrid") is None


def test_inconsistent_rehashed_decision_is_rejected_even_when_durable(worker: ModelPersistenceWorker) -> None:
    cook = _cook("1", generation=0)
    LearningTrajectoryRepository().import_finalized_segments((cook,))
    learner = _learner(worker, cook.fit_partition_digest)
    _stop(learner, 1)
    checkpoint = learner.snapshot()
    assert checkpoint is not None and isinstance(checkpoint["fit"], dict)
    for change in (
        {"revision": 0},
        {"configuration_digest": _digest("obsolete-policy")},
        {"fit": {**checkpoint["fit"], "coast_windows": 0}},
        {"fit": {**checkpoint["fit"], "request_id": None}},
        {"fit": {**checkpoint["fit"], "candidate_digest": None}},
        {"fit": {**checkpoint["fit"], "candidate_digest": _digest("other-model")}},
        {"role_generation": 0},
        {"role_generation": 2},
        {"profile": None},
        {"retained_decision": checkpoint["fit"]},
    ):
        forged = {**checkpoint, **change}
        del forged["checkpoint_digest"]
        forged["checkpoint_digest"] = canonical_trajectory_digest(forged)
        assert validated_hybrid_authority(forged) is None
    checkpoint["fit"]["candidate_mae_c"] = 100.0
    checkpoint["revision"] = 2
    del checkpoint["checkpoint_digest"]
    checkpoint["checkpoint_digest"] = canonical_trajectory_digest(checkpoint)
    assert ControllerModelStore().save("adaptive_hybrid", checkpoint)
    assert validated_hybrid_authority(checkpoint) is None
    assert not _learner(worker, cook.fit_partition_digest).restore(checkpoint)
    assert _reported_fit()["reason"] == "checkpoint-invalid"
