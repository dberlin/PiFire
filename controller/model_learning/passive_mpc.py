"""Cumulative MPC identification while a different controller owns the grill."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Never

from common.controller_model_state import ControllerModelStore
from common.persistence.learning_trajectory import LearningTrajectoryRepository
from common.persistence.model_challenger import (
    ModelChallengerState,
    compare_and_swap_model_challenger,
    read_model_challenger,
)
from common.persistence.model_evidence import read_model_activation
from controller import mpc_snapshot
from controller.model_learning.activation import GreyControlPairDescriptor
from controller.model_learning.contracts import CandidateOrigin, FrameObservation
from controller.model_learning.grey_runtime import GreyLearningRuntime, PassiveFitAuthority
from controller.model_learning.installation_identity import installation_identity_digest
from controller.model_learning.migration import is_unlearned_mpc_incumbent
from controller.mpc_config import normalize_config
from controller.mpc_factory import MpcPairFactory, OwnedMpcPair
from controller.mpc_model import MODEL_SCHEMA
from controller.runtime.model_fitting import CandidatePair, GreyFitError
from controller.runtime.model_persistence import ModelPersistenceWorker

_STOP_TIMEOUT_S = 5.0
_CHECKPOINT_TIMEOUT_S = 2.0


def _no_control(*_args: object) -> Never:
    raise RuntimeError("passive MPC identification cannot run a control policy")


def _section(settings: Mapping[str, object], key: str) -> Mapping[str, object]:
    section = settings[key]
    if not isinstance(section, Mapping):
        raise TypeError(f"{key} settings must be a mapping")
    return section


class PassiveMpcLearner:
    """Single-worker owner of an inert incumbent and the normal grey fit lifecycle.

    A prepared challenger is checkpointed for replay, never evaluated against
    an unseeded incumbent. Only a later selected MPC can authorize it.
    """

    def __init__(
        self,
        *,
        settings: Mapping[str, object],
        repository: LearningTrajectoryRepository,
        persistence: ModelPersistenceWorker,
        partition: str,
        session_id: str,
        cook_id: str,
        logger: logging.Logger,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> None:
        self._runtime: GreyLearningRuntime | None = None
        self._pair: OwnedMpcPair | None = None
        self._cancelled = cancelled
        self._deadline: float | None = None
        self._published = False
        self._online_triggered = False
        self._persistence = persistence
        config = _section(_section(settings, "controller"), "config").get("mpc", {})
        if not isinstance(config, Mapping):
            raise TypeError("mpc settings must be a mapping")
        self._online = config.get("enable_online_adaptation") is True
        self._identification = config.get("enable_identification") is True
        if cancelled() or not (self._online or self._identification):
            return
        current = read_model_challenger()
        if current is not None and current.phase != "retired":
            return
        units = _section(settings, "globals")["units"]
        if units not in ("C", "F"):
            raise ValueError("invalid MPC temperature units")
        cycle = settings["cycle_data"]
        if not isinstance(cycle, Mapping):
            raise TypeError("cycle_data must be a mapping")
        configured = normalize_config(config)
        self._store = ControllerModelStore()
        self._original = self._store.load_strict("mpc")
        self._activation = read_model_activation()
        installation = installation_identity_digest()
        factory = MpcPairFactory(
            configured,
            units,
            cycle,
            advance_calibration=_no_control,
            model_authority=lambda: (0 if self._original is None else self._original["revision"], None),
            on_policy_failure=_no_control,
        )
        snapshot = self._incumbent_checkpoint(installation)
        if snapshot is None:
            if self._activation is not None:
                raise ValueError("cannot identify against an activation without an MPC checkpoint")
            pair = factory.build(
                factory.configured(configured, candidate_generation=0, role_generation=0), authorized=False
            )
        else:
            pair = factory.restore(GreyControlPairDescriptor.from_dict(snapshot["active_pair"]))
        self._pair = pair
        try:
            parameters = pair.core.snapshot_parameters()
            if snapshot is None:
                self._base = mpc_snapshot.new_grey_learning_snapshot(
                    revision=0 if self._original is None else self._original["revision"],
                    parameters=parameters,
                    metadata=None,
                    installation_identity_digest=installation,
                )
                self._base["active_pair"] = pair.descriptor.to_dict()
                self._base["identities"]["active_digest"] = pair.descriptor.model_digest
            else:
                self._base = snapshot
                if any(
                    parameters[key] != self._base["active"]["parameters"][key] for key in mpc_snapshot.MODEL_PARAM_KEYS
                ):
                    raise ValueError("MPC checkpoint parameters do not match the incumbent pair")
            components = CandidatePair(pair.estimator, pair.solver)
            self._runtime = GreyLearningRuntime(
                pair_factory=factory,
                activation_runtime=PassiveFitAuthority(
                    configured=configured,
                    submit_evidence=lambda record: persistence.submit_evidence(record).accepted,
                    incumbent_current=self._incumbent_current,
                ),
                learning_enabled=True,
                units=units,
                cycle_data=dict(cycle),
                active_pair=lambda: pair,
                active_components=lambda: components,
                configuration=lambda: pair.core.config,
                snapshot_parameters=lambda: self._base["active"]["parameters"],
                trajectory_repository=repository,
                fit_partition_digest=lambda: partition,
                sync_configuration=_no_control,
                append_trace=None,
                logger=logger,
            )
            self._runtime.bind_learning_identity(session_id, cook_id, pair.descriptor.role_generation)
        except BaseException:
            self.close()
            raise

    def _incumbent_checkpoint(self, installation: str):
        if self._original is None:
            return None
        if self._original["version"] != MODEL_SCHEMA:
            raise ValueError("MPC checkpoint requires active-controller revalidation")
        snapshot = mpc_snapshot.migrate_grey_learning_snapshot(self._original)
        # A first MPC startup writes exactly this revision-zero envelope.
        # Never restore its parameters or treat a legacy/foreign model as empty.
        if snapshot["active_pair"] is None:
            if self._original == mpc_snapshot.new_grey_learning_snapshot(
                revision=0, parameters=snapshot["active"]["parameters"], metadata=None
            ):
                return None
            raise ValueError("MPC checkpoint has no restorable incumbent")
        if snapshot["installation_identity_digest"] != installation:
            raise ValueError("MPC checkpoint requires active-controller revalidation")
        activation = snapshot["activation"]
        if activation["phase"] == "prepared" or activation["pending_persistence"] or activation["pending_swap"]:
            raise ValueError("MPC activation pending")
        pair = snapshot["active_pair"]
        identities = snapshot["identities"]
        if (
            identities["active_digest"] != pair["model_digest"]
            or identities["active_generation"] != pair["role_generation"]
            or self._activation is not None
            and (
                self._activation.phase == "prepared"
                or self._activation.active_pair != GreyControlPairDescriptor.from_dict(pair)
            )
        ):
            raise ValueError("MPC checkpoint does not match the incumbent authority")
        if self._activation is None and is_unlearned_mpc_incumbent(snapshot):
            return None
        return snapshot

    def _incumbent_current(self) -> bool:
        return (
            not self._cancelled()
            and (self._deadline is None or time.monotonic() < self._deadline)
            and read_model_activation() == self._activation
            and self._store.load_strict("mpc") == self._original
        )

    def observe(self, observation: FrameObservation) -> None:
        runtime = self._runtime
        if runtime is None or not self._online or self._published or self._cancelled():
            return
        generation = runtime.learning_role_generation
        if observation.role_generation != generation:
            observation = replace(observation, role_generation=generation)
        runtime.observe_frame(observation)
        # The trajectory writer can still be committing this accepted frame.
        self._online_triggered |= runtime.corpus_fit_pending

    def _publish(self, challenger: ModelChallengerState) -> None:
        checkpoint = {
            **self._base,
            "revision": self._base["revision"] + 1,
            "challenger_authority": {"challenger_id": challenger.challenger_id, "revision": challenger.revision},
        }
        deadline = time.monotonic() + _CHECKPOINT_TIMEOUT_S
        if self._deadline is not None:
            deadline = min(deadline, self._deadline)

        def admitted() -> bool:
            return self._incumbent_current() and read_model_challenger() == challenger and time.monotonic() < deadline

        receipt = self._persistence.submit_durable_checkpoint("mpc", checkpoint, before_save=admitted)
        if not receipt.wait(max(0.0, deadline - time.monotonic())) or self._store.load_strict("mpc") != checkpoint:
            raise RuntimeError(
                f"passive MPC checkpoint not durable: {receipt.error or 'authority changed or timed out'}"
            )
        self._published = True

    def poll(self) -> None:
        runtime = self._runtime
        if runtime is None or self._published or self._cancelled() or not runtime.corpus_fit_pending:
            return
        delivery, _ = runtime.poll_learning_off_path()
        failure = runtime.corpus_fit_failure
        preparation = None if delivery is None else delivery.preparation
        if preparation is not None and preparation.accepted:
            challenger = read_model_challenger()
            if (
                challenger is not None
                and challenger.phase == "evaluating"
                and challenger.revision == 0
                and challenger.fit_lineage.request_id == preparation.candidate.request.request_id
            ):
                try:
                    if failure is None:
                        self._publish(challenger)
                finally:
                    if not self._published and read_model_challenger() == challenger:
                        # A replacement singleton may also start at revision zero.
                        # CAS the immutable fit lineage as well as the revision.
                        retired_ms = time.time_ns() // 1_000_000
                        compare_and_swap_model_challenger(
                            expected_revision=challenger.revision,
                            replacement=replace(
                                challenger,
                                revision=challenger.revision + 1,
                                phase="retired",
                                retirement_reason="passive-checkpoint-failed",
                                updated_ms=retired_ms,
                                retired_ms=retired_ms,
                            ),
                        )
            elif failure is None:
                raise RuntimeError("passive MPC challenger ownership changed")
        if failure is not None:
            raise RuntimeError(f"{failure[0]}: {failure[1]}")
        if preparation is not None and not preparation.accepted:
            raise RuntimeError(f"passive MPC preparation failed: {preparation.blockers}: {preparation.detail}")
        message = None if delivery is None else delivery.message
        if message is not None and isinstance(message.outcome, GreyFitError):
            error = message.outcome
            if error.error_type != "InsufficientWarmup":
                raise RuntimeError(f"passive MPC fit failed: {error.detail}")

    def finish(self) -> None:
        """After the journal barrier, drain online work and assess the final corpus."""
        runtime = self._runtime
        if runtime is None or self._published or self._cancelled():
            return
        self._deadline = time.monotonic() + _STOP_TIMEOUT_S
        request_final = self._identification or self._online_triggered
        while not self._cancelled() and not self._published:
            if not runtime.corpus_fit_pending:
                if not request_final:
                    break
                request_final = False
                runtime.request_corpus_fit(CandidateOrigin.PASSIVE_ONLINE)
            self.poll()
            if runtime.corpus_fit_pending:
                remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("passive MPC fit did not drain at Stop")
                time.sleep(min(0.025, remaining))
        if not self._cancelled() and not self._persistence.barrier(timeout=max(0.0, self._deadline - time.monotonic())):
            raise TimeoutError("passive MPC evidence did not drain at Stop")

    def close(self) -> None:
        runtime, self._runtime = self._runtime, None
        pair, self._pair = self._pair, None
        try:
            if runtime is not None:
                runtime.close()
        finally:
            if pair is not None:
                pair.close()
