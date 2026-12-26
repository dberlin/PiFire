"""Canonical cached projection of every durable and live grey-learning input."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, is_dataclass
from enum import Enum
from functools import partial
from typing import cast

from pydantic import JsonValue

from common.cook_diagnostics import ControllerLearningReport
from common.model_evidence import (
    MODEL_EVIDENCE_SCHEMA_VERSION,
    ActivationLifecycleEvidence,
    CandidateAssessmentEvidence,
    ChallengerRoundEvidence,
    ConfidenceDecisionEvidence,
    FitLifecycleEvidence,
    LearningFailureEvidence,
    ModelEvidenceRecord,
    SchemaInvalidationEvidence,
    SessionSummaryEvidence,
)
from common.mpc_learning import MPC_FORECAST_HORIZON_SECONDS, MPC_OBSERVATION_FRAME_S
from common.web_contracts.learning import ModelEvidenceReport

from .contracts import (
    ActivationPolicy,
    CandidateOrigin,
    CheckStatus,
    FitStatus,
    LearningStatus,
)

REPORT_SCHEMA_VERSION = 4
ARTIFACT_SCHEMA = "pifire-grey-learning-report/v4"
_REPORT_CACHE_MAX_ENTRIES = 8
_REPORT_CACHE: OrderedDict[str, LearningReport] = OrderedDict()
_REPORT_CACHE_LOCK = threading.Lock()


def _json_value(value: object) -> object:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, ModelEvidenceRecord):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("report mappings must have string keys")
        return {key: _json_value(item) for key, item in value.items()}
    if is_dataclass(value) and not isinstance(value, type):
        return _json_value(asdict(value))
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError(f"unsupported report value {type(value).__name__}")


def _mapping(value: object, name: str) -> dict[str, object]:
    if value is None:
        return {}
    owned = _json_value(value)
    if not isinstance(owned, dict):
        raise TypeError(f"{name} must be an object")
    return owned


def _enum_value(value: object, enum_type: type[Enum], name: str) -> str:
    normalized = value.value if isinstance(value, enum_type) else value
    try:
        return cast(Enum, enum_type(normalized)).value  # type: ignore[call-arg]
    except (TypeError, ValueError) as error:
        raise ValueError(f"invalid {name}") from error


def _nonnegative_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        _json_value(value),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _latest(records: Sequence[ModelEvidenceRecord], payload_type: type | tuple[type, ...]):
    return next((record for record in reversed(records) if isinstance(record.payload, payload_type)), None)


def _superseded_invalidation(
    records: Sequence[ModelEvidenceRecord],
    invalidation: ModelEvidenceRecord,
) -> bool:
    """Report whether the ledger recorded any later evidence of the current schema."""

    seen_invalidation = False
    for record in records:
        if record.evidence_id == invalidation.evidence_id:
            seen_invalidation = True
        elif seen_invalidation and record.schema_version == MODEL_EVIDENCE_SCHEMA_VERSION:
            return True
    return False


def _latest_payload[PayloadT](
    records: Sequence[ModelEvidenceRecord],
    payload_type: type[PayloadT],
) -> PayloadT | None:
    record = _latest(records, payload_type)
    return None if record is None else cast(PayloadT, record.payload)


def _pair_digest(activation: Mapping[str, object], name: str):
    value = activation.get(name)
    if isinstance(value, Mapping):
        digest = value.get("model_digest")
        return digest if isinstance(digest, str) else None
    json_value = activation.get(f"{name}_json")
    if isinstance(json_value, str):
        try:
            decoded = json.loads(json_value)
        except TypeError, ValueError, json.JSONDecodeError:
            return None
        if isinstance(decoded, Mapping):
            digest = decoded.get("model_digest")
            return digest if isinstance(digest, str) else None
    return None


def _candidate_identity(
    authority: Mapping[str, object],
) -> tuple[str, int] | None:
    digest = authority.get("candidate_digest")
    generation = authority.get("candidate_generation")
    if not isinstance(digest, str) or isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        return None
    return digest, generation


def _validated_checkpoint(checkpoint: dict[str, object]) -> dict[str, object]:
    from controller.mpc_snapshot import migrate_grey_learning_snapshot

    return migrate_grey_learning_snapshot(checkpoint)


def _challenger_projection(value: object) -> dict[str, object]:
    if value is None:
        return {}
    from common.persistence.model_challenger import ModelChallengerState

    if not isinstance(value, ModelChallengerState):
        raise TypeError("challenger_state must be a ModelChallengerState")
    preparation = _json_value(value.fit_preparation)
    if not isinstance(preparation, dict):
        raise TypeError("challenger fit preparation must be an object")
    fit_result = preparation.get("fit_result")
    fit_result = fit_result if isinstance(fit_result, dict) else {}
    configuration = _json_value(value.candidate.configuration)
    if not isinstance(configuration, dict):
        raise TypeError("challenger candidate configuration must be an object")
    nested_parameters = configuration.get("parameters")
    parameter_source = nested_parameters if isinstance(nested_parameters, dict) else configuration
    candidate_parameters = {name: parameter_source[name] for name in ("C_c", "K_Q", "T_amb", "h_amb", "sigma", "theta")}
    candidate_parameters["n_delay"] = configuration.get(
        "n_delay",
        configuration.get("delay_states"),
    )
    corpus = value.fit_corpus
    lineage = value.fit_lineage
    return {
        "challenger_id": value.challenger_id,
        "revision": value.revision,
        "phase": value.phase,
        "origin": value.origin.value,
        "policy": value.policy.value,
        "candidate_digest": value.candidate.model_digest,
        "candidate_generation": value.candidate.candidate_generation,
        "role_generation": value.incumbent.role_generation,
        "candidate_parameters": candidate_parameters,
        "fit_quality": fit_result.get("rmse_c"),
        "identifiability": fit_result.get("identifiability"),
        "evaluation_epoch": value.evaluation_epoch,
        "evaluation_round": value.evaluation_round,
        "consecutive_wins": value.consecutive_wins,
        "required_wins": value.required_wins,
        "decision_id": value.last_decision_id,
        "corpus": {
            "digest": corpus.corpus_digest,
            "revision": corpus.corpus_revision,
            "fit_partition_digest": corpus.fit_partition_digest,
            "slices": [
                {
                    "segment_id": item.segment_id,
                    "through_ordinal": item.through_ordinal,
                    "prefix_digest": item.prefix_digest,
                    "segment_content_digest": item.segment_content_digest,
                    "pre_roll_count": item.pre_roll_count,
                    "scored_count": item.scored_count,
                }
                for item in corpus.slices
            ],
        },
        "lineage": {
            "request_id": lineage.request_id,
            "parent_incumbent_digest": lineage.parent_incumbent_digest,
            "parent_incumbent_generation": lineage.parent_incumbent_generation,
            "candidate_generation": lineage.candidate_generation,
            "fit_corpus_digest": lineage.fit_corpus_digest,
            "trigger_origin": lineage.trigger_origin,
            "result_status": lineage.result_status,
            "candidate_digest": lineage.candidate_digest,
        },
    }


@dataclass(frozen=True, slots=True)
class LearningReport:
    """Immutable canonical report bytes safe to cache and serve directly."""

    payload_bytes: bytes

    def as_dict(self) -> dict[str, object]:
        decoded = json.loads(self.payload_bytes)
        if not isinstance(decoded, dict):
            raise TypeError("learning report root is not an object")
        return cast(dict[str, object], decoded)

    def to_dict(self) -> dict[str, object]:
        return self.as_dict()

    @property
    def revision(self) -> str:
        value = self.as_dict().get("revision")
        if not isinstance(value, str):
            raise TypeError("learning report revision is missing")
        return value


@dataclass(frozen=True, slots=True)
class _BackendObservation:
    status: Mapping[str, object]
    control: Mapping[str, object]
    errors: tuple[str, ...]


def _publishing_challenger(
    state: object,
    checkpoint: Mapping[str, object],
    records: Sequence[ModelEvidenceRecord],
    live: Mapping[str, object],
    observation: _BackendObservation,
) -> bool:
    """Prove one committed learning transition ahead of Hold's next checkpoint.

    Learning writes off-path; the runner publishes its snapshot with the next
    control result. Never carry this inference past another observed frame,
    across cooks, or into recovery, qualification or activation.
    """
    from common.persistence.model_challenger import ModelChallengerState, matching_challenger_supersession

    status = observation.status
    if (
        not isinstance(state, ModelChallengerState)
        or not isinstance(observation.control, Mapping)
        or not isinstance(status, Mapping)
        or observation.control.get("mode") != "Hold"
        or status.get("mode") != "Hold"
        or status.get("running") is not True
    ):
        return False
    stamp = status.get("clock_stamp")
    observed = stamp.get("observed_wall_s") if isinstance(stamp, Mapping) else None
    start = status.get("start_time")
    now = time.time()
    summary = _latest(records, SessionSummaryEvidence)
    identities = checkpoint.get("identities")
    if (
        not isinstance(start, (float, int))
        or isinstance(start, bool)
        or not isinstance(observed, (float, int))
        or isinstance(observed, bool)
        or not 0 <= now - observed < MPC_OBSERVATION_FRAME_S
        or not 0 <= now - state.updated_ms / 1000 < MPC_OBSERVATION_FRAME_S
        or summary is None
        or summary.cook_id is None
        or summary.cook_id != observation.control.get("cook_id")
        or not start * 1000 <= summary.timestamp_ms <= state.updated_ms
        or summary.model_digest != state.incumbent.model_digest
        or summary.role_generation != state.incumbent.role_generation
        or not isinstance(identities, Mapping)
        or identities.get("active_digest") != state.incumbent.model_digest
        or identities.get("active_generation") != state.incumbent.role_generation
        or checkpoint.get("active_pair") != state.incumbent.to_dict()
        or live.get("checkpoint_digest") != state.incumbent.model_digest
        or live.get("role_generation") != state.incumbent.role_generation
        or live.get("candidate_generation") not in (None, state.candidate.candidate_generation)
        or live.get("origin") not in (None, state.origin.value)
        or live.get("status") not in ("evaluating", "collecting", "fitting")
        or live.get("pending_persistence")
        or live.get("pending_swap")
    ):
        return False

    reference = checkpoint.get("challenger_authority")
    transition = _latest(records, (FitLifecycleEvidence, ChallengerRoundEvidence))
    if (
        transition is None
        or transition.session_id != summary.session_id
        or transition.cook_id != summary.cook_id
        or transition.model_digest != state.candidate.model_digest
        or transition.provenance_digest != state.incumbent.model_digest
        or transition.role_generation != state.incumbent.role_generation
    ):
        return False
    payload = transition.payload
    live_digest = live.get("candidate_digest")
    if isinstance(payload, FitLifecycleEvidence):
        if reference is not None:
            supersession = matching_challenger_supersession(state, reference, records)
            if (
                supersession is None
                or supersession.session_id != transition.session_id
                or supersession.cook_id != transition.cook_id
                or live_digest not in (None, supersession.model_digest, state.candidate.model_digest)
            ):
                return False
        elif live_digest not in (None, state.candidate.model_digest):
            return False
        return (
            state.phase == "evaluating"
            and state.revision == state.evaluation_round == state.evaluation_epoch == 0
            and state.last_decision_id is None
            and summary.timestamp_ms <= transition.timestamp_ms <= state.created_ms == state.updated_ms
            and payload.status == "succeeded"
            and payload.error is None
            and payload.request_id == state.fit_lineage.request_id
            and payload.fit_corpus_digest == state.fit_corpus.corpus_digest
            and payload.origin == state.origin.value
            and payload.policy == state.policy.value
        )
    if not isinstance(payload, ChallengerRoundEvidence) or live_digest not in (None, state.candidate.model_digest):
        return False
    if payload.accepted:
        progress_matches = state.phase == "evaluating" and state.consecutive_wins > 0
    else:
        # Historical writers retired a challenger on its first loss or after bounded retries.
        progress_matches = state.consecutive_wins == 0 and (
            state.phase == "evaluating" or (state.phase == "retired" and state.retirement_reason == "evaluation-lost")
        )
    return (
        progress_matches
        and reference == {"challenger_id": state.challenger_id, "revision": state.revision - 1}
        and transition.timestamp_ms == state.updated_ms
        and transition.evidence_id == state.last_evidence_id
        and payload.challenger_id == state.challenger_id
        and payload.decision_id == state.last_decision_id
        and payload.evaluation_epoch == state.evaluation_epoch
        and payload.evaluation_round == state.evaluation_round
        and payload.incumbent_digest == state.incumbent.model_digest
        and payload.candidate_digest == state.candidate.model_digest
        and payload.completed_horizon_seconds == MPC_FORECAST_HORIZON_SECONDS
    )


def build_learning_report(
    evidence: Sequence[ModelEvidenceRecord],
    *,
    activation_state: object,
    live_status: object,
    checkpoint_required: bool = False,
    calibration_command_high_water: int,
    checkpoint: object = None,
    challenger_state: object = None,
    _observation: _BackendObservation | None = None,
) -> LearningReport:
    """Project append-ordered ledger, durable authorities, live phases, and calibration once."""

    records = tuple(evidence)
    if not all(isinstance(record, ModelEvidenceRecord) for record in records):
        raise TypeError("evidence must contain ModelEvidenceRecord values")
    activation = _mapping(activation_state, "activation_state")
    live = _mapping(live_status, "live_status")
    checkpoint_map = _mapping(checkpoint, "checkpoint")
    command_high_water = _nonnegative_int(
        calibration_command_high_water,
        "calibration_command_high_water",
    )
    current_records = tuple(record for record in records if record.schema_version == MODEL_EVIDENCE_SCHEMA_VERSION)

    errors = [] if _observation is None else list(_observation.errors)
    if checkpoint_map:
        try:
            checkpoint_map = _validated_checkpoint(checkpoint_map)
        except TypeError, ValueError:
            errors.append("checkpoint-schema-invalid")
    elif "checkpoint-schema-invalid" not in errors and (checkpoint_required or (not activation and not live)):
        errors.append("checkpoint-missing")
    challenger = _challenger_projection(challenger_state)
    if challenger.get("phase") == "retired":
        challenger = {}
    challenger_reference = checkpoint_map.get("challenger_authority")
    expected_reference = (
        None
        if not challenger
        else {
            "challenger_id": challenger["challenger_id"],
            "revision": challenger["revision"],
        }
    )
    if challenger_reference != expected_reference:
        if (
            not errors
            and _observation is not None
            and _publishing_challenger(challenger_state, checkpoint_map, current_records, live, _observation)
        ):
            if challenger and challenger_reference is not None and challenger["revision"] == 0:
                # The previous control result still describes the superseded evaluator.
                live.update(
                    status="evaluating",
                    fit_status="succeeded",
                    candidate_digest=challenger["candidate_digest"],
                    parameter_deltas=None,
                    checks={},
                    completed_horizon_seconds=(),
                    pending_origins=(),
                    resumed_from_previous_cook=False,
                )
            elif challenger and challenger_reference is None and live.get("status") == "fitting":
                live.update(status="evaluating", fit_status="succeeded")
            elif not challenger and live.get("status") == "evaluating":
                # The rejected candidate is retired, even if the last control
                # result still described its evaluation.
                live.update(status="collecting", candidate_digest=None, candidate_generation=None, checks={})
        else:
            errors.append("challenger-reference-mismatch")
            challenger = {}

    try:
        status = _enum_value(
            live.get("status", LearningStatus.COLLECTING),
            LearningStatus,
            "learning status",
        )
    except ValueError:
        status = LearningStatus.ERROR.value
        errors.append("live-status-invalid")
    try:
        fit_status = _enum_value(
            live.get("fit_status", FitStatus.IDLE),
            FitStatus,
            "fit status",
        )
    except ValueError:
        fit_status = FitStatus.FAILED.value
        errors.append("live-fit-status-invalid")

    identities = checkpoint_map.get("identities")
    identities = identities if isinstance(identities, Mapping) else {}
    challenger_candidate_identity = _candidate_identity(challenger)
    live_candidate_identity = _candidate_identity(live)
    activation_candidate_identity = _candidate_identity(activation)
    current_candidate_identities = tuple(
        identity
        for identity in (
            challenger_candidate_identity,
            live_candidate_identity,
        )
        if identity is not None
    )
    activation_matches_candidate = activation_candidate_identity is not None and all(
        activation_candidate_identity == identity for identity in current_candidate_identities
    )
    activation_authority = activation if not current_candidate_identities or activation_matches_candidate else {}
    activation_projection = dict(activation_authority)
    activation_origin = activation_projection.get("origin")
    if activation_origin is not None:
        try:
            activation_projection["origin"] = _enum_value(
                activation_origin,
                CandidateOrigin,
                "activation origin",
            )
        except ValueError:
            activation_projection.pop("origin", None)
    activation_policy = activation_projection.get("policy")
    if activation_policy is not None:
        try:
            activation_projection["policy"] = _enum_value(
                activation_policy,
                ActivationPolicy,
                "activation policy",
            )
        except ValueError:
            activation_projection.pop("policy", None)
    phase = activation_authority.get(
        "phase",
        live.get("activation_phase", "aborted"),
    )
    active_pair_digest = (
        _pair_digest(activation_authority, "candidate_pair")
        if phase == "active"
        else _pair_digest(activation_authority, "incumbent_pair")
    )
    incumbent_digest = challenger.get("incumbent_digest")
    if not isinstance(incumbent_digest, str):
        incumbent_digest = activation_authority.get("incumbent_digest")
    if not isinstance(incumbent_digest, str):
        incumbent_digest = _pair_digest(activation_authority, "incumbent_pair")
    if not isinstance(incumbent_digest, str):
        incumbent_digest = identities.get("active_digest")
    candidate_digest = challenger.get("candidate_digest")
    if not isinstance(candidate_digest, str):
        candidate_digest = activation_authority.get("candidate_digest")
    if not isinstance(candidate_digest, str):
        candidate_digest = live.get("candidate_digest")
    active_digest = (
        active_pair_digest
        if isinstance(active_pair_digest, str)
        else (candidate_digest if phase == "active" else incumbent_digest)
    )
    role_generation = challenger.get(
        "role_generation",
        activation_authority.get(
            "role_generation",
            identities.get("active_generation", live.get("role_generation")),
        ),
    )
    candidate_generation = challenger.get(
        "candidate_generation",
        activation_authority.get(
            "candidate_generation",
            live.get("candidate_generation"),
        ),
    )

    live_role = live.get("role_generation")
    if live_role is not None and role_generation is not None and live_role != role_generation:
        errors.append("live-role-generation-mismatch")
    live_candidate_generation = live.get("candidate_generation")
    if (
        live_candidate_generation is not None
        and candidate_generation is not None
        and live_candidate_generation != candidate_generation
    ):
        errors.append("live-candidate-generation-mismatch")
    live_candidate_digest = live.get("candidate_digest")
    if live_candidate_digest is not None and candidate_digest is not None and live_candidate_digest != candidate_digest:
        errors.append("live-candidate-digest-mismatch")
    checkpoint_digest = live.get("checkpoint_digest")
    durable_checkpoint_digest = _pair_digest(checkpoint_map, "active_pair")
    if (
        checkpoint_digest is not None
        and durable_checkpoint_digest is not None
        and checkpoint_digest != durable_checkpoint_digest
    ):
        errors.append("live-checkpoint-digest-mismatch")

    live_origin = live.get("origin")
    durable_origin = challenger.get("origin", activation_authority.get("origin"))
    try:
        normalized_live_origin = (
            None if live_origin is None else _enum_value(live_origin, CandidateOrigin, "live candidate origin")
        )
        normalized_durable_origin = (
            None if durable_origin is None else _enum_value(durable_origin, CandidateOrigin, "durable candidate origin")
        )
        if (
            normalized_live_origin is not None
            and normalized_durable_origin is not None
            and normalized_live_origin != normalized_durable_origin
        ):
            errors.append("live-candidate-origin-mismatch")
        origin = normalized_durable_origin or normalized_live_origin
    except ValueError:
        origin = None
        errors.append("candidate-origin-invalid")

    durable_policy = challenger.get("policy", activation_authority.get("policy"))
    try:
        candidate_policy = (
            None
            if durable_policy is None
            else _enum_value(
                durable_policy,
                ActivationPolicy,
                "durable candidate policy",
            )
        )
    except ValueError:
        candidate_policy = None
        errors.append("candidate-policy-invalid")

    checks_input = live.get("checks", {})
    checks: dict[str, str] = {}
    if isinstance(checks_input, Mapping) and all(isinstance(key, str) for key in checks_input):
        for name, value in checks_input.items():
            try:
                checks[name] = _enum_value(value, CheckStatus, f"check {name}")
            except ValueError:
                checks[name] = CheckStatus.FAILED.value
                errors.append(f"check-status-invalid:{name}")
    else:
        errors.append("checks-invalid")

    fit_payload = _latest_payload(current_records, FitLifecycleEvidence)
    if challenger:
        lineage = cast(Mapping[str, object], challenger["lineage"])
        current_decision_ids = (f"fit:{lineage['request_id']}", challenger["decision_id"])
        # Assessments are append-only across fit requests and evaluation rounds.
        # Select by durable lineage before checking identity contradictions.
        assessment_record = next(
            (
                record
                for record in reversed(current_records)
                if isinstance(record.payload, CandidateAssessmentEvidence)
                and record.payload.decision_id in current_decision_ids
            ),
            None,
        )
    else:
        assessment_record = _latest(current_records, CandidateAssessmentEvidence)
    assessment = None if assessment_record is None else cast(CandidateAssessmentEvidence, assessment_record.payload)
    lifecycle_record = _latest(current_records, ActivationLifecycleEvidence)
    if lifecycle_record is not None:
        lifecycle_identity_matches = (
            isinstance(candidate_digest, str)
            and isinstance(role_generation, int)
            and not isinstance(role_generation, bool)
            and lifecycle_record.model_digest == candidate_digest
            and lifecycle_record.role_generation == role_generation
        )
        activation_decision_id = activation_authority.get(
            "evidence_decision_id",
            activation_authority.get("decision_id"),
        )
        lifecycle_payload = cast(ActivationLifecycleEvidence, lifecycle_record.payload)
        lifecycle_decision_matches = not activation_authority or lifecycle_payload.decision_id == activation_decision_id
        if not lifecycle_identity_matches or not lifecycle_decision_matches:
            lifecycle_record = None
    lifecycle = None if lifecycle_record is None else cast(ActivationLifecycleEvidence, lifecycle_record.payload)
    failure = _latest_payload(current_records, LearningFailureEvidence)
    confidence = _latest_payload(current_records, ConfidenceDecisionEvidence)
    invalidation = _latest(current_records, SchemaInvalidationEvidence)
    if fit_payload is not None and fit_status == FitStatus.IDLE.value:
        fit_status = FitStatus(fit_payload.status).value
    if fit_payload is not None and fit_payload.status == FitStatus.FAILED.value and fit_payload.error is not None:
        errors.append(fit_payload.error)

    pending_persistence = bool(live.get("pending_persistence", False))
    pending_swap = bool(live.get("pending_swap", False)) or phase == "prepared"
    if fit_status in (FitStatus.QUEUED.value, FitStatus.RUNNING.value):
        status = LearningStatus.FITTING.value
    challenger_phase = challenger.get("phase")
    if challenger_phase == "qualified" and status not in {
        LearningStatus.ACTIVATING.value,
        LearningStatus.ACTIVE.value,
    }:
        status = LearningStatus.QUALIFIED.value
    elif challenger_phase == "activating":
        status = LearningStatus.ACTIVATING.value
    if pending_persistence or pending_swap:
        status = LearningStatus.ACTIVATING.value
    if lifecycle is not None and lifecycle.phase in ("active", "aborted") and not pending_swap:
        status = LearningStatus.ACTIVE.value if lifecycle.phase == "active" else status
    if failure is not None and failure.terminal:
        errors.append(failure.code)
    live_failure = live.get("failure")
    if live_failure is not None:
        if (
            isinstance(live_failure, Mapping)
            and isinstance(live_failure.get("code"), str)
            and bool(live_failure.get("code"))
            and isinstance(live_failure.get("detail"), str)
            and bool(live_failure.get("detail"))
            and live_failure.get("terminal") is True
        ):
            errors.append(cast(str, live_failure["code"]))
        else:
            errors.append("live-failure-invalid")
    invalidation_failure = None
    if invalidation is not None and not _superseded_invalidation(current_records, invalidation):
        invalidation_payload = cast(SchemaInvalidationEvidence, invalidation.payload)
        invalidation_failure = {
            "code": "evidence-schema-invalidation",
            "detail": (
                f"{invalidation_payload.reason}; previous schema version {invalidation_payload.previous_schema_version}"
            ),
            "terminal": True,
        }
        errors.append("evidence-schema-invalidation")
    if errors:
        status = LearningStatus.ERROR.value

    candidate_parameters = challenger.get("candidate_parameters")
    rejection_reasons = [] if assessment is None or not challenger else list(assessment.rejection_reasons)
    assessment_projection = None
    if assessment is not None and challenger:
        if (
            candidate_digest is not None
            and assessment_record is not None
            and assessment_record.model_digest != candidate_digest
        ):
            errors.append("assessment-candidate-digest-mismatch")
        elif origin is not None and assessment.origin != origin:
            errors.append("assessment-candidate-origin-mismatch")
        else:
            assessment_projection = _json_value(assessment)
            if isinstance(assessment_projection, dict):
                assessment_projection["policy"] = candidate_policy
    if errors:
        status = LearningStatus.ERROR.value
    blockers = list(dict.fromkeys([*rejection_reasons, *errors]))
    decision_id = challenger.get("decision_id")
    if not isinstance(decision_id, str) and not challenger:
        decision_id = activation_authority.get(
            "evidence_decision_id",
            activation_authority.get("decision_id"),
        )
    if not isinstance(decision_id, str) and assessment is not None:
        decision_id = assessment.decision_id
    if not isinstance(decision_id, str) and confidence is not None and not challenger:
        decision_id = confidence.decision_id

    corpus_projection = challenger.get(
        "corpus",
        {
            "digest": None,
            "revision": None,
            "fit_partition_digest": None,
            "slices": [],
        },
    )
    evaluation_projection = None
    candidate_projection = None
    if challenger:
        required_horizon_seconds = live.get(
            "required_horizon_seconds",
            MPC_FORECAST_HORIZON_SECONDS,
        )
        completed_horizon_seconds = live.get("completed_horizon_seconds", ())
        pending_origins = live.get("pending_origins", ())
        evaluation_projection = {
            "epoch": challenger["evaluation_epoch"],
            "round": challenger["evaluation_round"],
            "completed_horizon_seconds": completed_horizon_seconds,
            "required_horizon_seconds": required_horizon_seconds,
            "wins": challenger["consecutive_wins"],
            "required_wins": challenger["required_wins"],
            "resumed_from_previous_cook": bool(live.get("resumed_from_previous_cook", False)),
            "pending_origins": pending_origins,
        }
        candidate_projection = {
            "challenger_id": challenger["challenger_id"],
            "phase": challenger["phase"],
            "lineage": challenger["lineage"],
            "digest": challenger["candidate_digest"],
            "origin": challenger["origin"],
            "policy": challenger["policy"],
            "role_generation": challenger["role_generation"],
            "candidate_generation": challenger["candidate_generation"],
            "parameters": candidate_parameters,
            "parameter_deltas": live.get("parameter_deltas"),
            "fit_quality": challenger.get("fit_quality"),
            "identifiability": challenger.get("identifiability"),
            "assessment": assessment_projection,
        }

    lifecycle_projection = None if lifecycle is None else _json_value(lifecycle)

    payload: dict[str, object] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "status": status,
        "mode": origin,
        "decision_id": decision_id,
        "evidence": {
            "count": len(current_records),
            "audit_count": len(records),
            "high_water": ([records[-1].timestamp_ms, records[-1].evidence_id] if records else None),
            "retired_excluded": len(records) - len(current_records),
        },
        "fit": {
            "status": fit_status,
            "request_id": None if fit_payload is None else fit_payload.request_id,
            "fit_corpus_digest": (None if fit_payload is None else fit_payload.fit_corpus_digest),
            "error": None if fit_payload is None else fit_payload.error,
        },
        "checks": checks,
        "evaluation": evaluation_projection,
        "corpus": corpus_projection,
        "candidate": candidate_projection,
        "activation": {
            **activation_projection,
            "phase": phase,
            "reason": None if lifecycle is None else lifecycle.reason,
            "pending_persistence": pending_persistence,
            "pending_frame_boundary_swap": pending_swap,
        },
        "active_model": {
            "digest": active_digest,
            "role_generation": role_generation,
        },
        "identities": {
            "active_digest": active_digest,
            "active_generation": role_generation,
            "candidate_digest": candidate_digest,
            "candidate_generation": candidate_generation,
            "rollback_digest": (
                _pair_digest(activation_authority, "rollback_pair") or identities.get("rollback_digest")
            ),
            "rollback_generation": identities.get("rollback_generation"),
        },
        "calibration": {
            "revision": command_high_water,
            "command_high_water": command_high_water,
        },
        "latest_lifecycle": lifecycle_projection,
        "failure": (
            _json_value(live_failure)
            if live_failure is not None
            else _json_value(failure)
            if failure is not None
            else invalidation_failure
        ),
        "gates": [
            {
                "name": name,
                "passed": value == CheckStatus.PASSED.value,
                "reason": None if value == CheckStatus.PASSED.value else name,
            }
            for name, value in checks.items()
        ],
        "blockers": blockers,
        "errors": errors,
    }
    revision_material = {**payload, "revision": None}
    payload["revision"] = hashlib.sha256(_canonical_bytes(revision_material)).hexdigest()
    contract = ModelEvidenceReport.model_validate_json(_canonical_bytes(payload), strict=True)
    return LearningReport(_canonical_bytes(contract.model_dump(mode="json", exclude_unset=True)))


def current_learning_report(
    evidence: Sequence[ModelEvidenceRecord],
    *,
    activation_state: object,
    live_status: object,
    calibration_command_high_water: int,
    checkpoint_required: bool = False,
    checkpoint: object = None,
    challenger_state: object = None,
) -> LearningReport:
    """Return the value-cached report over every authority input."""

    records = tuple(evidence)
    key_material = {
        "evidence": records,
        "activation": activation_state,
        "checkpoint": checkpoint,
        "challenger": _challenger_projection(challenger_state),
        "live": live_status,
        "calibration_command_high_water": calibration_command_high_water,
        "checkpoint_required": checkpoint_required,
    }
    key = hashlib.sha256(_canonical_bytes(key_material)).hexdigest()
    with _REPORT_CACHE_LOCK:
        cached = _REPORT_CACHE.get(key)
        if cached is not None:
            _REPORT_CACHE.move_to_end(key)
            return cached
    projected = build_learning_report(
        records,
        activation_state=activation_state,
        checkpoint=checkpoint,
        checkpoint_required=checkpoint_required,
        live_status=live_status,
        calibration_command_high_water=calibration_command_high_water,
        challenger_state=challenger_state,
    )
    with _REPORT_CACHE_LOCK:
        existing = _REPORT_CACHE.get(key)
        if existing is not None:
            _REPORT_CACHE.move_to_end(key)
            return existing
        _REPORT_CACHE[key] = projected
        _REPORT_CACHE.move_to_end(key)
        while len(_REPORT_CACHE) > _REPORT_CACHE_MAX_ENTRIES:
            _REPORT_CACHE.popitem(last=False)
    return projected


def build_learning_artifact(
    report: LearningReport,
    records: Sequence[ModelEvidenceRecord],
) -> bytes:
    """Serialize the exact report projection plus current grey audit references."""

    if not isinstance(report, LearningReport):
        raise TypeError("report must be a LearningReport")
    current = [
        record.model_dump(mode="json")
        for record in records
        if isinstance(record, ModelEvidenceRecord) and record.schema_version == MODEL_EVIDENCE_SCHEMA_VERSION
    ]
    return _canonical_bytes(
        {
            "artifact_schema": ARTIFACT_SCHEMA,
            "revision": report.revision,
            "report": report.as_dict(),
            "records": current,
        }
    )


def backend_learning_report() -> tuple[LearningReport, tuple[ModelEvidenceRecord, ...]]:
    """Read every backend authority once and return its one cached projection."""

    from common import datastore
    from common.controller_model_state import ControllerModelStore
    from common.persistence.control import mpc_calibration_command_revision, read_control, read_pending_control_writes
    from common.persistence.model_challenger import read_model_challenger
    from common.persistence.model_evidence import read_model_activation, read_model_evidence
    from common.persistence.runtime import (
        read_status,
    )

    # Take a single deferred SQLite read snapshot. BEGIN IMMEDIATE would
    # unnecessarily exclude the controller writer. Never use a staged or
    # cached checkpoint to patch over missing or corrupt persisted bytes.
    connection = datastore.connection()
    connection.execute("SAVEPOINT learning_report")
    errors = []
    try:
        records = tuple(read_model_evidence())
        status = read_status()
        try:
            challenger = read_model_challenger()
        except ValueError:
            challenger = None
            errors.append("challenger-schema-invalid")
        try:
            checkpoint = ControllerModelStore().load_strict("mpc")
        except ValueError:
            checkpoint = None
            errors.append("checkpoint-schema-invalid")
        activation = read_model_activation()
        control = read_control()
        high_water = mpc_calibration_command_revision(control, read_pending_control_writes())
    finally:
        connection.execute("RELEASE learning_report")
    live = None
    if isinstance(status, Mapping):
        direct = status.get("learning")
        controller = status.get("controller")
        nested = controller.get("learning") if isinstance(controller, Mapping) else None
        live = direct if isinstance(direct, Mapping) else nested
    reference = checkpoint.get("challenger_authority") if checkpoint else None
    expected = (
        None
        if challenger is None or challenger.phase == "retired"
        else {"challenger_id": challenger.challenger_id, "revision": challenger.revision}
    )
    # An unresolved transition is time-sensitive: never cache the result
    # beyond this read or let a cached projection mask a stalled writer.
    project = current_learning_report
    if errors or reference != expected:
        observation = _BackendObservation(status, control, tuple(errors))
        project = partial(build_learning_report, _observation=observation)
    report = project(
        records,
        activation_state=activation,
        checkpoint=checkpoint,
        checkpoint_required=True,
        live_status=live,
        calibration_command_high_water=high_water,
        challenger_state=challenger,
    )
    return report, records


def diagnostic_learning_report() -> ControllerLearningReport:
    """Return the generic owned envelope for the final MPC report."""

    report, _records = backend_learning_report()
    return ControllerLearningReport(
        controller="mpc",
        schema_version=1,
        revision=report.revision,
        report=cast(Mapping[str, JsonValue], report.as_dict()),
    )
