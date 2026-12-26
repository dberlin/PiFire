"""Fit passive Adaptive Hybrid evidence and qualify it on unseen physical coasts."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, replace
from functools import partial
from itertools import groupby, pairwise

import numpy as np

from common.learning_trajectory import (
    TRAJECTORY_OBSERVATION_SCHEMA_VERSION,
    FrameDeliveryCertainty,
    LearningTrajectoryFrame,
    LearningTrajectorySegment,
    canonical_trajectory_digest,
)
from common.mpc_learning import MPC_OBSERVATION_FRAME_S
from common.persistence.learning_trajectory import trajectory_frame_prefix_digest
from controller.hybrid_control import (
    COAST_HORIZON_S,
    MAX_TRANSPORT_LAG_S,
    CoastController,
    CookProfile,
    default_profiles,
)
from controller.model_learning.contracts import CandidateOrigin, FitRequest, FloatArray
from controller.runtime.learning_trajectory import _DEFAULT_SAMPLE_AGE_LIMIT_MS

_FRAME = MPC_OBSERVATION_FRAME_S
_MAX_LAG = MAX_TRANSPORT_LAG_S // _FRAME
_AMBIENT = 20.0
_BURN_GRID_S = (10.0, 15.0, 19.0, 25.0, 30.0, 40.0, 50.0, 60.0, 75.0, 90.0, 100.0, 120.0, 150.0, 180.0, 240.0)
_MIN_COAST_FRAMES = 3
_MIN_FEED = 0.05
_MIN_TRAINING_ROWS = 40
MIN_TRAINING_FRAMES = _MAX_LAG + 1 + _MIN_TRAINING_ROWS
MIN_VALIDATION_FRAMES = 30
MIN_COAST_WINDOWS = 2
HYBRID_CONFIG_DIGEST = canonical_trajectory_digest(
    {
        "controller": "adaptive_hybrid",
        "policy_version": 1,
        "frame_s": _FRAME,
        "max_lag_s": MAX_TRANSPORT_LAG_S,
        "coast_s": COAST_HORIZON_S,
        "burn_s": list(_BURN_GRID_S),
        "ambient_c": _AMBIENT,
        "cold_bank": [asdict(profile) for profile in default_profiles()],
    }
)


@dataclass(frozen=True, slots=True)
class HybridFitResult:
    profile: CookProfile | None
    reason: str
    training_frames: int = 0
    validation_frames: int = 0
    coast_windows: int = 0
    candidate_mae_c: float | None = None
    incumbent_mae_c: float | None = None
    candidate_coast_mae_c: float | None = None
    incumbent_coast_mae_c: float | None = None
    baseline_mae_c: float | None = None
    baseline_coast_mae_c: float | None = None


def validate_profile(profile: CookProfile) -> None:
    """Bound transfer dynamics only. Fire, weather and trim never carry across cooks."""
    if not isinstance(profile, CookProfile) or not all(
        type(value) in (int, float) and math.isfinite(value) for value in asdict(profile).values()
    ):
        raise ValueError("expected a finite thermal profile")
    if not (
        0 <= profile.dead_s <= MAX_TRANSPORT_LAG_S
        and profile.dead_s % _FRAME == 0
        and _BURN_GRID_S[0] <= profile.burn_s <= _BURN_GRID_S[-1]
        and 0.05 <= profile.heat_c_s <= 2.0
        and 250 <= profile.cool_s <= 8_000
        and 120 <= profile.cool_s * profile.heat_c_s <= 2_500
        and profile.ambient_c == _AMBIENT
        and profile.initial_load == 0.25
        and 0 <= profile.fan_loss <= 1
    ):
        raise ValueError("unsupported Adaptive Hybrid dynamics or initial conditions")


def hybrid_model_digest(profile: CookProfile | None) -> str:
    parameters = None
    if profile is not None:
        validate_profile(profile)
        parameters = {key: float(value) for key, value in asdict(profile).items()}
    return canonical_trajectory_digest({"configuration": HYBRID_CONFIG_DIGEST, "profile": parameters})


def _eligible(frame: LearningTrajectoryFrame, segment: LearningTrajectorySegment) -> bool:
    provenance = segment.configuration_provenance
    # T_amb is the grey model's configured reference, not a measured input.
    # Match its recorded convention, then fit Hybrid against its own fixed
    # reference, exactly as the live coast predictor does.
    ambient = provenance.get("configured_ambient_c", _AMBIENT)
    return (
        ("physical_evidence_version" not in provenance or frame.independent_readback)
        and frame.effective_mode == "Hold"
        and frame.complete
        and frame.continuous
        and not frame.partial
        and not frame.calibration_origin
        and frame.role_generation is not None
        and frame.probe_valid
        and frame.probe_source is not None
        and 0 <= frame.temperature_sample_age_ms <= _DEFAULT_SAMPLE_AGE_LIMIT_MS
        and frame.monotonic_end_ms - frame.monotonic_start_ms == _FRAME * 1_000
        and frame.auger_delivery_certainty is FrameDeliveryCertainty.EXACT
        and frame.fan_delivery_certainty is FrameDeliveryCertainty.EXACT
        and frame.delivered_fan_on_seconds == _FRAME
        and 0 < frame.mean_actual_fan_duty <= 1
        # Before independent PWM readback, only full-on Hybrid was admissible.
        and (frame.mean_actual_fan_duty == 1 or "physical_evidence_version" in provenance)
        and frame.ambient_source == "configured"
        and isinstance(ambient, (int, float))
        and not isinstance(ambient, bool)
        and math.isclose(frame.ambient_temperature_c, ambient, rel_tol=0, abs_tol=1e-10)
        and frame.ambient_uncertainty_c == 0
        and -40 <= frame.chamber_temperature_c <= 500
    )


def _verified(segment: LearningTrajectorySegment) -> bool:
    if segment.collection_provenance.get("origin") != CandidateOrigin.PASSIVE_ONLINE.value:
        return False
    provenance = segment.configuration_provenance
    source = provenance.get("controller")
    version = provenance.get("physical_evidence_version")
    supported = type(version) is int and version == 1
    if source == "adaptive_hybrid":
        # Hybrid already requires independent measurements at active admission,
        # including for segments recorded before the shared physical journal.
        legacy = "physical_evidence_version" not in provenance
        return (legacy or supported) and provenance.get("hybrid_readback", True) is True
    generation = provenance.get("hybrid_generation")
    return (
        source in ("mpc", "pid_sp", "pid")
        and supported
        and provenance.get("hybrid_readback") is True
        and type(generation) is int
        and generation >= 0
    )


def current_hybrid_evidence_error(
    segments: tuple[LearningTrajectorySegment, ...],
    *,
    session_id: str,
    cook_id: str,
    bound_generation: int,
    incumbent_generation: int,
) -> str | None:
    """A prior cook alone cannot qualify or retire this cook's incumbent."""
    seen = verified = usable = False
    for segment in segments:
        if session_id not in segment.trace_session_ids:
            continue
        if segment.cook_id != cook_id:
            return "missing-cook-evidence"
        seen = True
        if not _verified(segment):
            continue
        verified = True
        frames = segment.scored_hold_frames
        provenance = segment.configuration_provenance
        if provenance["controller"] == "adaptive_hybrid":
            if any(frame.role_generation != incumbent_generation for frame in frames):
                return "missing-cook-evidence"
        elif bound_generation != incumbent_generation or provenance["hybrid_generation"] != incumbent_generation:
            # Cross-controller role generations belong to the source, not Hybrid.
            return "missing-cook-evidence"
        # At least one transition must actually survive the same run cuts as
        # fitting. Keep checking later segments for conflicting identities.
        if not usable:
            usable = any(_eligible(a, segment) and _eligible(b, segment) for a, b in pairwise(frames))
    if seen and not verified:
        return "request-segment-mismatch"
    return None if usable else "missing-cook-evidence"


def _matches(request: FitRequest, segments: tuple[LearningTrajectorySegment, ...]) -> bool:
    corpus = request.fit_corpus
    if corpus.schema_version != 2 or len(segments) != len(corpus.slices):
        return False
    # Rebuild the immutable identities: a cached digest alone does not verify
    # header provenance, canonical role coverage or the actual frame prefix.
    try:
        replace(corpus)
        session_ends: dict[str, int] = {}
        trace_ends: dict[str, int] = {}
        for segment, identity in zip(segments, corpus.slices, strict=True):
            frames = segment.scored_hold_frames
            if (
                segment.segment_id != identity.segment_id
                or segment.fit_partition_digest != corpus.fit_partition_digest
                or segment.content_digest != identity.segment_content_digest
                or len(segment.pre_roll_frames) != identity.pre_roll_count
                or not frames
                or len(frames) != identity.scored_count
                or identity.through_ordinal != len(segment.pre_roll_frames) + len(frames) - 1
                or replace(segment).content_digest != identity.segment_content_digest
                or trajectory_frame_prefix_digest((*segment.pre_roll_frames, *frames)) != identity.prefix_digest
            ):
                return False
            # Verify the whole manifest, but only admitted sources can supply
            # scored runs or conflict with another scored interval.
            if not _verified(segment):
                continue
            if (
                segment.state != "finalized"
                or segment.terminal_break_reason is None
                or segment.observation_schema_version != TRAJECTORY_OBSERVATION_SCHEMA_VERSION
            ):
                return False
            # Rollover can change trajectory IDs and repeat pre-roll, but a
            # physical interval must never be scored twice by the same trace.
            start = frames[0].monotonic_start_ms
            if start < session_ends.get(segment.trajectory_session_id, 0) or any(
                start < trace_ends.get(trace, 0) for trace in segment.trace_session_ids
            ):
                return False
            session_ends[segment.trajectory_session_id] = frames[-1].monotonic_end_ms
            for trace in segment.trace_session_ids:
                trace_ends[trace] = frames[-1].monotonic_end_ms
    except TypeError, ValueError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class _Run:
    duty: FloatArray
    temperature: FloatArray
    fan: FloatArray
    split: int


def _runs(segments: tuple[LearningTrajectorySegment, ...]) -> tuple[_Run, ...]:
    # Admission happens only after the entire request was authenticated.
    # Never bridge a gap with synthetic zero duty or reuse a failed probe as
    # the opening temperature of the next run.
    clean = []
    for segment in segments:
        if not _verified(segment):
            continue
        for eligible, frames in groupby(segment.scored_hold_frames, partial(_eligible, segment=segment)):
            if eligible:
                samples = np.fromiter(
                    (
                        (frame.realized_auger_duty, frame.chamber_temperature_c, frame.mean_actual_fan_duty)
                        for frame in frames
                    ),
                    dtype=(np.float64, 3),
                )
                if len(samples) >= 2:
                    clean.append(samples)
    remaining = sum(map(len, clean)) * 2 // 3
    runs = []
    for samples in clean:
        split = min(remaining, len(samples))
        runs.append(_Run(samples[:, 0], samples[:, 1], samples[:, 2], split))
        remaining -= split
    return tuple(runs)


def _fill_training_matrix(runs: tuple[_Run, ...], decay: float, data: FloatArray, *, pwm: bool) -> None:
    """Project out the unknown entry fire separately in each clean run."""
    offset = 0
    for run in runs:
        duty = run.duty[: run.split]
        above = run.temperature[_MAX_LAG - 1 : run.split] - _AMBIENT
        # Fire just before each delivery, up to an unknown decaying transient.
        fire = np.empty_like(duty)
        fire[0] = 0.0
        transient = decay ** np.arange(len(duty))
        fire[1:] = np.convolve(duty, (1 - decay) * transient)[: len(duty) - 1]
        # Compare all delays on identical endpoints, with known input history.
        block = data[offset : offset + len(duty) - _MAX_LAG]
        offset += len(block)
        block[:, 0] = np.diff(above)
        block[:, 1] = -above[:-1]
        block[:, 2 : 3 + _MAX_LAG] = np.lib.stride_tricks.sliding_window_view(duty, _MAX_LAG + 1)[:, ::-1]
        fire_windows = np.lib.stride_tricks.sliding_window_view(fire, _MAX_LAG + 1)
        block[:, 3 + _MAX_LAG : 4 + 2 * _MAX_LAG] = fire_windows[:, ::-1]
        if pwm:
            # Air cools the chamber *now*, unlike pellets still in transit.
            # Integrate loss by the endpoint trapezoid, before projecting
            # out this run's entry fire. The fan is centered as in CookGrillSim.
            block[:, 1] -= 0.5 * block[:, 0]
            block[:, -1] = block[:, 1] * (run.fan[_MAX_LAG : run.split] - 0.65)
        transient = transient[: len(block)]
        block -= np.outer(transient, (transient @ block) / (transient @ transient))


def _full_speed_fit(
    change: FloatArray, cooling: FloatArray, arrival: FloatArray, fire: FloatArray, decay: float, burn_s: float
) -> tuple[float, float, FloatArray] | None:
    """Refine the split between old fire and new fuel using the exact exponential integral."""
    cool_s = 1_600.0
    refinement = 0
    while True:
        cool = math.exp(-_FRAME / cool_s)
        fire_gain = (cool - decay) / (1 / burn_s - 1 / cool_s)
        heating = fire_gain * fire + ((1 - cool) * cool_s - fire_gain) * arrival
        design = np.column_stack((cooling, heating))
        coefficients, _, rank, _ = np.linalg.lstsq(design, change, rcond=None)
        fraction, heat = coefficients
        if rank != 2 or not 0 < fraction < 1:
            return None
        cool_s = -_FRAME / math.log1p(-fraction)
        if not 250 <= cool_s <= 8_000 or heat <= 0:
            return None
        refinement += 1
        if refinement == 3:
            return cool_s, float(heat), change - design @ coefficients


def _fit(runs: tuple[_Run, ...], rows: int) -> CookProfile | None:
    """Profile lag and burn time using training endpoints only."""
    best_error = math.inf
    lag_errors = [math.inf] * (_MAX_LAG + 1)
    best = None
    pwm = any(np.any(run.fan[: run.split] != 1.0) for run in runs)
    data = np.empty((rows, 2 + 2 * (_MAX_LAG + 1) + int(pwm)))
    change, cooling = data[:, 0], data[:, 1]
    for burn_s in _BURN_GRID_S:
        decay = math.exp(-_FRAME / burn_s)
        _fill_training_matrix(runs, decay, data, pwm=pwm)
        for lag in range(_MAX_LAG + 1):
            arrival = data[:, 2 + lag]
            fire = data[:, 3 + _MAX_LAG + lag]
            fan_loss = 0.0
            if pwm:
                # Integrated burning fuel is known up to the projected entry fire.
                # Rank three is essential: one fixed partial speed cannot identify
                # separate passive and forced convection terms.
                tail = burn_s * (1 - decay)
                heating = tail * fire + (_FRAME - tail) * arrival
                design = np.column_stack((cooling, heating, data[:, -1]))
                coefficients, _, rank, _ = np.linalg.lstsq(design, change, rcond=None)
                fraction, heat, forced = coefficients
                if rank != 3 or fraction <= 0 or not 0 <= forced <= fraction:
                    continue
                cool_s = float(_FRAME / fraction)
                fan_loss = float(forced / fraction)
                if not 250 <= cool_s <= 8_000 or heat <= 0:
                    continue
                residual = change - design @ coefficients
            else:
                fitted = _full_speed_fit(change, cooling, arrival, fire, decay, burn_s)
                if fitted is None:
                    continue
                cool_s, heat, residual = fitted
            error = float(residual @ residual)
            lag_errors[lag] = min(lag_errors[lag], error)
            if error < best_error:
                best_error = error
                best = CookProfile(
                    dead_s=float(lag * _FRAME), burn_s=burn_s, heat_c_s=float(heat), cool_s=cool_s, fan_loss=fan_loss
                )
    if best is not None:
        # Periodic pulses can make different delays indistinguishable. Never
        # resolve such aliases by floating-point noise or the validation set.
        if sum(error <= best_error * 1.01 + 1e-9 for error in lag_errors) > 1:
            return None
        try:
            validate_profile(best)
        except ValueError:
            return None
    return best


@dataclass(frozen=True, slots=True)
class _Scores:
    mae: float
    coast: float

    def beats(self, other: _Scores) -> bool:
        return self.mae < min(0.95 * other.mae, other.mae - 0.02) and self.coast < min(
            0.95 * other.coast, other.coast - 0.05
        )


def validation_decision(
    candidate_mae_c: float | None,
    candidate_coast_mae_c: float | None,
    incumbent_mae_c: float,
    incumbent_coast_mae_c: float,
    baseline_mae_c: float,
    baseline_coast_mae_c: float,
) -> str:
    """Enforce the same promotion and rollback margins at fit and restore."""
    current = _Scores(incumbent_mae_c, incumbent_coast_mae_c)
    baseline = _Scores(baseline_mae_c, baseline_coast_mae_c)
    if candidate_mae_c is not None and candidate_coast_mae_c is not None:
        candidate = _Scores(candidate_mae_c, candidate_coast_mae_c)
        if candidate.mae <= 1.0 and candidate.coast <= 4.0 and candidate.beats(current) and candidate.beats(baseline):
            return "qualified"
    return "rollback" if baseline.beats(current) else "no-improvement"


def _coasts(run: _Run) -> dict[int, int]:
    """Non-overlapping observed cuts, never crossing a training or cook boundary."""
    windows = {}
    for start in range(max(1, run.split), len(run.duty)):
        if run.duty[start - 1] < _MIN_FEED or run.duty[start] != 0:
            continue
        end = start + 1
        while end < min(len(run.duty), start + COAST_HORIZON_S // _FRAME) and run.duty[end] == 0:
            end += 1
        if end - start >= _MIN_COAST_FRAMES:
            windows[start] = end
    return windows


def _score(validation: tuple[tuple[_Run, dict[int, int]], ...], profile: CookProfile | None) -> _Scores:
    total_error = 0.0
    coast_error = 0.0
    frames = windows = 0
    for run, cuts in validation:
        model = (
            CoastController(default_profiles(), ambient_c=_AMBIENT, maximum=1.0)
            if profile is None
            else CoastController.from_profile(profile, maximum=1.0)
        )
        # A Hold-entry anchor may fall anywhere in the first interval. Start
        # with its first physical endpoint, never invent an opening sample.
        model.prime_delivery(float(run.duty[0]), fan=float(run.fan[0]))
        for i in range(1, len(run.duty)):
            measured, fan = float(run.temperature[i - 1]), float(run.fan[i])
            if i in cuts:
                end = cuts[i]
                predicted, forecast = model.predict_cut(measured, end - i, fan=fan)
                coast_error += float(np.mean(np.abs(run.temperature[i:end] - forecast)))
                windows += 1
            else:
                predicted = model.predict_delivery(measured, float(run.duty[i]), fan=fan)
            if i >= run.split:
                total_error += abs(predicted - float(run.temperature[i]))
                frames += 1
    return _Scores(total_error / frames, coast_error / windows)


def fit_hybrid_corpus(
    request: FitRequest,
    segments: tuple[LearningTrajectorySegment, ...],
    incumbent: CookProfile | None,
) -> HybridFitResult:
    """Only a single training winner can face the untouched chronological tail."""
    if (
        request.origin is not CandidateOrigin.PASSIVE_ONLINE
        or request.configuration_digest != HYBRID_CONFIG_DIGEST
        or request.parent_incumbent_digest != hybrid_model_digest(incumbent)
        or request.candidate_generation != request.parent_incumbent_generation + 1
    ):
        return HybridFitResult(None, "request-identity-mismatch")
    if not _matches(request, segments):
        return HybridFitResult(None, "request-segment-mismatch")
    runs = _runs(segments)
    training = sum(run.split for run in runs)
    validation = tuple((run, _coasts(run)) for run in runs if run.split < len(run.duty))
    held_out = sum(max(0, len(run.duty) - max(1, run.split)) for run, _ in validation)
    windows = sum(len(cuts) for _, cuts in validation)
    insufficient = HybridFitResult(None, "insufficient-evidence", training, held_out, windows)
    if held_out < MIN_VALIDATION_FRAMES or windows < MIN_COAST_WINDOWS:
        return insufficient
    usable = tuple(run for run in runs if run.split > _MAX_LAG + 1)
    rows = sum(run.split - _MAX_LAG for run in usable)
    cuts = sum(
        before >= _MIN_FEED and after == 0
        for run in usable
        for before, after in pairwise(run.duty[_MAX_LAG : run.split])
    )
    # Projecting out the entry fire costs one degree of freedom per run.
    if rows - len(usable) < _MIN_TRAINING_ROWS or cuts < 3:
        return insufficient
    candidate = _fit(usable, rows)
    if candidate is None and incumbent is None:
        return replace(insufficient, reason="unidentified-dynamics")
    baseline = _score(validation, None)
    current = baseline if incumbent is None else _score(validation, incumbent)
    challenger = None if candidate is None else _score(validation, candidate)
    mae = challenger.mae if challenger is not None else None
    coast = challenger.coast if challenger is not None else None
    reason = validation_decision(mae, coast, current.mae, current.coast, baseline.mae, baseline.coast)
    return HybridFitResult(
        profile=candidate if reason == "qualified" else None,
        reason=reason,
        training_frames=training,
        validation_frames=held_out,
        coast_windows=windows,
        candidate_mae_c=mae,
        incumbent_mae_c=current.mae,
        candidate_coast_mae_c=coast,
        incumbent_coast_mae_c=current.coast,
        baseline_mae_c=baseline.mae,
        baseline_coast_mae_c=baseline.coast,
    )
