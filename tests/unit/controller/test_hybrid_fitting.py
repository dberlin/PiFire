from __future__ import annotations

from dataclasses import replace

import pytest

from common.learning_trajectory import LearningTrajectorySegment, TrajectoryBreakReason
from common.persistence.learning_trajectory import trajectory_frame_prefix_digest
from controller.hybrid_control import CookProfile
from controller.model_learning.contracts import CandidateOrigin, FitRequest
from controller.model_learning.hybrid_fitting import (
    HYBRID_CONFIG_DIGEST,
    fit_hybrid_corpus,
    hybrid_model_digest,
    validate_profile,
    validation_decision,
)
from tests.unit.common._learning_trajectory_contract_fixtures import _corpus_identity, _digest, _slice
from tests.unit.controller._hybrid_corpus import _COLD, _FRAME, _PLANT, _cook


def _request(*segments: LearningTrajectorySegment, incumbent: CookProfile | None = None) -> FitRequest:
    slices = tuple(
        _slice(
            segment.segment_id,
            through_ordinal=len(segment.pre_roll_frames) + len(segment.scored_hold_frames) - 1,
            pre_roll_count=len(segment.pre_roll_frames),
            scored_count=len(segment.scored_hold_frames),
            prefix_digest=trajectory_frame_prefix_digest((*segment.pre_roll_frames, *segment.scored_hold_frames)),
            segment_content_digest=segment.content_digest,
        )
        for segment in segments
    )
    return FitRequest(
        request_id="hybrid-fit",
        origin=CandidateOrigin.PASSIVE_ONLINE,
        fit_corpus=_corpus_identity(slices=slices, fit_partition_digest=segments[0].fit_partition_digest),
        configuration_digest=HYBRID_CONFIG_DIGEST,
        parent_incumbent_digest=hybrid_model_digest(incumbent),
        parent_incumbent_generation=4,
        candidate_generation=5,
    )


@pytest.mark.parametrize("noisy", [False, True])
def test_passive_fit_identifies_actual_delayed_heat_and_beats_the_cold_bank(noisy: bool) -> None:
    segment = replace(_cook(noisy=noisy), terminal_break_reason=TrajectoryBreakReason.LEFT_HOLD)
    result = fit_hybrid_corpus(_request(segment), (segment,), None)
    assert result.reason == "qualified"
    assert result.profile is not None
    validate_profile(result.profile)
    assert result.profile.dead_s == _PLANT.dead_s
    assert result.profile.burn_s == pytest.approx(_PLANT.burn_s, rel=0.15)
    assert result.profile.heat_c_s == pytest.approx(_PLANT.heat_c_s, rel=0.08)
    assert result.profile.cool_s == pytest.approx(_PLANT.cool_s, rel=0.08)
    assert result.coast_windows == 4
    assert result.training_frames == 120
    assert result.validation_frames == 60
    assert result.candidate_mae_c is not None and result.incumbent_mae_c is not None
    assert result.candidate_coast_mae_c is not None and result.incumbent_coast_mae_c is not None
    assert result.candidate_mae_c < result.incumbent_mae_c
    assert result.candidate_coast_mae_c < result.incumbent_coast_mae_c


def test_measured_variable_airflow_transfers_from_mpc_to_hybrid_without_using_future_fan_commands() -> None:
    plant = replace(_PLANT, fan_loss=0.65)
    speeds = (0.4, 0.75, 1.0, 0.55, 0.9)
    earlier = _cook("earlier", controller="mpc", frames=120, plant=plant, fan_duties=speeds)
    later = _cook("later", controller="adaptive_hybrid", frames=60, plant=plant, fan_duties=speeds[::-1])
    result = fit_hybrid_corpus(_request(earlier, later), (earlier, later), None)
    assert result.profile is not None, result
    assert result.profile.fan_loss == pytest.approx(plant.fan_loss, abs=0.05)
    assert result.profile.cool_s == pytest.approx(plant.cool_s, rel=0.04)
    assert result.profile.dead_s == plant.dead_s
    assert (result.training_frames, result.validation_frames) == (120, 59)
    assert result.candidate_coast_mae_c is not None and result.incumbent_coast_mae_c is not None
    assert result.candidate_coast_mae_c < result.incumbent_coast_mae_c


def test_constant_partial_pwm_cannot_identify_fan_loss() -> None:
    segment = _cook(controller="mpc", fan_duties=(0.6,))
    result = fit_hybrid_corpus(_request(segment), (segment,), None)
    assert result.reason == "unidentified-dynamics"
    assert result.profile is None


def test_mixed_physical_sources_fit_one_model_and_hold_out_the_latest_coasts() -> None:
    segments = tuple(
        _cook(str(index), controller=source, frames=60, generation=index + 8, hybrid_generation=index)
        for index, source in enumerate(("pid", "mpc", "pid_sp", "adaptive_hybrid"))
    )
    result = fit_hybrid_corpus(_request(*segments), segments, None)
    assert result.profile is not None and result.profile.dead_s == _PLANT.dead_s
    assert result.training_frames == 160
    assert result.validation_frames == 79
    assert result.coast_windows >= 2


@pytest.mark.parametrize(
    "key,value",
    [
        ("hybrid_readback", None),
        ("hybrid_readback", False),
        ("hybrid_readback", 1),
        ("physical_evidence_version", None),
        ("physical_evidence_version", True),
        ("physical_evidence_version", 2),
        ("hybrid_generation", None),
        ("hybrid_generation", False),
        ("hybrid_generation", -1),
        ("controller", "unknown"),
    ],
)
def test_unverified_cook_is_not_training_or_validation_evidence(key: str, value: object) -> None:
    training = _cook("training", frames=120, controller="pid")
    foreign = _cook("foreign", plant=_COLD, controller="mpc")
    provenance: dict[str, object] = dict(foreign.configuration_provenance)
    if value is None:
        del provenance[key]
    else:
        provenance[key] = value
    foreign = replace(foreign, configuration_provenance=provenance)
    validation = _cook("validation", frames=60, controller="pid_sp")
    segments = (training, foreign, validation)
    result = fit_hybrid_corpus(_request(*segments), segments, None)
    assert result.profile is not None and result.profile.dead_s == _PLANT.dead_s
    assert (result.training_frames, result.validation_frames) == (120, 59)
    assert fit_hybrid_corpus(_request(foreign), (foreign,), None).profile is None


def test_later_cook_is_held_out_and_a_better_incumbent_cannot_be_replaced() -> None:
    training = _cook(frames=120)
    later = _cook("later", frames=60)
    noisy = _cook("later", frames=60, noisy=True)
    original = fit_hybrid_corpus(_request(training, later), (training, later), None)
    perturbed = fit_hybrid_corpus(_request(training, noisy), (training, noisy), None)
    assert original.profile is not None and original.profile == perturbed.profile
    assert original.candidate_mae_c != perturbed.candidate_mae_c
    result = fit_hybrid_corpus(_request(training, later, incumbent=_PLANT), (training, later), _PLANT)
    assert result.profile is None
    assert result.reason != "rollback"
    assert result.incumbent_mae_c is not None and result.incumbent_mae_c < 0.1


def test_changed_plant_rejects_training_winner_and_rolls_back_degraded_profile() -> None:
    segments = (_cook(frames=120), _cook("later", frames=60, plant=_COLD))
    rejected = fit_hybrid_corpus(_request(*segments), segments, None)
    assert rejected.profile is None
    assert rejected.candidate_coast_mae_c is not None and rejected.incumbent_coast_mae_c is not None
    assert rejected.candidate_coast_mae_c > rejected.incumbent_coast_mae_c
    rollback = fit_hybrid_corpus(_request(*segments, incumbent=_PLANT), segments, _PLANT)
    assert rollback.profile is None and rollback.reason == "rollback"
    assert rollback.baseline_mae_c is not None and rollback.incumbent_mae_c is not None
    assert rollback.baseline_mae_c < rollback.incumbent_mae_c


@pytest.mark.parametrize("count, steady_after", [(30, None), (180, 0), (180, 135)])
def test_short_unexcited_or_only_one_held_out_cut_never_qualifies(count: int, steady_after: int | None) -> None:
    segment = _cook(frames=count, steady_after=steady_after)
    result = fit_hybrid_corpus(_request(segment), (segment,), None)
    assert result.profile is None
    assert result.reason != "rollback"


def test_same_physical_interval_under_another_segment_id_is_not_a_holdout() -> None:
    training = _cook(frames=120)
    replay = replace(training, segment_id="replayed")
    result = fit_hybrid_corpus(_request(training, replay), (training, replay), None)
    assert result.profile is None and result.reason == "request-segment-mismatch"


@pytest.mark.parametrize("scored_start", [0, 119, 120])
def test_changed_trajectory_id_cannot_hide_overlap_but_repeated_preroll_is_valid(scored_start: int) -> None:
    training = _cook(frames=120)
    full = _cook()
    frames = full.scored_hold_frames
    first = frames[scored_start]
    assert full.hold_entry is not None
    later = replace(
        full,
        segment_id="rolled",
        trajectory_session_id="new-trajectory",
        trace_session_ids=("another-trace", *training.trace_session_ids),
        pre_roll_frames=frames[:scored_start],
        scored_hold_frames=frames[scored_start:],
        hold_entry=replace(
            full.hold_entry,
            monotonic_ms=first.monotonic_start_ms,
            wall_ms=first.wall_start_ms,
            chamber_temperature_c=frames[scored_start - 1].chamber_temperature_c if scored_start else 115.0,
        ),
    )
    result = fit_hybrid_corpus(_request(training, later), (training, later), None)
    if scored_start < len(training.scored_hold_frames):
        assert result.reason == "request-segment-mismatch" and result.profile is None
    else:
        assert result.training_frames == 120 and result.profile is not None


def test_first_delivery_of_a_held_out_run_remains_in_the_fuel_pipeline() -> None:
    training = _cook(frames=120)
    later = _cook("later", frames=60)
    first, *rest = later.scored_hold_frames
    heavier = replace(
        first,
        delivered_auger_on_seconds=0.6 * _FRAME,
        realized_auger_duty=0.6,
        normalized_combustion_load=1.0,
    )
    changed = replace(later, scored_hold_frames=(heavier, *rest))
    measured = fit_hybrid_corpus(_request(training, later), (training, later), None)
    extra = fit_hybrid_corpus(_request(training, changed), (training, changed), None)
    assert measured.candidate_mae_c is not None and extra.candidate_mae_c is not None
    assert extra.candidate_mae_c > measured.candidate_mae_c
    assert extra.candidate_coast_mae_c != measured.candidate_coast_mae_c


def test_only_training_excitation_can_identify_a_model() -> None:
    later = _cook("later", frames=60)
    steady = _cook(frames=120, steady_after=0)
    assert fit_hybrid_corpus(_request(steady, later), (steady, later), None).profile is None
    unresponsive = _cook(frames=120)
    frozen = tuple(replace(frame, chamber_temperature_c=110.0) for frame in unresponsive.scored_hold_frames)
    unresponsive = replace(unresponsive, scored_hold_frames=frozen)
    result = fit_hybrid_corpus(_request(unresponsive, later), (unresponsive, later), None)
    assert result.profile is None and result.reason == "unidentified-dynamics"


def test_periodic_inputs_cannot_identify_a_delay_alias_even_with_low_prediction_error() -> None:
    # One pulse every 300 seconds: delay 0 and delay 300 explain the same
    # observations after initial fire is removed. More cycles don't help.
    segment = _cook(plant=replace(_PLANT, dead_s=0), pulse_duties=(0.4,))
    result = fit_hybrid_corpus(_request(segment), (segment,), None)
    assert result.profile is None and result.reason == "unidentified-dynamics"


def test_unphysical_heat_gain_is_not_clipped_into_a_learned_profile() -> None:
    segment = _cook(plant=replace(_PLANT, heat_c_s=2.5, cool_s=400))
    result = fit_hybrid_corpus(_request(segment), (segment,), None)
    assert result.profile is None and result.reason == "unidentified-dynamics"


def test_overall_and_coast_both_have_to_improve_materially() -> None:
    assert validation_decision(0.2, 0.9, 0.3, 0.8, 0.4, 1.0) == "no-improvement"
    assert validation_decision(0.4, 0.2, 0.3, 0.8, 0.4, 1.0) == "no-improvement"
    assert validation_decision(0.29, 0.75, 0.3, 0.8, 0.4, 1.0) == "no-improvement"
    assert validation_decision(None, None, 0.3, 0.9, 0.2, 0.7) == "rollback"


def test_stale_or_tampered_identity_cannot_authorize_a_good_fit() -> None:
    segment = _cook()
    request = _request(segment)
    altered = replace(request.fit_corpus.slices[0], prefix_digest=_digest("wrong-prefix"))
    for invalid in (
        replace(request, candidate_generation=6),
        replace(request, configuration_digest=_digest("other-policy")),
        replace(request, parent_incumbent_digest=hybrid_model_digest(_PLANT)),
        replace(request, origin=CandidateOrigin.OPERATOR_CALIBRATION),
        replace(request, fit_corpus=_corpus_identity(slices=(altered,))),
    ):
        assert fit_hybrid_corpus(invalid, (segment,), None).profile is None
    assert fit_hybrid_corpus(request, (segment, segment), None).profile is None
    assert fit_hybrid_corpus(request, (), None).profile is None
    object.__setattr__(segment, "cook_id", "other-cook")
    assert fit_hybrid_corpus(request, (segment,), None).profile is None


@pytest.mark.parametrize("defect", ["controller", "audit", "open"])
def test_unverified_provenance_cannot_qualify(defect: str) -> None:
    segment = _cook()
    if defect == "controller":
        segment = replace(segment, configuration_provenance={"controller": "pid_sp"})
    elif defect == "open":
        segment = replace(segment, state="open", terminal_break_reason=None)
    else:
        object.__setattr__(segment, "generation_audit_ranges", ())
    assert fit_hybrid_corpus(_request(segment), (segment,), None).profile is None


@pytest.mark.parametrize("defect", ["fan", "calibration", "stale", "ambient"])
def test_ineligible_delivery_is_omitted_without_poisoning_later_evidence(defect: str) -> None:
    segment = _cook()
    frames = list(segment.scored_hold_frames)
    frame = frames[60]
    if defect == "fan":
        frame = replace(frame, mean_actual_fan_duty=0.5, fan_duty_integral_seconds=_FRAME / 2)
    elif defect == "stale":
        frame = replace(
            frame,
            temperature_sample_monotonic_ms=frame.monotonic_start_ms,
            temperature_sample_age_ms=20_000,
            temperature_sample_clock_skew_ms=-20_000,
        )
    elif defect == "calibration":
        frame = replace(frame, calibration_origin=True)
    else:
        frame = replace(frame, ambient_temperature_c=24.0)
    # Also make that sample unusable as the anchor of the next clean run.
    frames[60] = replace(frame, chamber_temperature_c=450)
    segment = replace(segment, scored_hold_frames=tuple(frames))
    result = fit_hybrid_corpus(_request(segment), (segment,), None)
    assert result.training_frames == 119 and result.validation_frames == 60
    assert result.profile is not None and result.profile.dead_s == _PLANT.dead_s


def test_unconfirmed_readback_cuts_only_hybrid_scoring_and_cannot_anchor_a_coast() -> None:
    segment = _cook(controller="mpc")
    frames = list(segment.scored_hold_frames)
    frames[60] = replace(frames[60], independent_readback=False, chamber_temperature_c=450.0)
    segment = replace(segment, scored_hold_frames=tuple(frames))
    result = fit_hybrid_corpus(_request(segment), (segment,), None)
    assert result.training_frames == 119 and result.validation_frames == 60
    assert result.profile is not None and result.profile.dead_s == _PLANT.dead_s


def test_a_single_clean_frame_between_interruptions_is_not_a_transient() -> None:
    segment = _cook()
    isolated = tuple(
        replace(frame, calibration_origin=bool(frame.sequence % 2)) for frame in segment.scored_hold_frames
    )
    segment = replace(segment, scored_hold_frames=isolated)
    result = fit_hybrid_corpus(_request(segment), (segment,), None)
    assert result.profile is None and result.reason == "insufficient-evidence"


@pytest.mark.parametrize(
    "profile",
    [
        CookProfile(dead_s=12.5),
        CookProfile(dead_s=320),
        CookProfile(ambient_c=30),
        CookProfile(fan_loss=True),
        CookProfile(initial_load=0.5),
        CookProfile(burn_s=900),
        CookProfile(heat_c_s=1e6),
        CookProfile(cool_s=1),
        CookProfile(heat_c_s=True),
    ],
)
def test_only_bounded_transfer_profiles_can_be_restored(profile: CookProfile) -> None:
    with pytest.raises(ValueError):
        validate_profile(profile)
