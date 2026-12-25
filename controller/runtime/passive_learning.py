"""Off-path consumers of Hold's physical trajectory, with no actuator authority."""

from __future__ import annotations

import logging
import queue
from collections.abc import Mapping
from copy import deepcopy
from threading import Event, Thread

from common.controller_model_state import ControllerModelStore
from common.persistence.learning_trajectory import LearningTrajectoryRepository
from common.persistence.protocols import JsonValue
from controller.model_learning.contracts import CandidateOrigin, FrameObservation
from controller.model_learning.hybrid_runtime import HybridLearner
from controller.runtime.model_persistence import ModelPersistenceWorker


class _MpcWorker:
    """One bounded input queue per trace. Never stall Hold on an inactive solver."""

    def __init__(
        self,
        settings: Mapping[str, JsonValue],
        repository: LearningTrajectoryRepository,
        persistence: ModelPersistenceWorker,
        partition: str,
        session_id: str,
        cook_id: str,
        logger: logging.Logger,
    ) -> None:
        self._settings = settings
        self._repository = repository
        self._persistence = persistence
        self._partition = partition
        self._session = session_id
        self._cook = cook_id
        self._logger = logger
        self._queue: queue.Queue[FrameObservation] = queue.Queue(maxsize=60)
        self._stop = Event()
        self._cancel = Event()
        self._thread: Thread | None = None

    def observe(self, frame: FrameObservation) -> None:
        if self._stop.is_set() or self._cancel.is_set():
            return
        try:
            self._queue.put_nowait(frame)
            if self._thread is None:
                thread = Thread(target=self._run, name="passive-mpc", daemon=True)
                thread.start()
                self._thread = thread
        except (queue.Full, RuntimeError) as error:
            self._cancel.set()
            self._logger.warning(f"Passive MPC observation unavailable: {error}")

    def _run(self) -> None:
        try:
            # Optional native dependencies belong to the observer, not startup.
            from controller.model_learning.passive_mpc import PassiveMpcLearner

            learner = PassiveMpcLearner(
                settings=self._settings,
                repository=self._repository,
                persistence=self._persistence,
                partition=self._partition,
                session_id=self._session,
                cook_id=self._cook,
                logger=self._logger,
                cancelled=self._cancel.is_set,
            )
            try:
                while not self._cancel.is_set():
                    try:
                        frame = self._queue.get(timeout=0.25)
                    except queue.Empty:
                        if self._stop.is_set() and self._queue.empty():
                            learner.finish()
                            return
                    else:
                        learner.observe(frame)
                    learner.poll()
            finally:
                learner.close()
        except Exception as error:
            self._cancel.set()
            self._logger.warning(f"Passive MPC learning unavailable: {error}")

    def close(self, *, durable: bool) -> None:
        if not durable:
            self._cancel.set()
        self._stop.set()
        if durable and self._thread is not None:
            self._thread.join(timeout=8.0)
            if self._thread.is_alive():
                self._cancel.set()
                self._logger.warning("Passive MPC learning timed out at Stop")


class PassiveLearning:
    """Own only the learners not owned by the active controller for this trace."""

    def __init__(
        self,
        *,
        controller: str,
        settings: Mapping[str, JsonValue],
        repository: LearningTrajectoryRepository,
        persistence: ModelPersistenceWorker,
        partition: str,
        session_id: str,
        cook_id: str,
        logger: logging.Logger,
    ) -> None:
        self.session_id = session_id
        self.cook_id = cook_id
        self.partition = partition
        self.controller = controller
        self._logger = logger
        self._hybrid: HybridLearner | None = None
        self._mpc: _MpcWorker | None = None
        self._observed = False
        if controller != "adaptive_hybrid":
            hybrid = HybridLearner(
                trajectory_repository=repository,
                model_persistence=persistence,
                fit_partition_digest=lambda: partition,
                logger=logger,
            )
            try:
                stored = ControllerModelStore().load_strict("adaptive_hybrid")
                if stored is not None:
                    hybrid.restore(stored)
                hybrid.bind_learning_identity(session_id, cook_id, hybrid.generation)
                self._hybrid = hybrid
            except Exception as error:
                hybrid.close()
                logger.warning(f"Passive Hybrid restore unavailable: {error}")
        controllers = settings.get("controller")
        configs = controllers.get("config") if isinstance(controllers, Mapping) else None
        mpc = configs.get("mpc") if isinstance(configs, Mapping) else None
        if (
            controller != "mpc"
            and isinstance(mpc, Mapping)
            and (mpc.get("enable_online_adaptation") is True or mpc.get("enable_identification") is True)
        ):
            self._mpc = _MpcWorker(deepcopy(settings), repository, persistence, partition, session_id, cook_id, logger)

    @property
    def hybrid_generation(self) -> int | None:
        return None if self._hybrid is None else self._hybrid.generation

    def observe(self, frame: FrameObservation) -> None:
        self._observed = True
        if self._mpc is not None:
            self._mpc.observe(frame)

    def close(self, *, durable: bool) -> None:
        hybrid = self._hybrid
        if hybrid is not None:
            try:
                if durable and self._observed and not hybrid.schedule_corpus_fit(CandidateOrigin.PASSIVE_ONLINE):
                    self._logger.warning("Passive Hybrid fit could not be scheduled")
            finally:
                hybrid.close()
        if self._mpc is not None:
            self._mpc.close(durable=durable)
