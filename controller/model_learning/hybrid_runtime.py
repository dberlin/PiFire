"""Passive Stop-time learning and installation-bound Adaptive Hybrid checkpoints."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from threading import Event, Lock, Thread, current_thread
from typing import Protocol, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from common.controller_model_state import ControllerModelStore
from common.cook_diagnostics import ControllerLearningReport
from common.learning_trajectory import (
    Digest,
    ModelFitLineage,
    NonNegativeFloat,
    NonNegativeInt,
    PositiveInt,
    canonical_trajectory_digest,
)
from common.persistence.learning_trajectory import FitCorpusEmptyError, FitCorpusSnapshot, LearningTrajectoryRepository
from controller.base import ControllerLearningDiagnostics
from controller.hybrid_control import CookProfile
from controller.model_learning.contracts import CandidateOrigin, FitRequest
from controller.model_learning.hybrid_fitting import (
    HYBRID_CONFIG_DIGEST,
    MIN_COAST_WINDOWS,
    MIN_TRAINING_FRAMES,
    MIN_VALIDATION_FRAMES,
    HybridFitResult,
    current_hybrid_evidence_error,
    fit_hybrid_corpus,
    hybrid_model_digest,
    validate_profile,
    validation_decision,
)
from controller.model_learning.installation_identity import (
    InstallationIdentityProvider,
    InstallationIdentityUnavailable,
    installation_identity_digest,
    os_installation_identity,
)
from controller.mpc_coast import QualifiedCoastProfile
from controller.runtime.model_persistence import ModelPersistenceWorker

_NAME = "adaptive_hybrid"
_SCHEMA = 1
_COLD_DIGEST = hybrid_model_digest(None)
_CLOSE_TIMEOUT_S = 2.0


class _Logger(Protocol):
    def error(self, message: str, /) -> None: ...


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", allow_inf_nan=False)


class _Dynamics(_Record):
    # Never serialize fire, observer, trim, or even the learned policy's fixed initial conditions.
    dead_s: float
    burn_s: float
    heat_c_s: float
    cool_s: float
    # Zero is the original fan-independent model. Omit it to preserve v1 checksums.
    fan_loss: float = Field(default=0.0, ge=0, le=1, exclude_if=lambda value: value == 0)

    def profile(self) -> CookProfile:
        return CookProfile(
            dead_s=self.dead_s, burn_s=self.burn_s, heat_c_s=self.heat_c_s, cool_s=self.cool_s, fan_loss=self.fan_loss
        )


class _Fit(_Record):
    reason: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,95}$")
    request_id: Digest | None = None
    corpus_digest: Digest | None = None
    corpus_revision: NonNegativeInt | None = None
    candidate_digest: Digest | None = None
    training_frames: NonNegativeInt = 0
    validation_frames: NonNegativeInt = 0
    coast_windows: NonNegativeInt = 0
    candidate_mae_c: NonNegativeFloat | None = None
    incumbent_mae_c: NonNegativeFloat | None = None
    candidate_coast_mae_c: NonNegativeFloat | None = None
    incumbent_coast_mae_c: NonNegativeFloat | None = None
    baseline_mae_c: NonNegativeFloat | None = None
    baseline_coast_mae_c: NonNegativeFloat | None = None

    @classmethod
    def result(cls, request: FitRequest, result: HybridFitResult) -> Self:
        if (result.reason == "qualified") != (result.profile is not None):
            raise ValueError("inconsistent qualification")
        if result.profile is not None:
            validate_profile(result.profile)
        return cls(
            reason=result.reason,
            request_id=request.request_id,
            corpus_digest=request.fit_corpus.corpus_digest,
            corpus_revision=request.fit_corpus.corpus_revision,
            candidate_digest=None if result.profile is None else hybrid_model_digest(result.profile),
            training_frames=result.training_frames,
            validation_frames=result.validation_frames,
            coast_windows=result.coast_windows,
            candidate_mae_c=result.candidate_mae_c,
            incumbent_mae_c=result.incumbent_mae_c,
            candidate_coast_mae_c=result.candidate_coast_mae_c,
            incumbent_coast_mae_c=result.incumbent_coast_mae_c,
            baseline_mae_c=result.baseline_mae_c,
            baseline_coast_mae_c=result.baseline_coast_mae_c,
        )

    @model_validator(mode="after")
    def _validate_decision(self) -> Self:
        if not ((self.request_id is None) == (self.corpus_digest is None) == (self.corpus_revision is None)):
            raise ValueError("incomplete fit identity")
        if (self.reason == "qualified") != (self.candidate_digest is not None):
            raise ValueError("inconsistent hybrid selection")
        if self.reason in ("qualified", "rollback", "no-improvement"):
            if (
                self.request_id is None
                or self.training_frames < MIN_TRAINING_FRAMES
                or self.validation_frames < MIN_VALIDATION_FRAMES
                or self.coast_windows < MIN_COAST_WINDOWS
                or self.baseline_mae_c is None
                or self.baseline_coast_mae_c is None
                or self.incumbent_mae_c is None
                or self.incumbent_coast_mae_c is None
                or (self.candidate_mae_c is None) != (self.candidate_coast_mae_c is None)
            ):
                raise ValueError("missing validation evidence")
            decision = validation_decision(
                self.candidate_mae_c,
                self.candidate_coast_mae_c,
                self.incumbent_mae_c,
                self.incumbent_coast_mae_c,
                self.baseline_mae_c,
                self.baseline_coast_mae_c,
            )
            if decision != self.reason:
                raise ValueError("inconsistent validation decision")
        return self


class _Checkpoint(_Record):
    schema_version: PositiveInt
    revision: PositiveInt
    role_generation: NonNegativeInt
    installation_digest: Digest
    partition_digest: Digest
    configuration_digest: Digest
    model_digest: Digest
    profile: _Dynamics | None
    retained_decision: _Fit | None
    fit: _Fit

    @property
    def decision(self) -> _Fit | None:
        return self.fit if self.fit.reason in ("qualified", "rollback") else self.retained_decision

    @model_validator(mode="after")
    def _validate_authority(self) -> Self:
        if self.schema_version != _SCHEMA or self.configuration_digest != HYBRID_CONFIG_DIGEST:
            raise ValueError("incompatible hybrid policy")
        if self.role_generation > self.revision:
            raise ValueError("impossible hybrid generation")
        if self.fit.reason in ("qualified", "rollback") and self.retained_decision is not None:
            raise ValueError("multiple current hybrid decisions")
        decision = self.decision
        if (decision is None) != (self.role_generation == 0):
            raise ValueError("hybrid decision generation mismatch")
        profile = None if self.profile is None else self.profile.profile()
        if profile is not None:
            validate_profile(profile)
            if decision is None or decision.reason != "qualified" or decision.candidate_digest != self.model_digest:
                raise ValueError("unqualified hybrid profile")
        elif decision is not None and (decision.reason != "rollback" or self.role_generation < 2):
            raise ValueError("invalid hybrid rollback")
        if self.model_digest != hybrid_model_digest(profile):
            raise ValueError("hybrid model digest mismatch")
        return self

    def snapshot(self) -> dict[str, object]:
        payload = self.model_dump(mode="json")
        payload["checkpoint_digest"] = canonical_trajectory_digest(payload)
        return payload


def _decode(snapshot: object) -> _Checkpoint:
    if not isinstance(snapshot, Mapping):
        raise TypeError("missing hybrid checkpoint")
    payload = dict(snapshot)
    checksum = payload.pop("checkpoint_digest", None)
    checkpoint = _Checkpoint.model_validate(payload)
    if checksum != canonical_trajectory_digest(checkpoint.model_dump(mode="json")):
        raise ValueError("hybrid checkpoint digest mismatch")
    return checkpoint


def load_mpc_coast_profile(
    partition: Callable[[], str | None], *, installation: InstallationIdentityProvider = os_installation_identity
) -> QualifiedCoastProfile | None:
    """Read only qualified, committed fire dynamics, never Hybrid's operating state."""
    raw = ControllerModelStore().load_strict(_NAME)
    if raw is None:
        return None
    checkpoint = _decode(raw)
    if (
        checkpoint.profile is None
        or checkpoint.snapshot() != raw
        or checkpoint.installation_digest != installation_identity_digest(installation)
        or checkpoint.partition_digest != partition()
    ):
        return None
    return QualifiedCoastProfile(
        checkpoint.profile.profile(), checkpoint.model_digest, checkpoint.role_generation, checkpoint.revision
    )


def validated_hybrid_authority(snapshot: Mapping[str, object]) -> tuple[int, str, int] | None:
    """Validate the immutable trace projection without consulting the local installation."""
    try:
        checkpoint = _decode(snapshot)
    except TypeError, ValueError, OverflowError:
        return None
    return checkpoint.role_generation, checkpoint.model_digest, checkpoint.revision


def _diagnostics(checkpoint: _Checkpoint | None, fit: _Fit | None, *, fitting: bool = False) -> dict[str, JsonValue]:
    profile = None if checkpoint is None else checkpoint.profile
    return {
        "status": "fitting" if fitting else "active" if profile is not None else "cold",
        "revision": 0 if checkpoint is None else checkpoint.revision,
        "role_generation": 0 if checkpoint is None else checkpoint.role_generation,
        "model_digest": _COLD_DIGEST if checkpoint is None else checkpoint.model_digest,
        "profile": None if profile is None else profile.model_dump(mode="json"),
        "fit": None if fit is None else fit.model_dump(mode="json"),
    }


def diagnostic_learning_report() -> ControllerLearningReport:
    """Report only committed state, never the store's in-process staging cache."""
    try:
        raw = ControllerModelStore().load_strict(_NAME)
        checkpoint = None if raw is None else _decode(raw)
        if checkpoint is not None and checkpoint.installation_digest != installation_identity_digest():
            raise ValueError("installation mismatch")
    except TypeError, ValueError, OverflowError, InstallationIdentityUnavailable:
        report = _diagnostics(None, _Fit(reason="checkpoint-invalid"))
    else:
        report = _diagnostics(checkpoint, None if checkpoint is None else checkpoint.fit)
    return ControllerLearningReport(
        controller=_NAME, schema_version=_SCHEMA, revision=canonical_trajectory_digest(report), report=report
    )


@dataclass(frozen=True, slots=True)
class _Binding:
    session_id: str
    cook_id: str
    generation: int


@dataclass(frozen=True, slots=True)
class _Intent:
    ticket: str
    binding: _Binding
    partition: str
    parent: _Checkpoint | None
    failure: str | None
    cancelled: Event = field(default_factory=Event)


class HybridLearner:
    """One bounded off-path fit per Stop; only a durable decision changes authority."""

    def __init__(
        self,
        *,
        trajectory_repository: LearningTrajectoryRepository | None,
        model_persistence: ModelPersistenceWorker | None,
        fit_partition_digest: Callable[[], str | None] | None,
        logger: _Logger,
    ) -> None:
        self._repository = trajectory_repository
        self._persistence = model_persistence
        self._partition = fit_partition_digest
        self._logger = logger
        self._lock = Lock()
        self._checkpoint: _Checkpoint | None = None
        self._fit: _Fit | None = None
        self._binding: _Binding | None = None
        self._thread: Thread | None = None
        self._pending: _Intent | None = None
        self._terminal: str | None = None
        self._closed = False
        self._diagnostics = self._live_diagnostics()

    @property
    def profile(self) -> CookProfile | None:
        checkpoint = self._checkpoint
        return None if checkpoint is None or checkpoint.profile is None else checkpoint.profile.profile()

    @property
    def generation(self) -> int:
        return 0 if self._checkpoint is None else self._checkpoint.role_generation

    @property
    def model_digest(self) -> str:
        return _COLD_DIGEST if self._checkpoint is None else self._checkpoint.model_digest

    def snapshot(self) -> dict[str, object] | None:
        return None if self._checkpoint is None else self._checkpoint.snapshot()

    def restore(self, snapshot: object) -> bool:
        # Generic load() also sees staged, failed, and superseded writes. A snapshot
        # supplied by the runner is not by itself permission to govern a cook.
        try:
            checkpoint = _decode(snapshot)
            if (
                self._partition is None
                or checkpoint.partition_digest != self._partition()
                or checkpoint.installation_digest != installation_identity_digest()
                or checkpoint.snapshot() != ControllerModelStore().load_strict(_NAME)
            ):
                return False
        except Exception:
            return False
        with self._lock:
            if self._pending is not None or self._closed or self._binding is not None:
                return False
            if self._checkpoint is not None and checkpoint.revision <= self._checkpoint.revision:
                return False
            self._checkpoint = checkpoint
            self._fit = checkpoint.fit
            self._diagnostics = self._live_diagnostics()
        return True

    def bind_learning_identity(self, session_id: str, cook_id: str | None, role_generation: int) -> None:
        binding = None
        if (
            isinstance(session_id, str)
            and session_id.strip()
            and session_id == session_id.strip()
            and isinstance(cook_id, str)
            and cook_id.strip()
            and cook_id == cook_id.strip()
            and type(role_generation) is int
            and role_generation >= 0
        ):
            binding = _Binding(session_id, cook_id, role_generation)
        with self._lock:
            self._binding = binding

    def _live_diagnostics(self) -> ControllerLearningDiagnostics:
        state = _diagnostics(self._checkpoint, self._fit, fitting=self._pending is not None)
        return ControllerLearningDiagnostics(schema_version=_SCHEMA, state=state)

    def get_learning_diagnostics(self) -> ControllerLearningDiagnostics:
        return self._diagnostics

    def _schedule_corpus_fit_ticket(self, origin: CandidateOrigin) -> str | None:
        return self._schedule(origin, failure=None)

    def schedule_corpus_fit(self, origin: CandidateOrigin) -> bool:
        return self._schedule_corpus_fit_ticket(origin) is not None

    def record_corpus_fit_failed(self, origin: CandidateOrigin, reason: str) -> bool:
        # Runner error text can contain exception details and installation paths.
        return self._schedule(origin, failure="corpus-barrier-failed") is not None

    def _schedule(self, origin: CandidateOrigin, *, failure: str | None) -> str | None:
        if (
            origin is not CandidateOrigin.PASSIVE_ONLINE
            or self._repository is None
            or self._persistence is None
            or self._partition is None
        ):
            return None
        try:
            partition = self._partition()
        except Exception:
            return None
        if partition is None:
            return None
        with self._lock:
            if self._closed or self._pending is not None or self._binding is None:
                return None
            intent = _Intent(uuid4().hex, self._binding, partition, self._checkpoint, failure)
            self._pending = intent
            self._diagnostics = self._live_diagnostics()
            self._terminal = None
            self._thread = Thread(target=self._run, args=(intent,), name="hybrid-corpus-fit", daemon=True)
            try:
                self._thread.start()
            except RuntimeError:
                self._thread = None
                self._pending = None
                self._fit = _Fit(reason="worker-start-failed")
                self._diagnostics = self._live_diagnostics()
                return None
            return intent.ticket

    def poll_learning_off_path(self, *, live_origin: CandidateOrigin | None = None) -> str | None:
        with self._lock:
            return self._fit.reason if self._terminal is not None and self._fit is not None else None

    def _consume_terminal_corpus_fit_ticket(self, ticket: str, origin: CandidateOrigin) -> bool:
        with self._lock:
            if origin is not CandidateOrigin.PASSIVE_ONLINE or ticket != self._terminal:
                return False
            self._terminal = None
            return True

    def fail_corpus_fit(self, ticket: str, error: BaseException | str) -> None:
        with self._lock:
            # The threaded dispatcher supplies a failure code instead of the
            # opaque ticket when polling or submission itself raised.
            intent = self._pending
            if intent is not None and ticket in (intent.ticket, "fit-poll-failed", "fit-submission-failed"):
                intent.cancelled.set()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            thread = self._thread
        if thread is not None and thread is not current_thread():
            thread.join(timeout=_CLOSE_TIMEOUT_S)
            if thread.is_alive():
                with self._lock:
                    if self._pending is None:
                        return
                    self._pending.cancelled.set()
                    self._binding = None
                self._logger.error("Adaptive Hybrid learning cancelled after close timeout")

    def _current(self, intent: _Intent) -> bool:
        return (
            self._binding is intent.binding
            and self._checkpoint is intent.parent
            and self._partition is not None
            and self._partition() == intent.partition
        )

    def _request(self, intent: _Intent, snapshot: FitCorpusSnapshot, installation: str) -> FitRequest:
        request_id = canonical_trajectory_digest(
            {
                "controller": _NAME,
                "session_id": intent.binding.session_id,
                "cook_id": intent.binding.cook_id,
                "generation": intent.binding.generation,
                "installation": installation,
                "corpus": snapshot.identity.corpus_digest,
                "configuration": HYBRID_CONFIG_DIGEST,
                # The physical partition and legacy model identity are unchanged.
                "fit_method": "measured-pwm-v1",
                "parent": self.model_digest,
                "parent_generation": self.generation,
                "revision": 0 if intent.parent is None else intent.parent.revision,
            }
        )
        return FitRequest(
            request_id=request_id,
            origin=CandidateOrigin.PASSIVE_ONLINE,
            fit_corpus=snapshot.identity,
            configuration_digest=HYBRID_CONFIG_DIGEST,
            parent_incumbent_digest=self.model_digest,
            parent_incumbent_generation=self.generation,
            candidate_generation=self.generation + 1,
        )

    def _evaluate(self, intent: _Intent, installation: str) -> tuple[_Fit, CookProfile | None]:
        repository = self._repository
        assert repository is not None
        incumbent = self.profile
        if intent.failure is not None:
            return _Fit(reason=intent.failure), incumbent
        try:
            snapshot = repository.snapshot_fit_corpus(intent.partition)
        except FitCorpusEmptyError:
            return _Fit(reason="fit-corpus-empty"), incumbent
        except Exception:
            return _Fit(reason="fit-corpus-snapshot-failed"), incumbent
        if snapshot.identity.fit_partition_digest != intent.partition:
            return _Fit(reason="missing-cook-evidence"), incumbent
        error = current_hybrid_evidence_error(
            snapshot.segments,
            session_id=intent.binding.session_id,
            cook_id=intent.binding.cook_id,
            bound_generation=intent.binding.generation,
            incumbent_generation=self.generation,
        )
        if error is not None:
            return _Fit(reason=error), incumbent
        request = self._request(intent, snapshot, installation)
        repository.record_fit_request(
            snapshot,
            ModelFitLineage(
                request_id=request.request_id,
                parent_incumbent_digest=request.parent_incumbent_digest,
                parent_incumbent_generation=request.parent_incumbent_generation,
                candidate_generation=request.candidate_generation,
                fit_corpus=request.fit_corpus,
                fit_corpus_digest=request.fit_corpus.corpus_digest,
                trigger_origin=request.origin.value,
                result_status="running",
                candidate_digest=None,
            ),
        )
        try:
            result = fit_hybrid_corpus(request, snapshot.segments, incumbent)
            fit = _Fit.result(request, result)
            if fit.reason == "rollback" and incumbent is None:
                raise ValueError("cold profile cannot roll back")
            if intent.cancelled.is_set():
                raise RuntimeError("hybrid fit was cancelled")
            if not self._current(intent) or repository.status().corpus_revision != snapshot.identity.corpus_revision:
                repository.mark_fit_stale(request.request_id)
                return _Fit(
                    reason="stale",
                    request_id=request.request_id,
                    corpus_digest=snapshot.identity.corpus_digest,
                    corpus_revision=snapshot.identity.corpus_revision,
                ), incumbent
        except Exception:
            fit = _Fit(
                reason="fit-failed",
                request_id=request.request_id,
                corpus_digest=snapshot.identity.corpus_digest,
                corpus_revision=snapshot.identity.corpus_revision,
            )
            selected = incumbent
        else:
            selected = result.profile if fit.reason in ("qualified", "rollback") else incumbent
        changed = fit.reason in ("qualified", "rollback")
        repository.complete_fit(
            request.request_id,
            candidate_digest=hybrid_model_digest(selected) if changed else None,
            error=None if changed else fit.reason,
        )
        return fit, selected

    def _run(self, intent: _Intent) -> None:
        fit = _Fit(reason="fit-failed")
        committed = None
        try:
            installation = installation_identity_digest()
            store = ControllerModelStore()
            previous = store.load_strict(_NAME)
            parent = intent.parent
            revision = 0
            if previous is not None:
                stored = _decode(previous)
                revision = stored.revision
                if stored.installation_digest == installation and stored.partition_digest == intent.partition:
                    if stored != parent:
                        fit = _Fit(reason="stale")
                        return
                elif parent is not None:
                    fit = _Fit(reason="stale")
                    return
            elif parent is not None:
                fit = _Fit(reason="stale")
                return
            fit, selected = self._evaluate(intent, installation)
            repository = self._repository
            assert repository is not None
            rejection: str | None = None

            def before_save() -> bool:
                # Both completing the fit manifest and waiting for earlier worker
                # writes can outlive the corpus, installation, or runner binding.
                nonlocal rejection
                if (
                    installation != installation_identity_digest()
                    or store.load_strict(_NAME) != previous
                    or (
                        fit.corpus_revision is not None
                        and fit.reason != "stale"
                        and repository.status().corpus_revision != fit.corpus_revision
                    )
                    or not self._current(intent)
                ):
                    rejection = "stale"
                elif intent.cancelled.is_set() and fit.reason != "fit-failed":
                    rejection = "fit-failed"
                return rejection is None

            if not before_save():
                fit = _Fit(reason=rejection or "stale")
                return
            changed = fit.reason in ("qualified", "rollback")
            if parent is None and previous is not None and not changed:
                # The single store slot belongs to another partition or installation.
                # Keep its incumbent until this partition qualifies a replacement.
                return
            proposed = _Checkpoint(
                schema_version=_SCHEMA,
                revision=revision + 1,
                role_generation=self.generation + int(changed),
                installation_digest=installation,
                partition_digest=intent.partition,
                configuration_digest=HYBRID_CONFIG_DIGEST,
                model_digest=hybrid_model_digest(selected),
                profile=None
                if selected is None
                else _Dynamics(
                    dead_s=selected.dead_s,
                    burn_s=selected.burn_s,
                    heat_c_s=selected.heat_c_s,
                    cool_s=selected.cool_s,
                    fan_loss=selected.fan_loss,
                ),
                retained_decision=None if changed or parent is None else parent.decision,
                fit=fit,
            )
            persistence = self._persistence
            assert persistence is not None
            snapshot = proposed.snapshot()
            receipt = persistence.submit_durable_checkpoint(_NAME, snapshot, before_save=before_save)
            # NONADVANCING also completes a receipt; insist on the exact committed winner.
            if (
                receipt.accepted
                and receipt.wait()
                and receipt.completed
                and receipt.durable
                and store.load_strict(_NAME) == snapshot
            ):
                committed = proposed
            else:
                fit = _Fit(reason=rejection or "checkpoint-failed")
        except Exception as error:
            fit = _Fit(reason="learning-failed")
            self._logger.error(f"Adaptive Hybrid learning failed: {type(error).__name__}")
        finally:
            with self._lock:
                if committed is not None:
                    self._checkpoint = committed
                self._fit = fit
                self._terminal = intent.ticket
                self._pending = None
                self._diagnostics = self._live_diagnostics()
