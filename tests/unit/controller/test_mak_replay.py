"""A recent MAK fit must not borrow another grill, future heat, or invented fan duty."""

import json
import sqlite3
from dataclasses import replace
from zipfile import ZipFile

import numpy as np
import pytest

from tools.experiments.cook_inputs import CookTrace, _check_corpus
from tools.experiments.mak_baseline import _average, _folds
from tools.experiments.mak_replay import MakCalibration, _replay, _score, fit_mak


def _trace():
    return CookTrace(
        source="test.pifire",
        t_s=np.arange(0, 221, 20, dtype=float),
        temp_c=np.full(12, 40.0),
        auger_s=np.r_[np.full(5, 18.0), np.zeros(6)],
        fan=np.linspace(1, 0.4, 11),
        target_c=np.full(11, 110.0),
        startup_c=15.0,
        cook_id="same",
    )


@pytest.mark.parametrize("changed", ["cook_id", "segment_id", "content_digest", "fit_partition_digest", "missing"])
def test_matching_configuration_or_same_directory_does_not_prove_membership(tmp_path, changed):
    corpus = tmp_path / "corpus.db"
    with sqlite3.connect(corpus) as db:
        db.execute(
            "CREATE TABLE learning_trajectory_segment(segment_id, content_digest, fit_partition_digest, header_json)"
        )
        header = json.dumps({"cook_id": "same", "trace_session_ids": ["trusted"]})
        db.execute("INSERT INTO learning_trajectory_segment VALUES(?, ?, ?, ?)", ("s", "d", "p", header))
    db.close()
    segment = {"segment_id": "s", "content_digest": "d", "fit_partition_digest": "p", "cook_id": "same"}
    path = tmp_path / "test.pifire"

    def archive(segments, session="trusted"):
        trace = {"records": [{"cook_id": "same", "session_id": session}]}
        payload = {"cook_id": "same", "trajectory_segments": segments, "control_trace": trace}
        with ZipFile(path, "w") as out:
            out.writestr("learning_diagnostics.json", json.dumps(payload))

    archive([segment])
    _check_corpus(corpus, [path])
    archive([segment], session="unrelated")
    with pytest.raises(ValueError, match="trace session"):
        _check_corpus(corpus, [path])
    archive([] if changed == "missing" else [segment, {**segment, changed: "other"}])
    with pytest.raises(ValueError, match="corpus"):
        _check_corpus(corpus, [path])


def test_calibrated_heat_arrives_after_transit_even_when_delivery_has_stopped():
    trace = _trace()
    profile = MakCalibration(100, 1500.0, 450.0, 80.0, 0.0, 20.0)
    fired = _replay(profile, trace, seed=1)
    unfired = _replay(profile, replace(trace, auger_s=np.zeros(11)), seed=1)
    assert fired[:5] == pytest.approx(unfired[:5])
    assert fired[-1] > unfired[-1] + 5
    later = replace(trace, temp_c=np.r_[40.0, np.full(11, 100.0)], target_c=np.full(11, 300.0))
    assert _replay(profile, later, seed=1) == pytest.approx(fired)


def test_restart_uses_only_initial_temperature_not_the_first_command():
    trace = replace(_trace(), startup_c=None, temp_c=np.full(12, 105.0))
    profile = MakCalibration(60, 1500.0, 450.0, 80.0, 0.85, 20.0)
    a = profile.plant(trace, seed=1)
    b = profile.plant(replace(trace, fan=np.ones(11), auger_s=np.zeros(11)), seed=1)
    assert list(a.transit) == list(b.transit)
    assert 0 < a.transit[0] < profile.startup_duty
    assert a.fuel == b.fuel > 0
    fuel = a.fuel
    a.step(a.transit[0], 0.65)
    assert a.fuel == pytest.approx(fuel)


def test_baseline_keeps_disjoint_archives_of_one_cook_in_same_fold_and_counts_misses():
    cold = replace(_trace(), cook_id="a", cook_window_ms=(0, 100))
    hold = replace(_trace(), cook_id="b", cook_window_ms=(110, 220))
    hot = replace(_trace(), cook_id="b", cook_window_ms=(230, 320))
    (fold,) = _folds([hot, cold, hold])
    assert fold == ([cold], [hot, hold])
    with pytest.raises(ValueError, match="earlier"):
        list(_folds([cold, replace(hold, cook_window_ms=(80, 115))]))
    assert _average([{"arrival": 0}, {"arrival": None}], "arrival") is None


def test_long_hold_cannot_mask_short_ramp_or_steal_its_first_endpoint():
    trace = replace(_trace(), target_c=np.r_[np.full(9, 110.0), 250.0, 250.0])
    hold, ramp = _score(np.r_[np.full(9, 40.0), 35.0, 30.0], trace)["phases"]
    assert hold["rmse_f"] == 0
    assert ramp["start_s"] == 180
    assert ramp["rmse_f"] == pytest.approx(np.sqrt((9**2 + 18**2) / 2))
    assert ramp["final_error_f"] == -18


def test_missing_airflow_or_flat_fuel_cannot_identify_the_mak():
    with pytest.raises(ValueError, match="fan"):
        fit_mak([replace(_trace(), fan=np.full(11, np.nan))])
    with pytest.raises(ValueError, match="excitation"):
        fit_mak([replace(_trace(), auger_s=np.zeros(11))])
