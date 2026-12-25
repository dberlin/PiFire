"""Cook-derived thermal parameters belong to the plant, never to the controller."""

import json
from dataclasses import asdict

import numpy as np
import pytest

from tools.experiments.cook_benchmark import _coast_metrics, _tracking_metrics, main, run_comparison
from tools.experiments.cook_sim import CookProfile


def test_warm_start_and_overrides_are_shared_without_training_mpc_on_the_plant():
    rows = run_comparison(CookProfile(), start_f=173, target_f=225, duration_s=1, overrides={"theta": 75.0})

    assert [row["plant"] for row in rows] == ["GrillSim", "MAKGrillSim", "CookGrillSim"]
    for row in rows:
        assert row["final_temp_f"] == pytest.approx(173.0, abs=3.0)
        assert row["first_crossing_s"] is None
        assert row["settle_s"] is None
        assert row["overshoot_f"] == 0.0
        assert row["tail_mae_f"] == pytest.approx(225.0 - row["final_temp_f"])
        config = row["effective_run"]["controller_config"]
        assert config["theta"] == 75.0
        assert config == rows[0]["effective_run"]["controller_config"]


def test_profile_without_a_fire_stays_settled_at_ambient_until_fuel_arrives():
    profile = CookProfile(ambient_c=50.0, initial_load=0.0, dead_s=100.0)
    rows = run_comparison(profile, start_f=122.0, target_f=122.0, duration_s=41)
    fitted = next(row for row in rows if row["plant"] == "CookGrillSim")
    assert fitted["first_crossing_s"] == 0
    assert fitted["settle_s"] == 0
    assert fitted["tail_mae_f"] == 0.0


def test_prior_observer_only_receives_its_own_installation_and_no_other_plant():
    from tools.experiments.cook_benchmark import _excite
    from tools.experiments.cook_sim import CookGrillSim

    training = _excite(CookGrillSim(CookProfile(dead_s=115), T0=25))
    rows = run_comparison(CookProfile(), duration_s=61, same_grill_history=[(training,)])
    generic, mak, fitted = rows
    assert "previous_cooks" not in generic and "previous_cooks" not in mak
    assert {
        "coast",
        "adaptive_mpc",
        "hybrid_mpc",
        "trimmed_hybrid_mpc",
        "smith_pd",
        "adrc",
        "linear_mpc",
        "neural_mpc",
    } <= fitted["previous_cooks"].keys()
    for result in fitted["previous_cooks"].values():
        assert 0 < result["auger_on_time_s"] < 61
        assert result["first_crossing_s"] is None


def test_hybrid_trials_replay_independently_on_the_same_plant():
    from tools.experiments.cook_benchmark import compare_feedback
    from tools.experiments.cook_sim import CookGrillSim

    plant = CookProfile(initial_load=0.15, dead_s=120)
    priors = [CookProfile(initial_load=0.3)]

    def replay():
        return compare_feedback(
            lambda: CookGrillSim(plant, T0=95), priors, [], target_f=212, duration_s=600, max_duty=0.8
        )

    results = replay()
    assert results == replay()
    assert results["hybrid_mpc"]["auger_on_time_s"] != results["trimmed_hybrid_mpc"]["auger_on_time_s"]


def test_tail_excludes_ramp_and_crossing_counts_the_first_contact_not_the_peak():
    errors = np.array([-70.0, 0.0, 15.0, *([-2.0, 4.0] * 150)])
    metrics = _tracking_metrics(errors, cooling=False)
    assert metrics["first_crossing_s"] == 1
    assert metrics["overshoot_f"] == 15.0
    assert metrics["tail_s"] == 300
    assert metrics["tail_mae_f"] == 3.0


def test_coast_measures_from_last_delivered_second_before_peak_not_later_maintenance():
    errors = np.array([-20.0, -15.0, -10.0, 5.0, 7.0, 6.0, -2.0])
    duties = np.array([1, 1, 0, 0, 0, 0, 1])
    assert _coast_metrics(errors, duties) == {"peak_s": 4, "coast_s": 2, "coast_rise_f": 17.0}
    assert _coast_metrics(errors, np.zeros_like(duties))["coast_s"] is None


def test_cooling_does_not_score_the_hot_start_as_overshoot():
    metrics = _tracking_metrics(np.array([35.0, 5.0, -1.0, -3.0]), cooling=True)
    assert metrics["first_crossing_s"] == 2
    assert metrics["overshoot_f"] == 3.0


def test_profile_cli_counts_delivered_fuel_including_partial_last_frame(tmp_path, capsys):
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(asdict(CookProfile())), encoding="utf-8")
    main([str(path), "--target-f", "425", "--duration-s", "41"])

    rows = json.loads(capsys.readouterr().out)
    assert {row["plant"] for row in rows} == {"GrillSim", "MAKGrillSim", "CookGrillSim"}
    for row in rows:
        # Two complete 20 s frames and a partial one. Binary on-time is not
        # the controller's fractional demand integrated over those 41 seconds.
        delivered = row["auger_on_time_s"]
        assert 0 < delivered < 41
        assert delivered % 2 == 1
        assert row["mean_duty"] == pytest.approx(delivered / 41)
        assert row["effective_run"]["overrides"]["controller"] == {}
