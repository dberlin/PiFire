"""Direct behavioral contracts for the grey learning runtime."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from math import ceil
from types import SimpleNamespace
from typing import cast

import pytest

from common import datastore
from common.control_trace import AllocationClampReason, TraceEventKind
from common.controller_model_state import ControllerModelStore
from common.learning_trajectory import LearningTrajectorySegment, TrajectoryBreakReason
from common.model_evidence import (
    MODEL_EVIDENCE_SCHEMA_VERSION,
    AllocationEvidence,
    CalibrationSummaryEvidence,
    EvidenceKind,
    FitLifecycleEvidence,
    ModelEvidenceRecord,
)
from common.persistence.learning_trajectory import FitCorpusSnapshot, LearningTrajectoryRepository
from common.persistence.model_challenger import read_model_challenger
from common.persistence.model_evidence import append_model_evidence, read_model_activation, read_model_evidence
from controller import mpc_core
from controller.model_learning.contracts import (
    ActivationPolicy,
    CandidateOrigin,
    FitRequest,
    LearningStatus,
)
from controller.model_learning.evaluation import (
    EvaluationConfig,
    EvaluationDecision,
)
from controller.model_learning.grey_runtime import GreyLearningProcessOwner
from controller.model_learning.report import build_learning_report
from controller.mpc import Controller
from controller.mpc_model import EstimatorSeed
from controller.runtime.model_fitting import (
    CandidatePair,
    FitErrorCode,
    FitSubmission,
    GreyFitError,
    GreyFitJob,
    GreyLearningOrchestrator,
    LiveLearningIdentity,
    TargetTimingEvidence,
    TriggerConfig,
    TriggerDecision,
    handoff_candidate,
    persistent_corpus_trigger,
    segmented_corpus_fit_job,
)
from controller.runtime.runner import ThreadedControllerRunner
from tests.unit.common._learning_trajectory_helpers import _finalize_segment, _segment
from tests.unit.common._model_challenger_helpers import _corpus
from tests.unit.mpc._grey_learning_runtime_helpers import (
    _COMPLETE_SCORES,
    _automatic_candidate,
    _CheckpointStore,
    _close_prepared_candidate,
    _ControlledDeliveryCorpusWorker,
    _CorpusRepositoryProbe,
    _CorpusWorker,
    _DeliveringCorpusWorker,
    _descriptor,
    _EffectiveDurationDeficitWorker,
    _fit_success,
    _frame,
    _harness,
    _operator_candidate,
    _ProbeSolver,
    _reopened_corpus,
    _reopened_ready_passive_corpus,
    _reopened_replayable_passive_corpus,
    _seed_durable_challenger,
    _seed_replayable_unchanged_challenger,
    _SubmissionFailureWorker,
    _SuccessfulWorker,
)
from tests.unit.mpc._solver_fixtures import CYCLE


def test_accepted_fit_lineage_advances_once_and_blocks_immediate_passive_refit(
    ds,
    tmp_path,
) -> None:
    repository, partition = _reopened_ready_passive_corpus(tmp_path)
    harness = _harness()
    preparation_source, _evaluation, components = _operator_candidate(harness)
    request = replace(
        preparation_source.candidate.request,
        origin=CandidateOrigin.PASSIVE_ONLINE,
    )
    preparation = replace(
        preparation_source,
        candidate=replace(preparation_source.candidate, request=request),
    )

    def delivery_for(candidate_preparation):
        return SimpleNamespace(
            message=SimpleNamespace(
                request=candidate_preparation.candidate.request,
                outcome=SimpleNamespace(config=candidate_preparation.candidate.config),
            ),
            stale_reasons=(),
            blockers=(),
            preparation=candidate_preparation,
        )

    class _Learning:
        def __init__(self):
            self.prepared = preparation
            self.pending_request = request
            self.handoff = None
            self.worker = SimpleNamespace(busy=False)
            self.delivery = delivery_for(preparation)
            self.evaluation_config = EvaluationConfig(required_consecutive_wins=2)

        def poll_fit_off_path(self, **_kwargs):
            return self.delivery

        def evaluate_ready_off_path(self):
            return None

        def _release_prepared(self) -> None:
            prepared = self.prepared
            self.prepared = None
            if prepared is not None and prepared.accepted:
                _close_prepared_candidate(prepared)

        def _reset_prepared_evaluation(self) -> None:
            self.handoff = None

        def close(self):
            self._release_prepared()

    learning = _Learning()
    harness.runtime._learning = learning
    before = harness.runtime.get_model_snapshot()

    harness.runtime.poll_learning_off_path(
        live_origin=CandidateOrigin.PASSIVE_ONLINE,
    )
    first = harness.runtime.get_model_snapshot()
    first_challenger = read_model_challenger()
    assert first_challenger is not None
    harness.runtime._trajectory_repository = repository
    harness.runtime._fit_partition_digest = lambda: partition
    harness.runtime._learning_enabled = True
    assert not harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    harness.runtime._trajectory_repository = None
    harness.runtime._fit_partition_digest = None
    harness.runtime._learning_enabled = False
    harness.runtime.poll_learning_off_path(
        live_origin=CandidateOrigin.PASSIVE_ONLINE,
    )
    second = harness.runtime.get_model_snapshot()

    next_corpus = _corpus("next-fit")
    next_request = replace(
        request,
        request_id="d" * 64,
        fit_corpus=next_corpus,
    )
    next_preparation = replace(
        preparation,
        candidate=replace(
            preparation.candidate,
            request=next_request,
            result_digest=next_request.request_id,
        ),
    )
    learning.prepared = next_preparation
    learning.pending_request = next_request
    learning.delivery = delivery_for(next_preparation)
    harness.runtime.poll_learning_off_path(
        live_origin=CandidateOrigin.PASSIVE_ONLINE,
    )
    third = harness.runtime.get_model_snapshot()
    third_challenger = read_model_challenger()
    assert third_challenger is not None
    harness.runtime.poll_learning_off_path(
        live_origin=CandidateOrigin.PASSIVE_ONLINE,
    )
    fourth = harness.runtime.get_model_snapshot()

    assert first == second
    assert first["revision"] == before["revision"] + 1
    assert first["challenger_authority"] == {
        "challenger_id": first_challenger.challenger_id,
        "revision": first_challenger.revision,
    }
    assert first_challenger.origin is CandidateOrigin.PASSIVE_ONLINE
    assert first_challenger.policy is ActivationPolicy.CAUSAL_AUTO
    assert first_challenger.fit_preparation["fit_corpus_digest"] == request.fit_corpus.corpus_digest
    assert first_challenger.candidate.model_digest == preparation.candidate_digest
    assert first_challenger.candidate.candidate_generation == request.candidate_generation
    assert third == fourth
    assert third["revision"] == first["revision"] + 1
    assert third["challenger_authority"] == {
        "challenger_id": third_challenger.challenger_id,
        "revision": third_challenger.revision,
    }
    assert third_challenger.fit_preparation["fit_corpus_digest"] == next_request.fit_corpus.corpus_digest
    assert third_challenger.candidate.model_digest == preparation.candidate_digest
    assert third_challenger.candidate.candidate_generation == request.candidate_generation
    harness.runtime.close()
    assert components.estimator.closed
    assert components.controller.closed
    harness.activation.close()


@pytest.mark.parametrize("length_delta", (-1, 1), ids=("truncated", "extended"))
def test_restore_model_retires_durably_corrupted_inner_mask_without_changing_active_descriptor(
    ds,
    tmp_path,
    length_delta: int,
) -> None:
    repository, partition = _reopened_ready_passive_corpus(tmp_path)
    repository_probe = _CorpusRepositoryProbe(repository)
    source = _harness(
        trajectory_repository=repository_probe,
        fit_partition_digest=lambda: partition,
        learning_enabled=True,
    )
    fit_corpus = repository.snapshot_fit_corpus(partition).identity
    preparation, _evaluation, _components = _automatic_candidate(source, fit_corpus=fit_corpus)
    durable = _seed_durable_challenger(
        source,
        preparation,
        phase="evaluating",
    )
    snapshot = source.runtime.get_model_snapshot()
    assert snapshot["challenger_authority"] == {
        "challenger_id": durable.challenger_id,
        "revision": durable.revision,
    }
    with datastore.connection() as connection:
        row = connection.execute("SELECT state_json FROM model_challenger_state WHERE singleton=1").fetchone()
        assert row is not None
        state_json = json.loads(row[0])
        serialized_mask = state_json["fit_preparation"]["fit_result"]["effective_masks"][0]
        state_json["fit_preparation"]["fit_result"]["effective_masks"][0] = (
            serialized_mask[:-1] if length_delta < 0 else [*serialized_mask, True]
        )
        connection.execute(
            "UPDATE model_challenger_state SET state_json=? WHERE singleton=1",
            (json.dumps(state_json, sort_keys=True, separators=(",", ":")),),
        )

    target = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        learning_enabled=True,
    )
    initial_active_descriptor = target.activation.active_pair.descriptor
    try:
        assert target.runtime.restore_model(snapshot)
        assert target.activation.active_pair.descriptor == initial_active_descriptor
        retired = read_model_challenger()
        assert retired is not None
        assert retired.phase == "retired"
        assert retired.retirement_reason == "challenger-reconstruction-failed"
    finally:
        _close_prepared_candidate(preparation)
        target.runtime.close()
        target.activation.close()
        source.runtime.close()
        source.activation.close()


@pytest.mark.parametrize("pricing", ["inherited", "physics", "discount-only"])
def test_restore_replays_historical_fuel_cost_without_repricing_the_challenger(
    ds, tmp_path, monkeypatch, pricing
) -> None:
    repository, partition = _reopened_replayable_passive_corpus(tmp_path, probe_noise_c=0.25)

    def harness():
        return _harness(
            trajectory_repository=_CorpusRepositoryProbe(repository),
            fit_partition_digest=lambda: partition,
            learning_enabled=True,
        )

    def historical_weights(*, heat_gain, capacity, forecast_mse_c2, base_move_weight, **_kwargs):
        timing = 0.0 if pricing == "inherited" else 625.0 / 12
        if pricing == "discount-only":
            variance = (5 / 1.8) ** 2
            timing *= variance / (variance + forecast_mse_c2)
        return (heat_gain / capacity) ** 2 * timing, base_move_weight

    source = harness()
    with monkeypatch.context() as historical:
        historical.setattr("controller.mpc_config.learned_fuel_weights", historical_weights)
        preparation, durable, fitted = _seed_replayable_unchanged_challenger(source, repository, partition)
    target = harness()
    try:
        assert fitted.metrics is not None and fitted.metrics.forecast_mse_c2 is not None
        assert fitted.metrics.forecast_mse_c2 > 0.1
        assert fitted.config.move_weight == source.activation.active_pair.solver.config.move_weight
        if pricing == "discount-only":
            assert 0 < fitted.config.residual_weight < (fitted.config.K_Q / fitted.config.C_c) ** 2 * 625 / 12
        assert target.runtime.restore_model(source.runtime.get_model_snapshot())
        recovered = read_model_challenger()
        assert recovered is not None and recovered.phase == "evaluating"
        assert recovered.candidate == durable.candidate
        assert recovered.evaluation_epoch == durable.evaluation_epoch + 1
    finally:
        _close_prepared_candidate(preparation)
        target.runtime.close()
        target.activation.close()
        source.runtime.close()
        source.activation.close()


def test_restore_model_retires_same_shape_mask_bit_corruption_without_changing_active_descriptor(
    ds,
    tmp_path,
) -> None:
    repository, partition = _reopened_replayable_passive_corpus(tmp_path)
    repository_probe = _CorpusRepositoryProbe(repository)
    source = _harness(
        trajectory_repository=repository_probe,
        fit_partition_digest=lambda: partition,
        learning_enabled=True,
    )
    preparation, durable, replayed = _seed_replayable_unchanged_challenger(
        source,
        repository,
        partition,
    )
    snapshot = source.runtime.get_model_snapshot()
    assert snapshot["challenger_authority"] == {
        "challenger_id": durable.challenger_id,
        "revision": durable.revision,
    }
    with datastore.connection() as connection:
        row = connection.execute("SELECT state_json FROM model_challenger_state WHERE singleton=1").fetchone()
        assert row is not None
        state_json = json.loads(row[0])
        assert state_json["fit_preparation"]["fit_result"] == (source.runtime._durable_fit_result(replayed))
        serialized_mask = state_json["fit_preparation"]["fit_result"]["effective_masks"][0]
        true_indices = [index for index, included in enumerate(serialized_mask) if included]
        false_indices = [index for index, included in enumerate(serialized_mask) if not included]
        assert true_indices
        assert false_indices
        serialized_mask[true_indices[0]] = False
        serialized_mask[false_indices[0]] = True
        connection.execute(
            "UPDATE model_challenger_state SET state_json=? WHERE singleton=1",
            (json.dumps(state_json, sort_keys=True, separators=(",", ":")),),
        )

    target = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        learning_enabled=True,
    )
    initial_active_descriptor = target.activation.active_pair.descriptor
    try:
        assert target.runtime.restore_model(snapshot)
        assert target.activation.active_pair.descriptor == initial_active_descriptor
        retired = read_model_challenger()
        assert retired is not None
        assert retired.phase == "retired"
        assert retired.retirement_reason == "challenger-reconstruction-failed"
    finally:
        _close_prepared_candidate(preparation)
        target.runtime.close()
        target.activation.close()
        source.runtime.close()
        source.activation.close()


def test_queued_fit_lifecycle_is_memory_only_until_off_path_poll(monkeypatch) -> None:
    instances = []

    class _Learning:
        evaluation_config = EvaluationConfig(required_consecutive_wins=2)

        def __init__(self, **_kwargs) -> None:
            self.request = None
            self.prepared = None
            instances.append(self)

        def start(self) -> None:
            return None

        def observe_completed_frame(self, _observation, *, identifiability):
            assert identifiability == 1.0
            return SimpleNamespace(
                request=self.request,
                completed_forecasts=(),
                history=SimpleNamespace(accepted=True, reasons=()),
                trigger=TriggerDecision(False, ("minimum-observed-duration",), 0.0, 1),
            )

        def register_causal_forecasts(self, *_args, **_kwargs):
            return ()

        def poll_fit_off_path(self, **_kwargs):
            return None

        def evaluate_ready_off_path(self):
            return None

        def _release_prepared(self) -> None:
            self.prepared = None

        def _reset_prepared_evaluation(self) -> None:
            return None

        def close(self) -> None:
            self._release_prepared()

    monkeypatch.setattr(
        "controller.model_learning.grey_runtime.GreyLearningOrchestrator",
        _Learning,
    )
    control_thread = []
    trace_threads = []

    def append_trace(_records) -> None:
        trace_threads.append(threading.get_ident())
        if threading.get_ident() in control_thread:
            raise AssertionError("trace persistence ran on observe_frame worker")

    harness = _harness(learning_enabled=True, append_trace=append_trace)
    identity = harness.runtime.learning_identity()
    instances[0].request = FitRequest(
        request_id="d" * 64,
        origin=CandidateOrigin.PASSIVE_ONLINE,
        fit_corpus=_corpus("queued-fit"),
        configuration_digest=identity.configuration_digest,
        parent_incumbent_digest=identity.incumbent_digest,
        parent_incumbent_generation=identity.role_generation,
        candidate_generation=identity.candidate_generation,
    )
    errors = []

    def observe() -> None:
        control_thread.append(threading.get_ident())
        try:
            harness.runtime.observe_frame(_frame())
        except BaseException as error:
            errors.append(error)

    worker = threading.Thread(target=observe)
    worker.start()
    worker.join()
    assert errors == []
    assert trace_threads == []

    harness.runtime.poll_learning_off_path()

    assert trace_threads == [threading.get_ident()]
    harness.runtime.close()
    harness.activation.close()


def test_two_reopened_cooks_submit_one_ordered_persistent_corpus_job_off_path(
    tmp_path,
) -> None:
    repository, partition = _reopened_corpus(tmp_path)
    events = []
    probe = _CorpusRepositoryProbe(repository, events=events)
    _CorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=probe,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_CorpusWorker,
    )
    incumbent = harness.activation.active_pair

    harness.runtime.request_corpus_fit(CandidateOrigin.OPERATOR_CALIBRATION)

    assert events == []
    assert not _CorpusWorker.instances or _CorpusWorker.instances[-1].job is None

    harness.runtime.poll_learning_off_path()

    job = _CorpusWorker.instances[-1].job
    assert isinstance(job, GreyFitJob)
    assert tuple(item.segment_id for item in job.corpus.slices) == (
        "segment-a",
        "segment-b",
    )
    assert tuple(segment.segment_id for segment in job.segments) == (
        "segment-a",
        "segment-b",
    )
    assert tuple(segment.cook_id for segment in job.segments) == (
        "cook-segment-a",
        "cook-segment-b",
    )
    assert tuple(job.segments[0].observation_sequences) == (1, 2)
    assert job.segments[0].initial_load == 0.4
    assert tuple(job.segments[0].pre_roll_duration_s) == (20.0,)
    assert tuple(job.segments[0].pre_roll_load) == (0.4,)
    assert tuple(job.segments[0].pre_roll_temperature_c) == (110.0,)
    assert job.segments[0].hold_anchor_c == 110.01
    assert tuple(job.segments[0].scored_duration_s) == (20.0, 20.0)
    assert tuple(job.segments[0].scored_ambient_c) == (24.0, 24.0)
    assert tuple(job.segments[0].scored_temperature_c) == (110.01, 110.02)
    assert tuple(job.segments[0].scored_load) == (0.4, 0.4)
    assert tuple(job.segments[0].calibration_origin) == (False, False)
    assert job.segments[0].prefix_digest == job.corpus.slices[0].prefix_digest
    assert tuple(job.segments[1].calibration_origin) == (False, True)
    assert job.request.configuration_digest == harness.runtime.learning_identity().configuration_digest
    assert job.request.configuration_digest != job.corpus.fit_partition_digest
    assert harness.activation.active_pair is incumbent
    assert harness.activation.rollback_pair is None
    harness.runtime.close()
    harness.activation.close()


def test_fit_lifecycle_evidence_ids_distinguish_same_millisecond_transitions(
    tmp_path,
) -> None:
    repository, partition = _reopened_corpus(tmp_path)
    trace = []
    _DeliveringCorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=repository,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_DeliveringCorpusWorker,
        append_trace=trace.extend,
    )
    harness.runtime._clock_ms = lambda: 1234

    assert harness.runtime.request_corpus_fit(CandidateOrigin.OPERATOR_CALIBRATION)
    harness.runtime.poll_learning_off_path()
    delivery, _evaluation = harness.runtime.poll_learning_off_path()

    assert delivery is not None
    lifecycle = [record for record in harness.persistence.evidence if record.kind is EvidenceKind.FIT_LIFECYCLE]
    assert [record.payload.status for record in lifecycle] == ["queued", "succeeded"]
    assert len({record.evidence_id for record in lifecycle}) == 2
    assert [record.payload.status for record in trace if record.event_kind is TraceEventKind.FIT_LIFECYCLE] == [
        "queued",
        "succeeded",
    ]
    harness.runtime.close()
    harness.activation.close()


def test_completed_fit_terminalizes_before_challenger_persistence_failure(
    monkeypatch,
    tmp_path,
) -> None:
    repository, partition = _reopened_corpus(tmp_path)
    trace = []
    _DeliveringCorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=repository,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_DeliveringCorpusWorker,
        append_trace=trace.extend,
    )

    def reject_challenger(*_args, **_kwargs):
        raise RuntimeError("durable challenger unavailable")

    monkeypatch.setattr(
        harness.runtime,
        "_persist_durable_challenger",
        reject_challenger,
    )

    assert harness.runtime.request_corpus_fit(CandidateOrigin.OPERATOR_CALIBRATION)
    harness.runtime.poll_learning_off_path()
    delivery, _evaluation = harness.runtime.poll_learning_off_path()

    assert delivery is not None
    request = delivery.message.request
    assert [record.payload.status for record in trace if record.event_kind is TraceEventKind.FIT_LIFECYCLE] == [
        "queued",
        "succeeded",
    ]
    assert harness.runtime._consume_terminal_fit_ticket(
        request.request_id,
        request.origin,
    )
    harness.runtime.close()
    harness.activation.close()


def _persistent_trigger_snapshot(
    *,
    observed_duration_s: int,
    segment_count: int,
) -> FitCorpusSnapshot:
    total_duration_ms = observed_duration_s * 1_000
    base_duration_ms, remainder_ms = divmod(total_duration_ms, segment_count)
    start_ms = 0
    segments: list[LearningTrajectorySegment] = []
    for index in range(segment_count):
        duration_ms = base_duration_ms + (1 if index < remainder_ms else 0)
        end_ms = start_ms + duration_ms
        frame = SimpleNamespace(
            monotonic_start_ms=start_ms,
            monotonic_end_ms=end_ms,
            normalized_combustion_load=0.4,
            chamber_temperature_c=110.0,
            complete=True,
            continuous=True,
            partial=False,
        )
        segments.append(
            cast(
                LearningTrajectorySegment,
                SimpleNamespace(scored_hold_frames=(frame,)),
            )
        )
        start_ms = end_ms
    return FitCorpusSnapshot(
        identity=_corpus("duration-trigger"),
        segments=tuple(segments),
    )


@pytest.mark.parametrize("segment_count", (1, 7))
def test_persistent_corpus_trigger_uses_exact_duration_across_segments(
    segment_count: int,
) -> None:
    config = TriggerConfig(
        min_effective_duration_s=600.0,
        min_input_variance=0.0,
        min_input_levels=1,
        min_temperature_span_c=0.0,
    )

    below_minimum = persistent_corpus_trigger(
        _persistent_trigger_snapshot(
            observed_duration_s=599,
            segment_count=segment_count,
        ),
        config=config,
    )
    assert below_minimum.blockers == ("minimum-observed-duration",)
    accepted = persistent_corpus_trigger(
        _persistent_trigger_snapshot(
            observed_duration_s=600,
            segment_count=segment_count,
        ),
        config=config,
    )
    assert accepted.ready


def _duration_deficit_corpus(tmp_path):
    database_path = tmp_path / "grey-learning-duration-deficit.sqlite"
    repository = LearningTrajectoryRepository(str(database_path))
    segment = _segment(
        "duration-deficit",
        pre_roll_count=0,
        scored_count=30,
    )
    _finalize_segment(repository, segment)
    return repository, segment.fit_partition_digest


def _append_duration_frame(repository, ordinal: int) -> None:
    _finalize_segment(
        repository,
        _segment(
            f"duration-addition-{ordinal}",
            epoch_ms=ordinal * 40_000,
            start_sequence=ordinal,
            pre_roll_count=0,
            scored_count=1,
        ),
    )


def _duration_retry_harness(repository, partition):
    harness = _harness(
        trajectory_repository=repository,
        fit_partition_digest=partition,
        fit_worker_factory=_EffectiveDurationDeficitWorker,
        learning_enabled=True,
    )
    harness.runtime._learning.trigger_config = TriggerConfig(
        min_effective_duration_s=600.0,
        min_input_variance=0.0,
        min_input_levels=1,
        min_temperature_span_c=0.0,
        min_identifiability=0.0,
    )
    return harness


def _install_duration_retry_watermark(harness) -> None:
    assert harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    harness.runtime.poll_learning_off_path()
    delivery, _evaluation = harness.runtime.poll_learning_off_path()
    assert delivery is not None
    assert delivery.blockers == ("minimum-effective-duration",)


def test_effective_duration_rejection_defers_optimizer_until_deficit_can_close(
    tmp_path,
) -> None:
    repository, partition = _duration_deficit_corpus(tmp_path)
    _EffectiveDurationDeficitWorker.instances.clear()
    harness = _duration_retry_harness(repository, lambda: partition)
    _install_duration_retry_watermark(harness)
    worker = _EffectiveDurationDeficitWorker.instances[-1]
    assert len(worker.jobs) == 1

    for ordinal in range(1, 10):
        _append_duration_frame(repository, ordinal)
        assert harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
        harness.runtime.poll_learning_off_path()
        assert len(worker.jobs) == 1

    _append_duration_frame(repository, 10)
    assert harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    harness.runtime.poll_learning_off_path()

    assert len(worker.jobs) == 2
    harness.runtime.close()
    harness.activation.close()


def test_duration_deficit_retries_when_retention_replaces_its_original_support(tmp_path, monkeypatch) -> None:
    from common.persistence import learning_trajectory

    monkeypatch.setattr(learning_trajectory, "_MAX_SCORED_ROWS", 30)
    repository, partition = _duration_deficit_corpus(tmp_path)
    harness = _duration_retry_harness(repository, lambda: partition)
    worker = _EffectiveDurationDeficitWorker.instances[-1]
    try:
        _install_duration_retry_watermark(harness)
        _finalize_segment(
            repository,
            _segment(
                "new-duration-support",
                epoch_ms=2_000_000_000_000,
                start_sequence=100,
                pre_roll_count=0,
                scored_count=30,
            ),
        )
        assert harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
        harness.runtime.poll_learning_off_path()
        assert len(worker.jobs) == 2
        assert sum(item.scored_count for item in worker.jobs[-1].request.fit_corpus.slices) == 30
    finally:
        harness.runtime.close()
        harness.activation.close()


@pytest.mark.parametrize("detail", ("warmup-mask-unstable", "segment-warmup-incomplete:duration-deficit"))
@pytest.mark.parametrize("replace_at_capacity", (False, True))
def test_failed_fit_retries_only_with_new_evidence_and_clears_old_failure(
    ds, tmp_path, monkeypatch, detail, replace_at_capacity
) -> None:
    class RecoveringWorker(_CorpusWorker):
        def receive(self, *, timeout_s: float):
            del timeout_s
            job = self.job
            self.job = None
            if job is None:
                raise TimeoutError
            outcome = (
                GreyFitError(
                    request=job.request,
                    code=FitErrorCode.FIT_EXCEPTION,
                    error_type="InsufficientWarmup",
                    detail=detail,
                )
                if len(self.jobs) == 1
                else replace(_fit_success(job), rejection_reasons=("identifiability",))
            )
            return SimpleNamespace(request=job.request, outcome=outcome)

    if replace_at_capacity:
        from common.persistence import learning_trajectory

        monkeypatch.setattr(learning_trajectory, "_MAX_SCORED_ROWS", 30)
    repository = LearningTrajectoryRepository(str(tmp_path / "fit-recovery.sqlite"))
    segment = _segment("duration-deficit", pre_roll_count=0, scored_count=30)
    cursor = repository.begin_segment(segment)
    partition = segment.fit_partition_digest
    harness = _harness(
        trajectory_repository=repository,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=RecoveringWorker,
        learning_enabled=True,
    )
    harness.runtime._learning.trigger_config = TriggerConfig(
        min_input_variance=0.0,
        min_input_levels=1,
        min_temperature_span_c=0.0,
        min_identifiability=0.0,
    )
    worker = RecoveringWorker.instances[-1]
    incumbent = harness.activation.active_pair
    before = repository.snapshot_fit_corpus(partition).identity

    def report():
        return build_learning_report(
            evidence=harness.persistence.evidence,
            activation_state=None,
            live_status={"status": "collecting"},
            calibration_command_high_water=0,
        ).as_dict()

    try:
        assert harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
        harness.runtime.poll_learning_off_path()
        failed, _ = harness.runtime.poll_learning_off_path()
        assert failed.blockers == ("fit-error",)
        assert report()["fit"]["error"] == detail
        assert repository.snapshot_fit_corpus(partition).identity == before
        assert harness.runtime.learning_status()["failure"] is None

        assert harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
        harness.runtime.poll_learning_off_path()
        assert len(worker.jobs) == 1

        repository.finalize(cursor, TrajectoryBreakReason.STOP)
        finalized = repository.snapshot_fit_corpus(partition).identity
        assert finalized.slices[0].prefix_digest == before.slices[0].prefix_digest
        assert finalized.slices[0].segment_content_digest != before.slices[0].segment_content_digest
        assert harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
        harness.runtime.poll_learning_off_path()
        assert len(worker.jobs) == 1

        if replace_at_capacity:
            _finalize_segment(
                repository,
                _segment(
                    "capacity-replacement",
                    epoch_ms=2_000_000_000_000,
                    start_sequence=100,
                    pre_roll_count=0,
                    scored_count=30,
                ),
            )
            replacement = repository.snapshot_fit_corpus(partition).identity
            assert replacement.slices != before.slices
            assert sum(item.scored_count for item in replacement.slices) == sum(
                item.scored_count for item in before.slices
            )
        else:
            _append_duration_frame(repository, 1)
        assert harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
        harness.runtime.poll_learning_off_path()
        recovered, _ = harness.runtime.poll_learning_off_path()
        assert len(worker.jobs) == 2
        assert recovered.blockers == ("identifiability",)
        current = report()
        assert current["fit"]["status"] == "succeeded"
        assert current["fit"]["error"] is None
        assert detail not in current["errors"]
        assert current["status"] == "collecting"
        retained = repository.snapshot_fit_corpus(partition).identity.slices
        if not replace_at_capacity:
            assert all(
                any(item.segment_id == old.segment_id and item.prefix_digest == old.prefix_digest for item in retained)
                for old in before.slices
            )
        assert harness.activation.active_pair is incumbent
        assert incumbent.authorized and not incumbent.closed
    finally:
        harness.runtime.close()
        harness.activation.close()


@pytest.mark.parametrize(
    "identity_change",
    ("partition", "incumbent-digest", "role-generation"),
)
def test_retry_watermark_is_discarded_when_incumbent_or_partition_changes(
    tmp_path,
    monkeypatch,
    identity_change,
) -> None:
    repository, partition = _duration_deficit_corpus(tmp_path)
    alternate = replace(
        _segment(
            "alternate-duration-partition",
            epoch_ms=2_000_000,
            pre_roll_count=0,
            scored_count=30,
        ),
        ambient_semantics_digest="f" * 64,
    )
    _finalize_segment(repository, alternate)
    current_partition = [partition]
    _EffectiveDurationDeficitWorker.instances.clear()
    harness = _duration_retry_harness(repository, lambda: current_partition[0])
    _install_duration_retry_watermark(harness)
    worker = _EffectiveDurationDeficitWorker.instances[-1]
    assert harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    harness.runtime.poll_learning_off_path()
    assert len(worker.jobs) == 1

    if identity_change == "partition":
        current_partition[0] = alternate.fit_partition_digest
    else:
        identity = harness.runtime.learning_identity()
        changed_identity = (
            replace(identity, incumbent_digest="f" * 64)
            if identity_change == "incumbent-digest"
            else replace(
                identity,
                role_generation=identity.role_generation + 1,
                candidate_generation=identity.candidate_generation + 1,
            )
        )
        monkeypatch.setattr(
            harness.runtime,
            "learning_identity",
            lambda: changed_identity,
        )

    assert harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    harness.runtime.poll_learning_off_path()

    assert len(worker.jobs) == 2
    harness.runtime.close()
    harness.activation.close()


def test_restart_may_repeat_one_safe_fit_but_persists_no_retry_authority(
    tmp_path,
) -> None:
    repository, partition = _duration_deficit_corpus(tmp_path)
    _EffectiveDurationDeficitWorker.instances.clear()
    first = _duration_retry_harness(repository, lambda: partition)
    _install_duration_retry_watermark(first)
    first.runtime.close()
    first.activation.close()

    restarted = _duration_retry_harness(repository, lambda: partition)
    assert restarted.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    restarted.runtime.poll_learning_off_path()

    assert sum(len(worker.jobs) for worker in _EffectiveDurationDeficitWorker.instances) == 2
    restarted.runtime.close()
    restarted.activation.close()


@pytest.mark.parametrize(("enabled", "scheduled"), ((False, False), (True, True)))
def test_passive_mid_cook_corpus_submission_follows_only_online_adaptation(
    tmp_path,
    enabled,
    scheduled,
) -> None:
    repository, partition = _reopened_corpus(tmp_path)
    corpus_before = repository.snapshot_fit_corpus(partition).identity
    probe = _CorpusRepositoryProbe(repository)
    _CorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=probe,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_CorpusWorker,
        learning_enabled=enabled,
    )
    if enabled:
        harness.runtime._learning.trigger_config = TriggerConfig(
            min_effective_duration_s=20.0,
            min_input_variance=0.0,
            min_input_levels=1,
            min_temperature_span_c=0.0,
            min_identifiability=0.0,
        )

    harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    harness.runtime.poll_learning_off_path()

    submitted = bool(_CorpusWorker.instances and _CorpusWorker.instances[-1].job)
    assert submitted is scheduled
    if scheduled:
        assert not harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    assert repository.snapshot_fit_corpus(partition).identity == corpus_before
    harness.runtime.close()
    harness.activation.close()


@pytest.mark.parametrize("newer_checkpoint", [False, True])
def test_identification_only_stop_persists_replayable_challenger_without_activating(
    ds, tmp_path, monkeypatch, newer_checkpoint
):
    repository, partition = _reopened_replayable_passive_corpus(tmp_path)
    segment = repository.snapshot_fit_corpus(partition).segments[-1]
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    config = {"enable_identification": True, "enable_online_adaptation": False, "h_amb": 0.65, "T_amb": 18.0}
    store = ControllerModelStore()

    def controller(owner=None):
        return Controller(
            config,
            "C",
            CYCLE,
            trajectory_repository=repository,
            fit_partition_digest=lambda: partition,
            grey_learning_process=owner,
            installation_identity_provider=lambda: "test-installation",
        )

    owner = GreyLearningProcessOwner()
    core = controller(owner)
    runner = ThreadedControllerRunner(core)
    try:
        runner.bind_evidence_context(0, segment.trace_session_ids[0], segment.cook_id)
        incumbent = core.active_control_pair.descriptor
        original = runner.get_model_snapshot()
        if newer_checkpoint:
            original["revision"] += 2
        assert store.save("mpc", original)
        assert not core.schedule_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
        assert runner.stop_and_retain_for_teardown()
        assert runner.schedule_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
        finished = threading.Event()
        runner.finish_teardown(finished.set)
        assert finished.wait(5)
        drain = runner._corpus_fit_thread
        if drain is not None:
            drain.join(timeout=2)
            assert not drain.is_alive()
        if newer_checkpoint:
            retired = read_model_challenger()
            assert retired is not None and retired.retirement_reason == "stop-checkpoint-failed"
            assert owner.learning.prepared is None
            assert store.load_strict("mpc") == original
            assert read_model_activation() is None
            return
    finally:
        runner.stop()
        owner.close()

    durable = read_model_challenger()
    assert durable is not None and durable.phase == "evaluating"
    assert durable.incumbent == incumbent
    assert durable.candidate.configuration["C_c"] == pytest.approx(410.0, rel=1e-3)
    assert repository.replay_fit(durable.fit_lineage.request_id).identity == durable.fit_corpus
    assert [
        (record.payload.status, record.session_id, record.cook_id)
        for record in read_model_evidence()
        if isinstance(record.payload, FitLifecycleEvidence)
    ] == [
        ("queued", segment.trace_session_ids[0], segment.cook_id),
        ("succeeded", segment.trace_session_ids[0], segment.cook_id),
    ]
    checkpoint = store.load_strict("mpc")
    assert checkpoint["active_pair"] == incumbent.to_dict()
    assert checkpoint["challenger_authority"] == {
        "challenger_id": durable.challenger_id,
        "revision": durable.revision,
    }
    restarted = controller()
    try:
        assert restarted.restore_model(checkpoint)
        recovered = read_model_challenger()
        assert recovered is not None and recovered.phase == "evaluating"
        assert recovered.challenger_id == durable.challenger_id
        assert recovered.evaluation_epoch == durable.evaluation_epoch + 1
        assert restarted.active_control_pair.descriptor == incumbent
        assert read_model_activation() is None
    finally:
        restarted.close()


@pytest.mark.parametrize("case", ["disabled", "insufficient", "different-session"])
def test_selected_stop_requires_identification_and_sufficient_evidence(ds, tmp_path, monkeypatch, case):
    identification = case != "disabled"
    corpus = _reopened_corpus if case == "insufficient" else _reopened_ready_passive_corpus
    repository, partition = corpus(tmp_path)
    segment = repository.snapshot_fit_corpus(partition).segments[-1]
    monkeypatch.setattr(mpc_core, "AcadosGreyBoxMPC", _ProbeSolver)
    core = Controller(
        {"enable_identification": identification, "enable_online_adaptation": False},
        "C",
        CYCLE,
        trajectory_repository=repository,
        fit_partition_digest=lambda: partition,
    )
    try:
        session = "another-session" if case == "different-session" else segment.trace_session_ids[0]
        core.bind_learning_identity(session, segment.cook_id, 0)
        origin = CandidateOrigin.PASSIVE_ONLINE
        assert not core.schedule_corpus_fit(origin)
        ticket = core._schedule_corpus_fit_ticket(origin)
        if identification:
            assert ticket is not None
            core.poll_learning_off_path()
            assert core._consume_terminal_corpus_fit_ticket(ticket, origin)
        else:
            assert ticket is None
        assert read_model_challenger() is None
        assert not read_model_evidence()
        assert core.schedule_corpus_fit(CandidateOrigin.OPERATOR_CALIBRATION)
    finally:
        core.close()


@pytest.mark.parametrize("outcome", ["changed", "identical", "rejected", "error", "first-win", "persistence-failed"])
def test_passive_refit_needs_fresh_excitation_and_preserves_rolling_authority_until_accepted(
    ds, tmp_path, monkeypatch, outcome
):
    repository, partition = _reopened_ready_passive_corpus(tmp_path)
    origin = CandidateOrigin.PASSIVE_ONLINE
    harness = _harness(
        trajectory_repository=repository,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        learning_enabled=True,
    )
    runtime = harness.runtime
    try:
        learning = runtime._learning
        assert learning is not None
        worker = learning.worker
        assert isinstance(worker, _ControlledDeliveryCorpusWorker)
        assert runtime.request_corpus_fit(origin)
        runtime.poll_learning_off_path()
        worker.released = True
        first, _ = runtime.poll_learning_off_path()
        assert first is not None and first.preparation is not None
        prepared = first.preparation
        old_pair = prepared.candidate_pair
        assert old_pair is not None
        rich = repository.snapshot_fit_corpus(partition).segments[0].scored_hold_frames

        def append_excited(segment_id, epoch_ms):
            segment = _segment(segment_id, epoch_ms=epoch_ms, scored_count=len(rich))
            frames = tuple(
                replace(
                    frame,
                    chamber_temperature_c=source.chamber_temperature_c,
                    delivered_auger_on_seconds=source.delivered_auger_on_seconds,
                    realized_auger_duty=source.realized_auger_duty,
                    normalized_combustion_load=source.normalized_combustion_load,
                )
                for frame, source in zip(segment.scored_hold_frames, rich, strict=True)
            )
            _finalize_segment(repository, replace(segment, scored_hold_frames=frames))

        append_excited("first-window", 1_000_000)
        assert not runtime.request_corpus_fit(origin)

        learning.register_causal_forecasts(
            _frame(0),
            incumbent_predict=lambda value: value.frame.temp_c + value.observation_frames,
            challenger_predict=lambda _: 0.0,
        )
        for sequence in range(1, 31):
            learning.observe_completed_frame(_frame(sequence), identifiability=1.0)
        _, loss = runtime.poll_learning_off_path()
        assert loss is not None and loss.rejection_reasons
        learning.register_causal_forecasts(
            _frame(30),
            incumbent_predict=lambda _: 0.0,
            challenger_predict=lambda value: value.frame.temp_c + value.observation_frames,
        )
        previous = read_model_challenger()
        assert previous is not None
        assert previous.phase == "evaluating" and previous.evaluation_round == 1
        pending = learning.pending_origins
        assert runtime.request_corpus_fit(origin)
        runtime.poll_learning_off_path()
        assert len(worker.jobs) == 1

        # Old excitation in the cumulative corpus must not retrigger a fit
        # after every new frame, or even an entire steady window.
        _finalize_segment(repository, _segment("steady", epoch_ms=2_000_000, scored_count=30))
        assert runtime.request_corpus_fit(origin)
        runtime.poll_learning_off_path()
        assert len(worker.jobs) == 1

        append_excited("excited", 4_000_000)
        worker.released = False
        assert runtime.request_corpus_fit(origin)
        runtime.poll_learning_off_path()
        assert len(worker.jobs) == 2
        job = worker.job
        assert isinstance(job, GreyFitJob)
        assert job.request.fit_corpus == repository.snapshot_fit_corpus(partition).identity
        assert learning.prepared is prepared and learning.pending_origins == pending
        assert not old_pair.controller.closed
        assert read_model_challenger() == previous

        if outcome == "first-win":
            for sequence in range(31, 61):
                learning.observe_completed_frame(_frame(sequence), identifiability=1.0)
            _, first_win = runtime.poll_learning_off_path()
            assert first_win is not None and first_win.consecutive_wins == 1
            previous = read_model_challenger()
            assert previous is not None
            pending = learning.pending_origins

        def receive(*, timeout_s):
            success = _fit_success(job)
            if outcome == "error":
                result = GreyFitError(
                    request=job.request,
                    code=FitErrorCode.FIT_EXCEPTION,
                    error_type="FitConvergenceError",
                    detail="fit failed",
                )
            elif outcome == "rejected":
                result = replace(success, rejection_reasons=("identifiability",))
            elif outcome == "identical":
                result = success
            else:
                result = replace(success, config=replace(success.config, C_c=470.0))
            return SimpleNamespace(request=job.request, outcome=result)

        monkeypatch.setattr(worker, "receive", receive)
        if outcome == "persistence-failed":

            def reject_replacement(*_args, **_kwargs):
                raise RuntimeError("durable challenger changed")

            monkeypatch.setattr("controller.model_learning.grey_runtime.create_model_challenger", reject_replacement)
        delivery, _ = runtime.poll_learning_off_path()
        current = read_model_challenger()
        if outcome == "changed":
            assert current is not None
            assert current.challenger_id != previous.challenger_id
            assert current.phase == "evaluating" and current.evaluation_round == current.consecutive_wins == 0
            assert current.fit_lineage.request_id == job.request.request_id
            assert repository.replay_fit(current.fit_lineage.request_id).identity == current.fit_corpus
            assert delivery is not None and delivery.preparation is not None
            assert learning.prepared is delivery.preparation
            assert learning.pending_origins == ()
            assert old_pair.controller.closed
            snapshot = runtime.get_model_snapshot()
            assert snapshot is not None
            assert snapshot["challenger_authority"]["challenger_id"] == current.challenger_id
        else:
            assert current == previous
            assert learning.prepared is prepared and learning.pending_origins == pending
            assert not old_pair.controller.closed
            if outcome == "first-win":
                assert not runtime.request_corpus_fit(origin)
                assert runtime._request_corpus_fit_ticket(origin, join_pending=True) is None
            elif outcome == "persistence-failed":
                assert runtime.corpus_fit_failure is not None
                assert delivery is not None and delivery.preparation is not None
                assert delivery.preparation.candidate_pair is not None
                assert delivery.preparation.candidate_pair.controller.closed
            else:
                _append_duration_frame(repository, 999)
                assert runtime.request_corpus_fit(origin)
                runtime.poll_learning_off_path()
                assert len(worker.jobs) == 2
    finally:
        runtime.close()
        harness.activation.close()


def test_stop_refit_requires_new_scored_rows_not_finalization_metadata(ds, tmp_path):
    repository = LearningTrajectoryRepository(str(tmp_path / "stop-refit.sqlite"))
    segment = _segment("open", scored_count=30)
    cursor = repository.begin_segment(segment)
    harness = _harness(
        trajectory_repository=repository,
        fit_partition_digest=lambda: segment.fit_partition_digest,
        fit_worker_factory=_DeliveringCorpusWorker,
        learning_enabled=True,
    )
    runtime = harness.runtime
    origin = CandidateOrigin.PASSIVE_ONLINE
    try:
        learning = runtime._learning
        assert learning is not None
        assert isinstance(learning.worker, _DeliveringCorpusWorker)
        learning.trigger_config = TriggerConfig(min_input_levels=1, min_input_variance=0.0, min_temperature_span_c=0.0)
        assert runtime.request_corpus_fit(origin)
        runtime.poll_learning_off_path()
        first, _ = runtime.poll_learning_off_path()
        assert first is not None and first.message is not None
        repository.finalize(cursor, TrajectoryBreakReason.STOP)
        ticket = runtime._request_corpus_fit_ticket(origin, join_pending=True)
        assert ticket is not None
        runtime.poll_learning_off_path()
        assert runtime._consume_terminal_fit_ticket(ticket, origin)
        assert len(learning.worker.jobs) == 1
        assert learning.prepared is first.preparation

        _append_duration_frame(repository, 99)
        newer = runtime._request_corpus_fit_ticket(origin, join_pending=True)
        assert newer is not None
        runtime.poll_learning_off_path()
        assert learning.pending_request is not None and learning.pending_request.request_id == newer
        assert learning.prepared is first.preparation
        runtime.poll_learning_off_path()
        assert runtime._consume_terminal_fit_ticket(newer, origin)
        assert learning.prepared is first.preparation
        challenger = read_model_challenger()
        assert challenger is not None and challenger.fit_lineage.request_id == first.message.request.request_id
    finally:
        runtime.close()
        harness.activation.close()


def test_teardown_ticket_joins_an_already_submitted_passive_fit(
    tmp_path,
) -> None:
    repository, partition = _reopened_ready_passive_corpus(tmp_path)
    _ControlledDeliveryCorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=repository,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        learning_enabled=True,
    )

    assert harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    harness.runtime.poll_learning_off_path()
    pending = harness.runtime._learning.pending_request
    assert pending is not None
    assert not harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)

    joined_ticket = harness.runtime._request_corpus_fit_ticket(
        CandidateOrigin.PASSIVE_ONLINE,
        join_pending=True,
    )

    assert joined_ticket == pending.request_id
    _ControlledDeliveryCorpusWorker.instances[-1].released = True
    delivery, _evaluation = harness.runtime.poll_learning_off_path()
    assert delivery is not None
    assert harness.runtime._consume_terminal_fit_ticket(
        joined_ticket,
        CandidateOrigin.PASSIVE_ONLINE,
    )
    harness.runtime.close()
    harness.activation.close()


def test_teardown_queues_followup_when_pending_fit_predates_final_corpus(
    tmp_path,
) -> None:
    repository, partition = _reopened_ready_passive_corpus(tmp_path)
    _ControlledDeliveryCorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=repository,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        learning_enabled=True,
    )

    assert harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    harness.runtime.poll_learning_off_path()
    pending = harness.runtime._learning.pending_request
    assert pending is not None
    _finalize_segment(
        repository,
        _segment("stop-finalized", epoch_ms=5_000_000, scored_count=2),
    )

    followup_ticket = harness.runtime._request_corpus_fit_ticket(
        CandidateOrigin.PASSIVE_ONLINE,
        join_pending=True,
    )

    assert followup_ticket is not None
    assert followup_ticket != pending.request_id
    worker = _ControlledDeliveryCorpusWorker.instances[-1]
    worker.released = True
    first_delivery, _evaluation = harness.runtime.poll_learning_off_path()
    assert first_delivery is not None
    harness.runtime.poll_learning_off_path()
    followup = harness.runtime._learning.pending_request
    assert followup is not None
    assert followup.request_id == followup_ticket
    assert followup.fit_corpus != pending.fit_corpus
    second_delivery, _evaluation = harness.runtime.poll_learning_off_path()
    assert second_delivery is not None
    assert harness.runtime._consume_terminal_fit_ticket(
        followup_ticket,
        CandidateOrigin.PASSIVE_ONLINE,
    )
    harness.runtime.close()
    harness.activation.close()


def test_passive_corpus_fit_terminalizes_not_ready_ticket_without_recording_a_run(
    tmp_path,
) -> None:
    repository, partition = _reopened_corpus(tmp_path)
    probe = _CorpusRepositoryProbe(repository)
    _CorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=probe,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_CorpusWorker,
        learning_enabled=True,
    )

    ticket = harness.runtime._request_corpus_fit_ticket(
        CandidateOrigin.PASSIVE_ONLINE,
    )
    assert ticket is not None
    harness.runtime.poll_learning_off_path()

    assert not _CorpusWorker.instances or _CorpusWorker.instances[-1].job is None
    assert all(event[0] != "record" for event in probe.events)
    assert harness.runtime._consume_terminal_fit_ticket(
        ticket,
        CandidateOrigin.PASSIVE_ONLINE,
    )
    harness.runtime.close()
    harness.activation.close()


def test_passive_empty_corpus_terminalizes_ticket_without_disabling_learning(
    tmp_path,
) -> None:
    repository, _partition = _reopened_corpus(tmp_path)
    empty_partition = "f" * 64
    probe = _CorpusRepositoryProbe(repository)
    _CorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=probe,
        fit_partition_digest=lambda: empty_partition,
        fit_worker_factory=_CorpusWorker,
        learning_enabled=True,
    )

    ticket = harness.runtime._request_corpus_fit_ticket(
        CandidateOrigin.PASSIVE_ONLINE,
    )
    assert ticket is not None
    harness.runtime.poll_learning_off_path()

    assert harness.runtime.learning_status()["failure"] is None
    assert not _CorpusWorker.instances or _CorpusWorker.instances[-1].job is None
    assert harness.runtime._consume_terminal_fit_ticket(
        ticket,
        CandidateOrigin.PASSIVE_ONLINE,
    )
    retry = harness.runtime._request_corpus_fit_ticket(
        CandidateOrigin.PASSIVE_ONLINE,
    )
    assert retry is not None
    assert retry != ticket
    harness.runtime.close()
    harness.activation.close()


def test_passive_poll_before_partition_persistence_preserves_later_observations_and_fit(tmp_path) -> None:
    repository, partition = _reopened_ready_passive_corpus(tmp_path)
    probe = _CorpusRepositoryProbe(repository)
    partition_ready = False
    _CorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=probe,
        fit_partition_digest=lambda: partition if partition_ready else None,
        fit_worker_factory=_CorpusWorker,
        learning_enabled=True,
    )
    try:
        ticket = harness.runtime._request_corpus_fit_ticket(CandidateOrigin.PASSIVE_ONLINE)
        assert ticket is not None
        harness.runtime.poll_learning_off_path()

        assert harness.runtime.learning_status()["failure"] is None
        assert not _CorpusWorker.instances or _CorpusWorker.instances[-1].job is None
        assert all(event[0] != "record" for event in probe.events)
        assert harness.runtime._consume_terminal_fit_ticket(ticket, CandidateOrigin.PASSIVE_ONLINE)
        observation = harness.runtime.observe_frame(_frame(1))
        assert observation is not None and observation["eligible"]

        partition_ready = True
        assert harness.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
        harness.runtime.poll_learning_off_path()
        job = _CorpusWorker.instances[-1].job
        assert isinstance(job, GreyFitJob)
        replayed = repository.replay_fit(job.request.request_id)
        assert replayed.identity == repository.snapshot_fit_corpus(partition).identity
    finally:
        harness.runtime.close()
        harness.activation.close()


def test_unresolved_fit_partition_terminalizes_the_queued_request() -> None:
    repository = _CorpusRepositoryProbe(SimpleNamespace())
    harness = _harness(
        trajectory_repository=repository,
        fit_partition_digest=lambda: None,
        fit_worker_factory=_CorpusWorker,
    )

    assert harness.runtime.request_corpus_fit(CandidateOrigin.OPERATOR_CALIBRATION)
    harness.runtime.poll_learning_off_path()

    failure = harness.runtime.learning_status()["failure"]
    assert failure["code"] == "corpus-snapshot-failed"
    assert "compatible" in failure["detail"]
    assert not harness.runtime._corpus_fit_intents
    harness.runtime.close()
    harness.activation.close()


def test_stale_delivery_terminalizes_the_durable_fit_run_as_stale(tmp_path) -> None:
    repository, partition = _reopened_corpus(tmp_path)
    probe = _CorpusRepositoryProbe(repository)
    _CorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=probe,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_DeliveringCorpusWorker,
    )

    assert harness.runtime.request_corpus_fit(CandidateOrigin.OPERATOR_CALIBRATION)
    harness.runtime.poll_learning_off_path()
    delivery = None
    for _ in range(3):
        delivery, _ = harness.runtime.poll_learning_off_path(
            live_origin=CandidateOrigin.PASSIVE_ONLINE,
        )
        if delivery is not None:
            break

    assert delivery is not None

    assert [event[0] for event in probe.events].count("complete") == 0
    assert [event[0] for event in probe.events].count("stale") == 1
    harness.runtime.close()
    harness.activation.close()


def test_process_owner_candidate_lookup_does_not_deadlock_with_off_path_poll() -> None:
    owner = GreyLearningProcessOwner()
    harness = _harness(
        process_owner=owner,
        learning_enabled=True,
    )
    lease = harness.runtime._process_lease
    assert lease is not None
    operation_entered = threading.Event()
    release_operation = threading.Event()
    lookup_finished = threading.Event()

    def hold_off_path_operation(_learning, _identity):
        operation_entered.set()
        assert release_operation.wait(2.0)

    operation = threading.Thread(
        target=owner.run,
        args=(lease, hold_off_path_operation),
    )
    lookup = threading.Thread(
        target=lambda: (owner.prepared(lease), lookup_finished.set()),
    )
    operation.start()
    assert operation_entered.wait(1.0)
    lookup.start()
    try:
        assert lookup_finished.wait(1.0)
    finally:
        release_operation.set()
        operation.join(timeout=2.0)
        lookup.join(timeout=2.0)
        harness.runtime.close()
        harness.activation.close()
        owner.close()


def test_process_learning_owner_rebinds_cumulative_candidate_to_the_next_cook(
    ds,
    tmp_path,
) -> None:
    repository, partition = _reopened_ready_passive_corpus(tmp_path)
    owner = GreyLearningProcessOwner()
    _CorpusWorker.instances.clear()
    first = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_DeliveringCorpusWorker,
        process_owner=owner,
        learning_enabled=True,
    )
    first.runtime.bind_learning_identity("session-a", "cook-a", 0)
    assert first.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    first.runtime.poll_learning_off_path()
    delivery, _ = first.runtime.poll_learning_off_path()
    assert delivery is not None
    prepared = first.runtime._learning.prepared
    assert prepared is not None and prepared.accepted
    candidate_pair = prepared.candidate_pair
    worker = _CorpusWorker.instances[-1]

    first.runtime.close()
    first.activation.close()

    assert owner.learning is not None
    assert owner.learning.prepared is prepared
    assert not worker.closed
    assert candidate_pair is not None
    assert not candidate_pair.controller.closed

    second = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_DeliveringCorpusWorker,
        process_owner=owner,
        learning_enabled=True,
    )
    second.runtime.bind_learning_identity("session-b", "cook-b", 0)

    assert second.runtime._learning is owner.learning
    assert second.runtime._learning.prepared is prepared
    assert second.activation.active_pair is second.active
    assert second.activation.rollback_pair is None
    second.runtime.close()
    second.activation.close()
    owner.close()
    assert worker.closed
    assert candidate_pair.controller.closed


def test_compatible_rebind_before_fit_delivery_exposes_candidate_to_current_runtime(
    ds,
    tmp_path,
) -> None:
    repository, partition = _reopened_ready_passive_corpus(tmp_path)
    owner = GreyLearningProcessOwner()
    probe = _CorpusRepositoryProbe(repository)
    _ControlledDeliveryCorpusWorker.instances.clear()
    first = _harness(
        trajectory_repository=probe,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        process_owner=owner,
        learning_enabled=True,
    )
    first.runtime.bind_learning_identity("session-a", "cook-a", 0)
    assert first.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    first.runtime.poll_learning_off_path()
    worker = _ControlledDeliveryCorpusWorker.instances[-1]

    second = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        process_owner=owner,
        learning_enabled=True,
    )
    second.runtime.bind_learning_identity("session-b", "cook-b", 0)
    worker.released = True

    delivery, _ = first.runtime.poll_learning_off_path()

    assert delivery is not None
    prepared = owner.learning.prepared
    assert prepared is not None and prepared.accepted
    assert second.runtime._current_learning_candidate_pair() is prepared.candidate_pair
    assert [event[0] for event in probe.events].count("complete") == 1
    assert [event[0] for event in probe.events].count("stale") == 0
    first.runtime.close()
    first.activation.close()
    second.runtime.close()
    second.activation.close()
    owner.close()


def test_incompatible_rebind_before_fit_delivery_terminalizes_stale_without_candidate(
    ds,
    tmp_path,
) -> None:
    repository, partition = _reopened_ready_passive_corpus(tmp_path)
    owner = GreyLearningProcessOwner()
    probe = _CorpusRepositoryProbe(repository)
    _ControlledDeliveryCorpusWorker.instances.clear()
    first = _harness(
        trajectory_repository=probe,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        process_owner=owner,
        learning_enabled=True,
    )
    first.runtime.bind_learning_identity("session-a", "cook-a", 0)
    assert first.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    first.runtime.poll_learning_off_path()
    worker = _ControlledDeliveryCorpusWorker.instances[-1]

    second = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        process_owner=owner,
        learning_enabled=True,
    )
    second.runtime.bind_learning_identity("session-b", "cook-b", 1)
    worker.released = True

    delivery, _ = first.runtime.poll_learning_off_path()

    assert delivery is not None
    assert "role-generation-changed" in delivery.stale_reasons
    assert owner.learning.prepared is None
    assert second.runtime._current_learning_candidate_pair() is None
    assert [event[0] for event in probe.events].count("complete") == 0
    assert [event[0] for event in probe.events].count("stale") == 1
    first.runtime.close()
    first.activation.close()
    second.runtime.close()
    second.activation.close()
    owner.close()


def test_rebound_runtime_rejects_duplicate_passive_fit_while_process_fit_is_pending(
    ds,
    tmp_path,
) -> None:
    repository, partition = _reopened_ready_passive_corpus(tmp_path)
    owner = GreyLearningProcessOwner()
    _ControlledDeliveryCorpusWorker.instances.clear()
    first = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        process_owner=owner,
        learning_enabled=True,
    )
    first.runtime.bind_learning_identity("session-a", "cook-a", 0)
    assert first.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    first.runtime.poll_learning_off_path()
    assert owner.learning is not None
    assert owner.learning.pending_request is not None

    second = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        process_owner=owner,
        learning_enabled=True,
    )
    second.runtime.bind_learning_identity("session-b", "cook-b", 0)

    assert not second.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    first.runtime.close()
    first.activation.close()
    second.runtime.close()
    second.activation.close()
    owner.close()


def test_replace_owned_prepared_supersedes_passive_candidate_after_durable_rejection(
    monkeypatch,
    ds,
    tmp_path,
) -> None:
    repository, partition = _reopened_ready_passive_corpus(tmp_path)
    owner = GreyLearningProcessOwner()
    _ControlledDeliveryCorpusWorker.instances.clear()
    first = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        process_owner=owner,
        learning_enabled=True,
    )
    first.runtime.bind_learning_identity("session-a", "cook-a", 0)
    assert first.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    first.runtime.poll_learning_off_path()
    worker = _ControlledDeliveryCorpusWorker.instances[-1]
    worker.released = True
    delivery, _ = first.runtime.poll_learning_off_path()
    assert delivery is not None
    prepared = owner.learning.prepared
    assert prepared is not None and prepared.accepted
    old_pair = prepared.candidate_pair
    assert old_pair is not None

    second = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        process_owner=owner,
    )
    second.runtime.bind_learning_identity("session-b", "cook-b", 0)
    newer_ticket = second.runtime._request_corpus_fit_ticket(
        CandidateOrigin.OPERATOR_CALIBRATION,
        replace_owned_prepared=True,
    )
    assert newer_ticket is not None
    closed_when_persisted = []
    submit_evidence = second.persistence.submit_evidence

    def record_close_state(record):
        closed_when_persisted.append(old_pair.controller.closed)
        return submit_evidence(record)

    monkeypatch.setattr(second.persistence, "submit_evidence", record_close_state)

    assert second.runtime.poll_learning_off_path() == (None, None)

    assert closed_when_persisted == [False]
    assert owner.learning.prepared is None
    assert old_pair.controller.closed
    assert worker.job.request.request_id == newer_ticket
    rejection = second.persistence.evidence[-1].payload
    assert rejection.rejection_reasons == ("superseded-by-newer-cumulative-fit",)
    first.runtime.close()
    first.activation.close()
    second.runtime.close()
    second.activation.close()
    owner.close()
    assert old_pair.controller.closed


def test_replace_owned_prepared_persistence_failure_preserves_old_and_stales_new_fit(
    ds,
    tmp_path,
) -> None:
    repository, partition = _reopened_ready_passive_corpus(tmp_path)
    owner = GreyLearningProcessOwner()
    probe = _CorpusRepositoryProbe(repository)
    _ControlledDeliveryCorpusWorker.instances.clear()
    first = _harness(
        trajectory_repository=probe,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        process_owner=owner,
        learning_enabled=True,
    )
    first.runtime.bind_learning_identity("session-a", "cook-a", 0)
    assert first.runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
    first.runtime.poll_learning_off_path()
    worker = _ControlledDeliveryCorpusWorker.instances[-1]
    worker.released = True
    first.runtime.poll_learning_off_path()
    prepared = owner.learning.prepared
    assert prepared is not None and prepared.accepted
    old_pair = prepared.candidate_pair
    assert old_pair is not None

    second = _harness(
        trajectory_repository=probe,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        process_owner=owner,
    )
    second.runtime.bind_learning_identity("session-b", "cook-b", 0)
    newer_ticket = second.runtime._request_corpus_fit_ticket(
        CandidateOrigin.OPERATOR_CALIBRATION,
        replace_owned_prepared=True,
    )
    assert newer_ticket is not None
    second.persistence.accept_evidence = False

    assert second.runtime.poll_learning_off_path() == (None, None)
    assert owner.learning.prepared is prepared
    assert not old_pair.controller.closed
    assert owner.learning.pending_request.request_id == newer_ticket

    second.persistence.accept_evidence = True
    delivery, _ = second.runtime.poll_learning_off_path()
    assert delivery.message.request.request_id == newer_ticket
    assert delivery.stale_reasons == ("candidate-supersession-persistence-failed",)
    assert owner.learning.prepared is prepared
    assert not old_pair.controller.closed
    assert second.runtime._corpus_fit_failure[0] == "candidate-supersession-persistence-failed"
    assert [event[0] for event in probe.events].count("stale") == 1
    assert second.runtime._consume_terminal_fit_ticket(
        newer_ticket,
        CandidateOrigin.OPERATOR_CALIBRATION,
    )
    first.runtime.close()
    first.activation.close()
    second.runtime.close()
    second.activation.close()
    owner.close()
    assert old_pair.controller.closed


def test_replace_owned_prepared_protects_operator_calibration_candidate(
    ds,
    tmp_path,
) -> None:
    repository, partition = _reopened_ready_passive_corpus(tmp_path)
    owner = GreyLearningProcessOwner()
    _ControlledDeliveryCorpusWorker.instances.clear()
    first = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        process_owner=owner,
        learning_enabled=True,
    )
    first.runtime.bind_learning_identity("session-a", "cook-a", 0)
    preparation, _evaluation, components = _operator_candidate(first)
    durable = _seed_durable_challenger(
        first,
        preparation,
        phase="evaluating",
    )
    assert owner.learning is not None
    owner.learning.restore_persisted_challenger(
        preparation,
        evaluation_epoch=0,
        consecutive_wins=0,
    )
    first.runtime.close()
    first.activation.close()

    second = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_ControlledDeliveryCorpusWorker,
        process_owner=owner,
        learning_enabled=True,
    )
    second.runtime.bind_learning_identity("session-b", "cook-b", 0)
    ticket = second.runtime._request_corpus_fit_ticket(
        CandidateOrigin.OPERATOR_CALIBRATION,
        replace_owned_prepared=True,
    )
    assert ticket is not None

    assert second.runtime.poll_learning_off_path() == (None, None)
    assert owner.learning.prepared is preparation
    assert not components.estimator.closed
    assert not components.controller.closed
    assert _ControlledDeliveryCorpusWorker.instances[-1].job is None
    rejection = second.persistence.evidence[-1].payload
    assert rejection.rejection_reasons == ("superseded-by-prepared-operator-calibration-candidate",)
    assert read_model_challenger() == durable
    assert second.runtime._consume_terminal_fit_ticket(
        ticket,
        CandidateOrigin.OPERATOR_CALIBRATION,
    )
    second.runtime.close()
    second.activation.close()
    owner.close()
    assert components.estimator.closed
    assert components.controller.closed


def test_explicit_calibration_schedules_from_the_corpus_when_passive_fits_are_disabled(
    tmp_path,
) -> None:
    repository, partition = _reopened_corpus(tmp_path)
    _CorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_CorpusWorker,
        learning_enabled=False,
    )

    harness.runtime.request_corpus_fit(CandidateOrigin.OPERATOR_CALIBRATION)
    harness.runtime.poll_learning_off_path()

    job = _CorpusWorker.instances[-1].job
    assert isinstance(job, GreyFitJob)
    assert job.request.origin is CandidateOrigin.OPERATOR_CALIBRATION
    assert harness.activation.active_pair is harness.active
    assert harness.activation.rollback_pair is None
    harness.runtime.close()
    harness.activation.close()


def test_incomplete_calibration_manifest_is_a_qualification_blocker(
    ds,
    tmp_path,
) -> None:
    repository, partition = _reopened_corpus(tmp_path)
    _CorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_DeliveringCorpusWorker,
        learning_enabled=False,
    )

    harness.runtime.request_corpus_fit(CandidateOrigin.OPERATOR_CALIBRATION)
    harness.runtime.poll_learning_off_path()

    job = _CorpusWorker.instances[-1].job
    assert isinstance(job, GreyFitJob)
    assert harness.runtime._calibration_manifest_for_corpus(job.corpus) is None
    delivery = None
    for _ in range(3):
        delivery, _ = harness.runtime.poll_learning_off_path(
            live_origin=CandidateOrigin.OPERATOR_CALIBRATION,
        )
        if delivery is not None:
            break
    assert delivery is not None
    assert delivery.preparation.candidate_pair.controller.closed
    durable = read_model_challenger()
    assert durable is not None
    assert durable.phase == "retired"
    assert durable.retirement_reason == "calibration-manifest"
    assert harness.runtime.learning_status()["failure"] is None
    assert harness.runtime._learning is not None
    assert harness.runtime._learning.prepared is None
    harness.runtime.close()
    harness.activation.close()


def test_calibration_manifest_binds_one_complete_run_from_the_fit_corpus(
    tmp_path,
) -> None:
    repository, partition = _reopened_corpus(tmp_path)
    _CorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_CorpusWorker,
        learning_enabled=False,
    )
    harness.runtime.request_corpus_fit(CandidateOrigin.OPERATOR_CALIBRATION)
    harness.runtime.poll_learning_off_path()
    job = _CorpusWorker.instances[-1].job
    assert isinstance(job, GreyFitJob)

    segment = repository.read_segment("segment-b")
    assert segment is not None
    frame = next(item for item in segment.scored_hold_frames if item.calibration_origin)
    stage_order = ("low", "middle", "high", "coast")

    def allocation(load: float) -> AllocationEvidence:
        return AllocationEvidence(
            normalized_combustion_load=load,
            auger_duty=load,
            fan_duty=None,
            u_max=1.0,
            fan_min_pct=0.0,
            fan_max_pct=100.0,
            fan_enabled=False,
            auger_clamp_reason=AllocationClampReason.NONE,
            fan_clamp_reason=AllocationClampReason.NONE,
            allocator_revision=2,
        )

    records = []
    for index, stage in enumerate(stage_order):
        probe_q = 0.0 if stage == "coast" else 0.1
        combined_q = 0.3 + probe_q
        records.append(
            ModelEvidenceRecord(
                evidence_id=f"calibration-{stage}",
                kind=EvidenceKind.CALIBRATION_SUMMARY,
                session_id=segment.trajectory_session_id,
                cook_id=segment.cook_id,
                timestamp_ms=frame.wall_start_ms + index,
                role_generation=4,
                model_digest="a" * 64,
                provenance_digest="b" * 64,
                payload=CalibrationSummaryEvidence(
                    accepted=True,
                    probe_count=0 if stage == "coast" else 1,
                    result_revision=index + 1,
                    frame_start_ms=frame.monotonic_start_ms,
                    frame_end_ms=frame.monotonic_end_ms,
                    command_revision=17,
                    command_action="start",
                    baseline_q=0.3,
                    probe_q=probe_q,
                    combined_q=combined_q,
                    baseline_allocation=allocation(0.3),
                    combined_allocation=allocation(combined_q),
                    scheduled_on_seconds=6.0,
                    delivered_on_seconds=6.0,
                    status="active",
                    stage=stage,
                    completed_stages=stage_order[:index],
                    continuous=True,
                ),
            )
        )
    first = records[0]
    newer_incomplete_run = ModelEvidenceRecord(
        evidence_id="calibration-newer-low",
        kind=first.kind,
        session_id=first.session_id,
        cook_id=first.cook_id,
        timestamp_ms=frame.wall_start_ms + len(stage_order),
        role_generation=first.role_generation,
        model_digest=first.model_digest,
        provenance_digest=first.provenance_digest,
        payload=replace(
            first.payload,
            result_revision=len(stage_order) + 1,
            command_revision=18,
        ),
    )
    append_model_evidence(
        [*records, newer_incomplete_run],
        database_path=repository._database_path,
    )

    assert harness.runtime._calibration_manifest_for_corpus(job.corpus) == {
        "command_revision": 17,
        "session_id": segment.trajectory_session_id,
        "completed_stages": list(stage_order),
        "stage_evidence_ids": [record.evidence_id for record in records],
    }
    harness.runtime.close()
    harness.activation.close()


def test_incompatible_partition_is_excluded_without_touching_model_authority(
    tmp_path,
) -> None:
    repository, partition = _reopened_corpus(tmp_path, include_incompatible=True)
    _CorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_CorpusWorker,
    )
    incumbent = harness.activation.active_pair

    harness.runtime.request_corpus_fit(CandidateOrigin.OPERATOR_CALIBRATION)
    harness.runtime.poll_learning_off_path()

    job = _CorpusWorker.instances[-1].job
    assert tuple(segment.segment_id for segment in job.segments) == (
        "segment-a",
        "segment-b",
    )
    assert harness.activation.active_pair is incumbent
    assert incumbent.authorized
    assert harness.activation.rollback_pair is None
    harness.runtime.close()
    harness.activation.close()


@pytest.mark.parametrize(
    ("failure_stage", "failure_code"),
    (
        ("snapshot", "corpus-snapshot-failed"),
        ("record", "fit-run-persistence-failed"),
        ("submission", "fit-submission-failed"),
    ),
)
def test_corpus_failures_disable_learning_without_changing_control_authority(
    tmp_path,
    failure_stage,
    failure_code,
) -> None:
    repository, partition = _reopened_corpus(tmp_path)
    probe = _CorpusRepositoryProbe(
        repository,
        snapshot_error=(RuntimeError("corpus corrupt") if failure_stage == "snapshot" else None),
        record_error=(RuntimeError("fit lineage unavailable") if failure_stage == "record" else None),
    )
    worker_factory = _SubmissionFailureWorker if failure_stage == "submission" else _CorpusWorker
    _CorpusWorker.instances.clear()
    harness = _harness(
        trajectory_repository=probe,
        fit_partition_digest=lambda: partition,
        fit_worker_factory=worker_factory,
    )
    incumbent = harness.activation.active_pair
    rollback = harness.activation.rollback_pair

    harness.runtime.request_corpus_fit(CandidateOrigin.OPERATOR_CALIBRATION)
    harness.runtime.poll_learning_off_path()

    failure = harness.runtime.learning_status()["failure"]
    assert failure["code"] == failure_code
    assert harness.activation.active_pair is incumbent
    assert harness.activation.rollback_pair is rollback
    assert incumbent.authorized
    assert not incumbent.closed
    harness.runtime.close()
    harness.activation.close()


def test_promotion_and_rollback_preserve_the_compatible_fit_corpus(ds, tmp_path) -> None:
    repository, partition = _reopened_corpus(tmp_path)
    harness = _harness(
        trajectory_repository=_CorpusRepositoryProbe(repository),
        fit_partition_digest=lambda: partition,
        fit_worker_factory=_CorpusWorker,
    )
    before = repository.snapshot_fit_corpus(partition).identity
    identity_before = harness.runtime.learning_identity()
    incumbent = harness.activation.active_pair
    harness.activation.bind_estimator_seed_source(
        lambda theta, n_delay: EstimatorSeed(
            delay_states=(0.4,) * n_delay,
            chamber_temperature_c=110.0,
            disturbance=0.0,
            segment_id="segment-rollback",
            pre_roll_digest="c" * 64,
            pre_roll_frame_count=ceil(3 * theta / 20.0),
            required_frame_count=ceil(3 * theta / 20.0),
            status="exact",
        )
    )
    preparation, evaluation, _components = _operator_candidate(
        harness,
        fit_corpus=before,
    )
    _seed_durable_challenger(
        harness,
        preparation,
        phase="qualified",
        decision_id=evaluation.decision_id,
    )
    transaction_id = harness.runtime.prepare_automatic_activation(
        preparation,
        ActivationPolicy.CAUSAL_AUTO,
        evaluation,
    )
    assert transaction_id
    assert harness.activation.advance_activation() is False
    assert harness.activation.advance_activation() is True

    harness.runtime.sync_activation_generation()
    candidate = harness.activation.active_pair
    promoted_identity = harness.runtime.learning_identity()
    assert candidate.descriptor.model_digest == preparation.candidate_digest
    assert harness.activation.rollback_pair is incumbent
    assert repository.snapshot_fit_corpus(partition).identity == before

    assert promoted_identity.incumbent_digest == candidate.descriptor.model_digest
    assert promoted_identity.role_generation != identity_before.role_generation
    assert harness.activation.rollback_activation("operator rollback")
    harness.runtime.sync_activation_generation()
    rolled_back_identity = harness.runtime.learning_identity()

    assert harness.activation.active_pair is incumbent
    assert repository.snapshot_fit_corpus(partition).identity == before
    assert rolled_back_identity.incumbent_digest == incumbent.descriptor.model_digest
    assert rolled_back_identity.role_generation != promoted_identity.role_generation
    harness.runtime.close()
    harness.activation.close()


@pytest.mark.parametrize(
    ("preparation", "policy", "message"),
    (
        (SimpleNamespace(), object(), "causal-auto"),
        (
            SimpleNamespace(),
            ActivationPolicy.CAUSAL_AUTO,
            "candidate preparation is incomplete",
        ),
    ),
)
def test_automatic_activation_rejects_wrong_policy_or_incomplete_preparation(
    preparation,
    policy,
    message,
) -> None:
    harness = _harness()

    with pytest.raises(ValueError, match=message):
        harness.runtime.prepare_automatic_activation(preparation, policy)

    assert harness.activation.active_pair is harness.active
    harness.runtime.close()
    harness.activation.close()


def test_orchestrator_start_failure_closes_partial_learning_owner(monkeypatch) -> None:
    instances = []

    class _FailingLearning:
        def __init__(self, **_kwargs) -> None:
            self.closed = False
            instances.append(self)

        def start(self) -> None:
            raise RuntimeError("start failed")

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(
        "controller.model_learning.grey_runtime.GreyLearningOrchestrator",
        _FailingLearning,
    )

    with pytest.raises(RuntimeError, match="start failed"):
        _harness(learning_enabled=True)

    assert instances[0].closed


def test_rejected_combined_confidence_submission_does_not_trace_assessment() -> None:
    traces = []
    harness = _harness(append_trace=lambda records: traces.extend(records))
    preparation, evaluation, components = _automatic_candidate(harness)
    harness.persistence.accept_confidence = False

    with pytest.raises(RuntimeError, match="activation-confidence-not-durable"):
        harness.runtime._persist_candidate_evaluation(evaluation, preparation)

    assert traces == []
    _close_prepared_candidate(preparation)
    assert components.estimator.closed
    assert components.controller.closed
    harness.runtime.close()
    harness.activation.close()


def test_rejected_evaluation_persists_causal_blocker_and_projects_once(
    monkeypatch,
    ds,
) -> None:
    evaluation = EvaluationDecision(
        decision_id="c" * 64,
        accepted=False,
        role_generation=0,
        candidate_generation=1,
        incumbent_digest=_descriptor().model_digest,
        challenger_digest="d" * 64,
        scores=_COMPLETE_SCORES,
        consecutive_wins=0,
        blockers=("candidate-confidence-low",),
    )
    instances = []

    class _Learning:
        prepared = None
        evaluation_config = EvaluationConfig(required_consecutive_wins=2)

        def __init__(self, **_kwargs) -> None:
            self.closed = False
            instances.append(self)

        def start(self) -> None:
            return None

        def poll_fit_off_path(self, **_kwargs):
            return None

        def evaluate_ready_off_path(self):
            return evaluation

        def observe_completed_frame(self, _frame, *, identifiability):
            assert identifiability == 1.0
            return SimpleNamespace(
                history=SimpleNamespace(accepted=True, reasons=()),
                completed_forecasts=(),
                request=None,
                trigger=TriggerDecision(False, ("minimum-observed-duration",), 0.125, 3),
            )

        def register_causal_forecasts(self, *_args, **_kwargs):
            return ()

        def update_identity(self, *_args, **_kwargs) -> None:
            self._release_prepared()
            self._reset_prepared_evaluation()

        def _release_prepared(self) -> None:
            prepared = self.prepared
            self.prepared = None
            if prepared is not None and prepared.accepted:
                _close_prepared_candidate(prepared)

        def _reset_prepared_evaluation(self) -> None:
            return None

        def retire_evaluated_candidate(self, _evaluation) -> bool:
            self._release_prepared()
            self._reset_prepared_evaluation()
            return True

        def close(self) -> None:
            self._release_prepared()
            self.closed = True

    monkeypatch.setattr(
        "controller.model_learning.grey_runtime.GreyLearningOrchestrator",
        _Learning,
    )
    harness = _harness(learning_enabled=True)
    preparation, candidate_evaluation, components = _automatic_candidate(harness)
    instances[0].prepared = preparation
    evaluation = replace(
        evaluation,
        role_generation=candidate_evaluation.role_generation,
        candidate_generation=candidate_evaluation.candidate_generation,
        incumbent_digest=candidate_evaluation.incumbent_digest,
        challenger_digest=candidate_evaluation.challenger_digest,
        completed_origins=candidate_evaluation.completed_origins,
    )
    _seed_durable_challenger(
        harness,
        preparation,
        phase="evaluating",
    )

    delivery, projected = harness.runtime.poll_learning_off_path()
    outcome = harness.runtime.observe_frame(_frame())

    assert delivery is None
    assert projected is not None
    assert outcome["evaluation_payload"] == projected
    assert outcome["confidence_accepted"] is False
    assert outcome["input_variance"] == 0.125
    assert outcome["input_levels"] == 3
    assert harness.persistence.confidence_preceding[-1][0].schema_version == MODEL_EVIDENCE_SCHEMA_VERSION
    assessment = harness.persistence.confidence_preceding[-1][0].payload
    assert assessment.rejection_reasons == ("candidate-confidence-low",)
    retained = read_model_challenger()
    assert retained is not None and retained.phase == "evaluating"
    assert instances[0].prepared is preparation
    assert not components.estimator.closed
    assert not components.controller.closed
    assert harness.persistence.confidence[-1].payload.reason == "candidate-confidence-low"
    assert harness.runtime.observation_failure(_frame(), RuntimeError("boom"))["rejection_reasons"] == (
        "learner-exception",
    )
    assert harness.runtime.poll_learning_off_path() == (None, None)
    assert len(harness.persistence.confidence) == 1
    assert retained.evaluation_round == 1
    assert read_model_challenger() == retained
    assert harness.runtime._corpus_fit_failure is None
    evaluation = replace(evaluation, decision_id="d" * 64)
    assert harness.runtime.poll_learning_off_path()[1] is not None
    assert harness.activation.confidence_persisted(evaluation.decision_id)
    harness.runtime.bind_learning_identity("next", "cook", 1)
    assert not harness.activation.confidence_persisted(evaluation.decision_id)
    assert harness.runtime.observe_frame(replace(_frame(), role_generation=1))["evaluation_payload"] is None
    assert components.estimator.closed
    assert components.controller.closed
    harness.runtime.close()
    harness.activation.close()


def test_candidate_assessment_uses_activation_fifo_when_unrelated_evidence_is_rejected(
    monkeypatch,
    ds,
) -> None:
    evaluation = EvaluationDecision(
        decision_id="e" * 64,
        accepted=False,
        role_generation=0,
        candidate_generation=1,
        incumbent_digest=_descriptor().model_digest,
        challenger_digest="f" * 64,
        scores=_COMPLETE_SCORES,
        consecutive_wins=0,
        blockers=("stale-session",),
    )
    instances = []

    class _Learning:
        prepared = None
        evaluation_config = EvaluationConfig(required_consecutive_wins=2)

        def __init__(self, **_kwargs) -> None:
            instances.append(self)

        def start(self) -> None:
            return None

        def poll_fit_off_path(self, **_kwargs):
            return None

        def evaluate_ready_off_path(self):
            return evaluation

        def _release_prepared(self) -> None:
            prepared = self.prepared
            self.prepared = None
            if prepared is not None and prepared.accepted:
                _close_prepared_candidate(prepared)

        def _reset_prepared_evaluation(self) -> None:
            return None

        def retire_evaluated_candidate(self, _evaluation) -> bool:
            self._release_prepared()
            self._reset_prepared_evaluation()
            return True

        def close(self) -> None:
            self._release_prepared()

    monkeypatch.setattr(
        "controller.model_learning.grey_runtime.GreyLearningOrchestrator",
        _Learning,
    )
    harness = _harness(learning_enabled=True)
    preparation, candidate_evaluation, components = _automatic_candidate(harness)
    instances[0].prepared = preparation
    evaluation = replace(
        evaluation,
        role_generation=candidate_evaluation.role_generation,
        candidate_generation=candidate_evaluation.candidate_generation,
        incumbent_digest=candidate_evaluation.incumbent_digest,
        challenger_digest=candidate_evaluation.challenger_digest,
        completed_origins=candidate_evaluation.completed_origins,
    )
    _seed_durable_challenger(
        harness,
        preparation,
        phase="evaluating",
    )
    harness.persistence.accept_evidence = False

    harness.runtime.poll_learning_off_path()

    assert harness.persistence.evidence == []
    assert len(harness.persistence.confidence) == 1
    assert len(harness.persistence.confidence_preceding) == 1
    assert harness.persistence.confidence_preceding[0][0].schema_version == MODEL_EVIDENCE_SCHEMA_VERSION
    assert harness.persistence.confidence_preceding[0][0].payload.decision_id == evaluation.decision_id
    assert instances[0].prepared is preparation
    assert not components.estimator.closed
    assert not components.controller.closed
    assert harness.activation.active_pair is harness.active
    harness.runtime.close()
    assert components.estimator.closed
    assert components.controller.closed
    harness.activation.close()


def test_successful_poll_hands_off_once_and_deduplicates_confidence(
    monkeypatch,
    ds,
) -> None:
    instances = []

    class _Learning:
        prepared = None
        evaluation_config = EvaluationConfig(required_consecutive_wins=2)

        def __init__(self, **_kwargs) -> None:
            self.evaluation = None
            self.handoffs = []
            instances.append(self)

        def start(self) -> None:
            return None

        def poll_fit_off_path(self, **_kwargs):
            return None

        def evaluate_ready_off_path(self):
            return self.evaluation

        def handoff_if_ready(self, **kwargs) -> None:
            self.handoffs.append(kwargs)

        def _release_prepared(self) -> None:
            prepared = self.prepared
            self.prepared = None
            if prepared is not None and prepared.accepted:
                _close_prepared_candidate(prepared)

        def _reset_prepared_evaluation(self) -> None:
            self.evaluation = None

        def close(self) -> None:
            self._release_prepared()

    monkeypatch.setattr(
        "controller.model_learning.grey_runtime.GreyLearningOrchestrator",
        _Learning,
    )
    harness = _harness(learning_enabled=True)
    preparation, evaluation, components = _automatic_candidate(harness)
    instances[0].prepared = preparation
    instances[0].evaluation = evaluation
    _seed_durable_challenger(
        harness,
        preparation,
        phase="evaluating",
        wins=1,
    )

    first = harness.runtime.poll_learning_off_path()
    second = harness.runtime.poll_learning_off_path()

    assert first[1] is not None
    assert second == (None, None)
    assert len(instances[0].handoffs) == 1
    assert len(harness.persistence.confidence) == 1
    assert harness.activation.active_pair is harness.active
    harness.runtime.close()
    assert components.estimator.closed
    assert components.controller.closed
    harness.activation.close()


def test_trace_projection_failure_terminates_activation_without_losing_evidence(
    monkeypatch,
    ds,
) -> None:
    instances = []

    class _Learning:
        prepared = None
        evaluation_config = EvaluationConfig(required_consecutive_wins=2)

        def __init__(self, **_kwargs) -> None:
            self.evaluation = None
            instances.append(self)

        def start(self) -> None:
            return None

        def poll_fit_off_path(self, **_kwargs):
            return None

        def evaluate_ready_off_path(self):
            return self.evaluation

        def handoff_if_ready(self, **_kwargs) -> None:
            return None

        def _release_prepared(self) -> None:
            prepared = self.prepared
            self.prepared = None
            if prepared is not None and prepared.accepted:
                _close_prepared_candidate(prepared)

        def _reset_prepared_evaluation(self) -> None:
            self.evaluation = None

        def close(self) -> None:
            self._release_prepared()

    monkeypatch.setattr(
        "controller.model_learning.grey_runtime.GreyLearningOrchestrator",
        _Learning,
    )

    def fail_trace(records):
        raise RuntimeError("trace unavailable")

    harness = _harness(learning_enabled=True, append_trace=fail_trace)
    preparation, evaluation, components = _automatic_candidate(harness)
    instances[0].prepared = preparation
    instances[0].evaluation = evaluation
    _seed_durable_challenger(
        harness,
        preparation,
        phase="evaluating",
    )

    harness.runtime.poll_learning_off_path()

    assert harness.persistence.evidence == []
    assert len(harness.persistence.confidence_preceding) == 1
    assert len(harness.persistence.confidence_preceding[0]) == 1
    assert harness.persistence.confidence_preceding[0][0].payload.decision_id == evaluation.decision_id
    assert harness.activation.terminated_reason == ("learning lifecycle trace failed: trace unavailable")
    harness.runtime.close()
    assert components.estimator.closed
    assert components.controller.closed
    harness.activation.close()


def test_operator_can_recover_from_a_loss_with_two_complete_wins_before_handoff(
    monkeypatch,
    ds,
) -> None:

    instances = []

    class _Learning:
        evaluation_config = EvaluationConfig(required_consecutive_wins=2)

        def __init__(self, **_kwargs) -> None:
            self.prepared = None
            self.evaluations = []
            self.last_evaluation = None
            self.handoffs = []
            self._ownership_transferred = False
            instances.append(self)

        def start(self) -> None:
            return None

        def poll_fit_off_path(self, **_kwargs):
            return None

        def evaluate_ready_off_path(self):
            self.last_evaluation = self.evaluations.pop(0) if self.evaluations else None
            return self.last_evaluation

        def handoff_if_ready(
            self,
            *,
            confidence_accepted,
            online_enabled,
            prepare,
        ):
            outcome = handoff_candidate(
                self.prepared,
                evaluation=self.last_evaluation,
                confidence_accepted=confidence_accepted,
                online_enabled=online_enabled,
                prepare=prepare,
                install=lambda _pair: pytest.fail("the fit pipeline must never install a candidate"),
            )
            self.handoffs.append(outcome)
            self._ownership_transferred = not outcome.blockers
            return outcome

        def _release_prepared(self) -> None:
            prepared = self.prepared
            self.prepared = None
            if prepared is not None and prepared.accepted and not self._ownership_transferred:
                _close_prepared_candidate(prepared)

        def _reset_prepared_evaluation(self) -> None:
            self.last_evaluation = None

        def close(self) -> None:
            self._release_prepared()

    monkeypatch.setattr(
        "controller.model_learning.grey_runtime.GreyLearningOrchestrator",
        _Learning,
    )
    store = _CheckpointStore()
    harness = _harness(
        learning_enabled=False,
        checkpoint_store=store,
        trajectory_repository=SimpleNamespace(),
        fit_partition_digest=lambda: "f" * 64,
    )
    preparation, winning, components = _operator_candidate(harness)
    loss = replace(
        winning,
        decision_id="0" * 64,
        accepted=False,
        consecutive_wins=0,
        blockers=("absolute-rmse-600",),
    )
    first = replace(
        winning,
        decision_id="1" * 64,
        accepted=False,
        consecutive_wins=1,
    )
    second = replace(
        winning,
        decision_id="2" * 64,
        accepted=True,
        consecutive_wins=2,
    )
    instances[0].prepared = preparation
    instances[0].evaluations = [loss, first, second]
    _seed_durable_challenger(
        harness,
        preparation,
        phase="evaluating",
    )
    incumbent = harness.activation.active_pair
    harness.runtime._restore_revalidation_candidate_digest = preparation.candidate_digest

    harness.runtime.poll_learning_off_path()

    after_loss = read_model_challenger()
    assert after_loss is not None
    assert after_loss.phase == "evaluating"
    assert after_loss.evaluation_round == 1
    assert after_loss.consecutive_wins == 0
    assert harness.runtime._restore_revalidation_candidate_digest == preparation.candidate_digest
    assert not instances[0].handoffs
    assert not components.estimator.closed
    assert not components.controller.closed
    harness.runtime.poll_learning_off_path()

    after_first = read_model_challenger()
    assert after_first is not None
    assert after_first.phase == "evaluating"
    assert after_first.evaluation_round == 2
    assert after_first.consecutive_wins == 1
    assert not harness.activation.confidence_persisted(loss.decision_id)
    assert not harness.activation.activation_pending
    assert harness.activation.active_pair is incumbent
    assert incumbent.authorized

    harness.runtime.poll_learning_off_path()

    activating = read_model_challenger()
    assert activating is not None
    assert activating.phase == "activating"
    assert activating.evaluation_round == 3
    assert activating.consecutive_wins == 2
    assert harness.runtime._restore_revalidation_candidate_digest is None
    assert activating.activation_transaction_id is not None
    assert activating.origin is CandidateOrigin.OPERATOR_CALIBRATION
    assert activating.policy is ActivationPolicy.CAUSAL_AUTO
    assert harness.activation.activation_pending
    prepared = read_model_activation()
    assert prepared is not None
    assert prepared.phase == "prepared"
    assert prepared.origin == CandidateOrigin.OPERATOR_CALIBRATION.value
    assert prepared.policy == ActivationPolicy.CAUSAL_AUTO.value
    assert harness.activation.active_pair is incumbent
    assert incumbent.authorized
    assert not incumbent.closed
    assert len(instances[0].handoffs) == 1
    assert store.snapshots == []
    assert harness.runtime.learning_status()["status"] == "activating"
    harness.runtime.close()
    harness.activation.close()
    assert components.estimator.closed
    assert components.controller.closed


def test_learning_status_projects_queued_running_preparing_and_handoff_states(
    monkeypatch,
) -> None:
    entered = threading.Event()
    release = threading.Event()
    instances = []

    class _Learning:
        evaluation_config = EvaluationConfig(required_consecutive_wins=2)

        def __init__(self, **_kwargs) -> None:
            self.pending_request = None
            self.worker = SimpleNamespace(busy=False)
            self.prepared = None
            self.handoff = None
            instances.append(self)

        def start(self) -> None:
            return None

        def poll_fit_off_path(self, **_kwargs):
            entered.set()
            assert release.wait(2.0)

        def evaluate_ready_off_path(self):
            return None

        def _release_prepared(self) -> None:
            self.prepared = None

        def _reset_prepared_evaluation(self) -> None:
            self.handoff = None

        def close(self) -> None:
            self._release_prepared()

    monkeypatch.setattr(
        "controller.model_learning.grey_runtime.GreyLearningOrchestrator",
        _Learning,
    )
    harness = _harness(learning_enabled=True)
    learning = instances[0]
    identity = harness.runtime.learning_identity()
    learning.pending_request = FitRequest(
        request_id="q" * 64,
        origin=CandidateOrigin.PASSIVE_ONLINE,
        fit_corpus=_corpus("queued-status"),
        configuration_digest=identity.configuration_digest,
        parent_incumbent_digest=identity.incumbent_digest,
        parent_incumbent_generation=identity.role_generation,
        candidate_generation=identity.candidate_generation,
    )

    assert harness.runtime.learning_status()["fit_status"] == "queued"
    learning.worker.busy = True
    assert harness.runtime.learning_status()["fit_status"] == "running"

    learning.pending_request = None
    polling = threading.Thread(
        target=harness.runtime.poll_learning_off_path,
        kwargs={"live_origin": CandidateOrigin.PASSIVE_ONLINE},
    )
    polling.start()
    assert entered.wait(2.0)
    assert harness.runtime.learning_status()["fit_status"] == "running"
    release.set()
    polling.join(2.0)
    assert not polling.is_alive()

    learning.handoff = SimpleNamespace(status=LearningStatus.ACTIVE)
    assert harness.runtime.learning_status()["status"] == "active"
    harness.runtime.close()
    harness.activation.close()


def test_observation_rejects_invalid_public_input_without_owner_change() -> None:
    harness = _harness()
    incumbent = harness.activation.active_pair

    with pytest.raises(TypeError, match="FrameObservation"):
        harness.runtime.observe_frame(SimpleNamespace())

    assert harness.activation.active_pair is incumbent
    assert incumbent.authorized
    harness.runtime.close()
    harness.activation.close()


@pytest.mark.parametrize("estimator_kind", ("ekf", "kf"))
def test_automatic_activation_prepares_one_inert_owner_without_installing_output(
    estimator_kind,
    ds,
) -> None:
    harness = _harness(estimator_kind=estimator_kind)
    incumbent = harness.activation.active_pair
    preparation, evaluation, components = _automatic_candidate(harness)
    _seed_durable_challenger(
        harness,
        preparation,
        phase="qualified",
        decision_id=evaluation.decision_id,
    )

    transaction_id = harness.runtime.prepare_automatic_activation(
        preparation,
        ActivationPolicy.CAUSAL_AUTO,
        evaluation,
    )

    assert transaction_id
    assert harness.activation.active_pair is incumbent
    assert incumbent.authorized
    assert harness.activation.activation_pending
    assert not components.estimator.closed
    assert not components.controller.closed
    assert harness.runtime.learning_status()["status"] == "activating"
    harness.runtime.close()
    harness.activation.close()
    assert components.controller.closed
    assert components.estimator.closed


def test_automatic_activation_reuses_already_durable_confidence_decision(ds) -> None:
    harness = _harness()
    preparation, evaluation, components = _automatic_candidate(harness)
    _seed_durable_challenger(
        harness,
        preparation,
        phase="qualified",
        decision_id=evaluation.decision_id,
    )
    harness.activation.mark_confidence_persisted(evaluation.decision_id)

    transaction_id = harness.runtime.prepare_automatic_activation(
        preparation,
        ActivationPolicy.CAUSAL_AUTO,
        evaluation,
    )

    assert transaction_id
    assert harness.persistence.confidence == []
    assert harness.activation.activation_pending
    harness.runtime.close()
    harness.activation.close()
    assert components.estimator.closed
    assert components.controller.closed


@pytest.mark.parametrize(
    ("failure", "message"),
    (
        ("digest", "candidate-digest-changed"),
        ("evaluation", "activation-confidence-changed"),
        ("missing-evaluation", "activation-confidence-changed"),
        ("confidence", "activation-confidence-not-durable"),
        ("phase", "activation-persistence-not-durable"),
    ),
)
def test_automatic_activation_failure_closes_transferred_candidate_components(
    monkeypatch,
    failure,
    message,
    ds,
) -> None:
    harness = _harness()
    preparation, evaluation, components = _automatic_candidate(harness)
    _seed_durable_challenger(
        harness,
        preparation,
        phase="qualified",
        decision_id=evaluation.decision_id,
    )
    if failure == "digest":
        preparation.candidate_digest = "f" * 64
    elif failure == "evaluation":
        evaluation.accepted = False
    elif failure == "missing-evaluation":
        evaluation = None
    elif failure == "confidence":
        harness.persistence.accept_confidence = False
    else:

        def fail_prepared_activation(**_kwargs):
            raise RuntimeError("activation-persistence-unavailable")

        monkeypatch.setattr(
            "controller.model_learning.grey_runtime.prepare_model_challenger_activation",
            fail_prepared_activation,
        )

    with pytest.raises((RuntimeError, ValueError), match=message):
        harness.runtime.prepare_automatic_activation(
            preparation,
            ActivationPolicy.CAUSAL_AUTO,
            evaluation,
        )

    assert components.estimator.closed
    assert components.controller.closed
    assert harness.activation.active_pair is harness.active
    assert harness.active.authorized
    harness.runtime.close()
    harness.activation.close()


def test_real_orchestrator_detaches_raw_owner_after_queued_lifecycle_abort(
    tmp_path,
    ds,
) -> None:
    harness = _harness()
    repository, partition = _reopened_corpus(tmp_path)
    snapshot = repository.snapshot_fit_corpus(partition)
    active_descriptor = harness.activation.active_pair.descriptor

    class _CountingEstimator:
        def __init__(self, _native_config) -> None:
            self.close_count = 0

        def update(self, _load, temperature):
            return [0.0] * 8 + [float(temperature), 0.0]

        def close(self) -> None:
            self.close_count += 1

    class _CountingSolver(_ProbeSolver):
        def __init__(self, config) -> None:
            super().__init__(config)
            self.close_count = 0

        def close(self) -> None:
            self.close_count += 1
            super().close()

    class _ImmediateWorker(_SuccessfulWorker):
        def receive(self, *, timeout_s: float):
            assert timeout_s == 0.0
            assert self.job is not None
            return SimpleNamespace(outcome=_fit_success(self.job))

    identity = LiveLearningIdentity(
        session_id="session-handoff",
        cook_id="cook-handoff",
        configuration_digest=partition,
        incumbent_digest=active_descriptor.model_digest,
        role_generation=active_descriptor.role_generation,
        candidate_generation=active_descriptor.candidate_generation + 1,
    )
    orchestrator = GreyLearningOrchestrator(
        identity=identity,
        config=harness.activation.active_pair.solver.config,
        incumbent_pair=CandidatePair(
            harness.activation.active_pair.estimator,
            harness.activation.active_pair.solver,
        ),
        estimator_factory=_CountingEstimator,
        controller_factory=_CountingSolver,
        timing_probe=lambda _solver: TargetTimingEvidence(
            "candidate-dry-solve",
            3,
            1.0,
            25.0,
        ),
        trigger_config=TriggerConfig(
            min_effective_duration_s=180.0,
            min_input_variance=0.02,
            min_input_levels=3,
            min_temperature_span_c=8.0,
            min_identifiability=0.5,
        ),
        evaluation_config=EvaluationConfig(required_consecutive_wins=2),
        worker=_ImmediateWorker(),
    )
    request = FitRequest(
        request_id="e" * 64,
        origin=CandidateOrigin.PASSIVE_ONLINE,
        fit_corpus=snapshot.identity,
        configuration_digest=identity.configuration_digest,
        parent_incumbent_digest=identity.incumbent_digest,
        parent_incumbent_generation=identity.role_generation,
        candidate_generation=identity.candidate_generation,
    )
    job = segmented_corpus_fit_job(
        snapshot,
        request,
        harness.activation.active_pair.solver.config,
        base_move_weight=harness.factory.configured_move_weight,
    )
    assert orchestrator.submit_corpus_fit(job) is FitSubmission.ACCEPTED
    delivery = orchestrator.poll_fit_off_path(
        live_identity=identity,
        live_origin=CandidateOrigin.PASSIVE_ONLINE,
    )
    assert delivery.preparation is not None
    estimator = delivery.preparation.candidate_pair.estimator
    solver = delivery.preparation.candidate_pair.controller
    challenger_predict = lambda origin: origin.frame.temp_c + origin.observation_frames
    incumbent_predict = lambda origin: challenger_predict(origin) + 10.0
    orchestrator.register_causal_forecasts(
        _frame(9),
        incumbent_predict=incumbent_predict,
        challenger_predict=challenger_predict,
    )
    for sequence in range(10, 40):
        orchestrator.observe_completed_frame(_frame(sequence), identifiability=0.8)
    assert not orchestrator.evaluate_ready_off_path().accepted
    orchestrator.register_causal_forecasts(
        _frame(39),
        incumbent_predict=incumbent_predict,
        challenger_predict=challenger_predict,
    )
    for sequence in range(40, 70):
        orchestrator.observe_completed_frame(_frame(sequence), identifiability=0.8)
    evaluation = orchestrator.evaluate_ready_off_path()
    assert evaluation.accepted
    _seed_durable_challenger(
        harness,
        delivery.preparation,
        phase="qualified",
        decision_id=evaluation.decision_id,
        fit_corpus=snapshot.identity,
    )
    harness.persistence.accept_evidence = False

    with pytest.raises(
        RuntimeError,
        match="learning-lifecycle-evidence-not-accepted",
    ):
        orchestrator.handoff_if_ready(
            confidence_accepted=True,
            online_enabled=True,
            prepare=lambda preparation, policy: harness.runtime.prepare_automatic_activation(
                preparation,
                policy,
                evaluation,
            ),
        )

    orchestrator.close()
    assert estimator.close_count == 1
    assert solver.close_count == 1
    harness.runtime.close()
    harness.activation.close()


def test_lifecycle_rejection_aborts_durable_prepared_owner_transactionally(ds) -> None:
    harness = _harness()
    preparation, evaluation, components = _automatic_candidate(harness)
    _seed_durable_challenger(
        harness,
        preparation,
        phase="qualified",
        decision_id=evaluation.decision_id,
    )
    harness.persistence.accept_evidence = False

    with pytest.raises(
        RuntimeError,
        match="learning-lifecycle-evidence-not-accepted",
    ):
        harness.runtime.prepare_automatic_activation(
            preparation,
            ActivationPolicy.CAUSAL_AUTO,
            evaluation,
        )

    assert components.estimator.closed
    assert components.controller.closed
    assert harness.activation.active_pair is harness.active
    assert harness.active.authorized
    assert not harness.activation.activation_pending
    harness.runtime.close()
    harness.activation.close()


def test_automatic_activation_queue_rejection_closes_inert_candidate(monkeypatch, ds) -> None:
    harness = _harness()
    preparation, evaluation, components = _automatic_candidate(harness)
    _seed_durable_challenger(
        harness,
        preparation,
        phase="qualified",
        decision_id=evaluation.decision_id,
    )
    monkeypatch.setattr(
        harness.activation,
        "queue_prepared_activation",
        lambda *_args, **_kwargs: False,
    )

    with pytest.raises(RuntimeError, match="activation-transition-rejected"):
        harness.runtime.prepare_automatic_activation(
            preparation,
            ActivationPolicy.CAUSAL_AUTO,
            evaluation,
        )

    assert components.estimator.closed
    assert components.controller.closed
    assert harness.activation.active_pair is harness.active
    harness.runtime.close()
    harness.activation.close()


@pytest.mark.parametrize(
    ("section", "key", "value"),
    (
        ("activation", "phase", "prepared"),
        ("activation", "phase", "active"),
    ),
)
def test_restore_preserves_each_supported_checkpoint_state(
    ds,
    section,
    key,
    value,
) -> None:
    source = _harness()
    snapshot = source.runtime.get_model_snapshot()
    snapshot[section][key] = value
    target = _harness()

    assert target.runtime.restore_model(snapshot)
    restored = target.runtime.get_model_snapshot()
    assert restored[section][key] == value
    if value == "active" and snapshot["challenger_authority"] is not None:
        assert restored == {
            **snapshot,
            "revision": snapshot["revision"] + 1,
            "challenger_authority": None,
        }
    else:
        assert restored == snapshot

    target.runtime.close()
    target.activation.close()
    source.runtime.close()
    source.activation.close()


def test_restore_rejects_crossed_active_identity_without_replacing_owner() -> None:
    harness = _harness()
    snapshot = harness.runtime.get_model_snapshot()
    assert snapshot is not None
    snapshot["identities"]["active_digest"] = "f" * 64
    incumbent = harness.activation.active_pair

    assert harness.runtime.restore_model(snapshot) is False
    assert harness.activation.active_pair is incumbent
    assert incumbent.authorized
    assert not incumbent.closed
    harness.runtime.close()
    harness.activation.close()


def test_restore_replace_failure_closes_new_pair_and_keeps_incumbent(monkeypatch) -> None:
    source = _harness()
    snapshot = source.runtime.get_model_snapshot()
    target = _harness()
    incumbent = target.activation.active_pair
    built = []
    real_restore = target.factory.restore

    def restore(descriptor):
        pair = real_restore(descriptor)
        built.append(pair)
        return pair

    monkeypatch.setattr(target.factory, "restore", restore)
    monkeypatch.setattr(
        target.activation,
        "replace_active_pair",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("swap failed")),
    )

    assert target.runtime.restore_model(snapshot) is False
    assert target.activation.active_pair is incumbent
    assert incumbent.authorized
    assert built[0].closed
    target.runtime.close()
    target.activation.close()
    source.runtime.close()
    source.activation.close()


def test_runtime_snapshot_is_exact_json_safe_v7_without_process_jobs() -> None:
    harness = _harness()
    snapshot = harness.runtime.get_model_snapshot()
    assert snapshot is not None
    assert snapshot["version"] == 7
    assert snapshot["schema"] == "pifire-grey-learning/v7"
    assert set(snapshot) == {
        "version",
        "schema",
        "revision",
        "structure",
        "active",
        "evidence",
        "origin",
        "policy",
        "identification",
        "identities",
        "activation",
        "failure",
        "active_pair",
        "challenger_authority",
        "installation_identity_digest",
    }
    encoded = json.dumps(snapshot, sort_keys=True, allow_nan=False)
    assert "process" not in encoded
    assert "job" not in encoded
    harness.runtime.close()
    harness.activation.close()


def test_restore_parameter_mismatch_closes_built_pair_and_keeps_incumbent(
    monkeypatch,
) -> None:
    source = _harness()
    snapshot = source.runtime.get_model_snapshot()
    target = _harness()
    incumbent = target.activation.active_pair
    built = []
    real_restore = target.factory.restore

    def restore(descriptor):
        pair = real_restore(descriptor)
        built.append(pair)
        pair.core.config["theta"] = float(pair.core.config["theta"]) + 1.0
        return pair

    monkeypatch.setattr(target.factory, "restore", restore)

    assert target.runtime.restore_model(snapshot) is False
    assert target.activation.active_pair is incumbent
    assert incumbent.authorized
    assert built[0].closed
    target.runtime.close()
    target.activation.close()
    source.runtime.close()
    source.activation.close()


@pytest.mark.parametrize("failure", ("start", "replace"))
def test_restore_stages_learning_before_atomic_active_replacement(
    monkeypatch,
    failure,
) -> None:
    source = _harness()
    snapshot = source.runtime.get_model_snapshot()
    target = _harness(learning_enabled=True)
    incumbent = target.activation.active_pair
    before = target.runtime.get_model_snapshot()
    staged = []
    restored = []

    class _StagedLearning:
        def __init__(self, **_kwargs) -> None:
            self.closed = False
            staged.append(self)

        def start(self) -> None:
            if failure == "start":
                raise RuntimeError("staged learning failed")

        def close(self) -> None:
            self.closed = True

    real_restore = target.factory.restore

    def restore(descriptor):
        pair = real_restore(descriptor)
        restored.append(pair)
        return pair

    monkeypatch.setattr(
        "controller.model_learning.grey_runtime.GreyLearningOrchestrator",
        _StagedLearning,
    )
    monkeypatch.setattr(target.factory, "restore", restore)
    if failure == "replace":
        monkeypatch.setattr(
            target.activation,
            "replace_active_pair",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("replacement failed")),
        )

    assert target.runtime.restore_model(snapshot) is False
    assert target.activation.active_pair is incumbent
    assert incumbent.authorized
    assert not incumbent.closed
    assert target.runtime.get_model_snapshot() == before
    assert staged and staged[0].closed
    assert restored and restored[0].closed
    target.runtime.close()
    target.activation.close()
    source.runtime.close()
    source.activation.close()


def test_restore_stages_identity_from_exact_restored_full_configuration(
    monkeypatch,
) -> None:
    source = _harness(
        estimator_kind="kf",
        base_configuration={
            "estimator": "kf",
            "control_period": 7.0,
        },
    )
    snapshot = source.runtime.get_model_snapshot()
    target = _harness(
        learning_enabled=True,
        estimator_kind="ekf",
        base_configuration={
            "estimator": "ekf",
            "control_period": 3.0,
        },
    )
    staged = []

    class _StagedLearning:
        def __init__(self, **kwargs) -> None:
            self.identity = kwargs["identity"]
            self.poll_identities = []
            self.closed = False
            staged.append(self)

        def start(self) -> None:
            return None

        def poll_fit_off_path(self, *, live_identity, **_kwargs):
            self.poll_identities.append(live_identity)

        def evaluate_ready_off_path(self):
            return None

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(
        "controller.model_learning.grey_runtime.GreyLearningOrchestrator",
        _StagedLearning,
    )

    assert target.runtime.restore_model(snapshot)
    restored_learning = staged[-1]
    live_identity = target.runtime.learning_identity()
    assert restored_learning.identity == live_identity
    assert target.activation.active_pair.core.config["estimator"] == "kf"
    assert target.activation.active_pair.core.config["control_period"] == 7.0
    target.runtime.poll_learning_off_path(
        live_origin=CandidateOrigin.PASSIVE_ONLINE,
    )
    assert restored_learning.poll_identities == [live_identity]
    target.runtime.close()
    target.activation.close()
    source.runtime.close()
    source.activation.close()


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        {},
        {"version": 5},
        {
            "version": 4,
            "active": {"parameters": {"C_c": float("nan")}},
        },
    ],
)
def test_invalid_restore_is_atomic_and_leaves_active_owner_authorized(invalid) -> None:
    harness = _harness()
    before = harness.runtime.get_model_snapshot()
    assert harness.runtime.restore_model(invalid) is False
    assert harness.activation.active_pair is harness.active
    assert harness.active.authorized
    assert harness.runtime.get_model_snapshot() == before
    harness.runtime.close()
    harness.activation.close()


def test_close_is_idempotent_and_leaves_injected_activation_persistence_open() -> None:
    harness = _harness()
    harness.runtime.close()
    harness.runtime.close()
    assert harness.active.closed is False
    assert harness.persistence.close_count == 0
    harness.activation.close()
    assert harness.persistence.close_count == 0
