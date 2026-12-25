"""Only physical inputs and time-aligned chamber samples belong in plant fits."""

import json
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pytest

from tools.experiments.cook_inputs import load_cook
from tools.experiments.cook_sim import main

FIXTURES = Path(__file__).parents[2] / "fixtures" / "real_cook_learning" / "cookfiles"


def _cook(tmp_path, **members):
    path = tmp_path / "sample.pifire"
    with ZipFile(path, "w") as archive:
        for name, data in members.items():
            archive.writestr(f"{name}.json", json.dumps(data))
        archive.writestr("../private.txt", "not an input")
    return path


def _live():
    records = []
    for i in range(2):
        start = 90000 + i * 20000
        wall = 10000 + i * 20000
        for left, right, fan in [(0, 5000, 100), (5000, 20000, 40)]:
            records.append(
                {
                    "event_kind": "applied_output",
                    "payload": {
                        "interval_start_ms": start + left,
                        "interval_end_ms": start + right,
                        "actual_fan_duty": fan if not i else None,
                        "realized_auger_duty": 0.25,
                        "sample_complete": True,
                        "output_source": "controller",
                    },
                }
            )
        records.append(
            {
                "event_kind": "actuation_frame",
                "payload": {
                    "frame_start_ms": start,
                    "frame_end_ms": start + 20000,
                    "wall_start_ms": wall,
                    "wall_end_ms": wall + 20000,
                    "frame_seconds": 20,
                    "delivered_on_seconds": 5,
                    "scheduled_on_seconds": 12,
                    "requested_fan_duty": 80,
                    "applied_fan_duty": 80,
                    "inhibit_reason": "none",
                    "skipped": False,
                    "stale_command": False,
                },
            }
        )
    for record in records:
        record.update(cook_id="cook", session_id="a")
    return {
        "metadata": {"units": "F"},
        "events": [
            {"mode": "Startup", "starttime": 1000, "endtime": 8000},
            {"mode": "Hold", "starttime": 8000, "endtime": 51000},
        ],
        "raw_data": [
            {"T": t, "P": {"PitProbe": temp}, "FD": 100, "PSP": setpoint}
            for t, temp, setpoint in [
                (1100, None, 0),
                (1200, 50, 0),
                (2000, 68, 0),
                (9500, 86, 212),
                (10001, 104, 212),
                (30000, 122, 392),
                (50000, 140, 392),
            ]
        ],
        "learning_diagnostics": {"cook_id": "cook", "control_trace": {"records": records}},
    }


def test_live_uses_causal_start_and_weighted_physical_output_not_latched_commands(tmp_path):
    (trace,) = load_cook(_cook(tmp_path, **_live()))
    assert (trace.source, trace.cook_id) == ("sample.pifire", "cook")
    assert trace.startup_c == pytest.approx(10)
    np.testing.assert_allclose(trace.t_s, [0, 20, 40])
    np.testing.assert_allclose(trace.temp_c, [30, 50, 60])
    np.testing.assert_allclose(trace.target_c, [100, 200])
    np.testing.assert_allclose(trace.auger_s, [5, 5])
    np.testing.assert_allclose(trace.fan, [0.55, np.nan])
    assert not (tmp_path.parent / "private.txt").exists()


@pytest.mark.parametrize("loss", ["incomplete", "missing", "foreign", "mismatch", "outside_hold", "reset", "overlap"])
def test_invalid_live_interval_does_not_lend_startup_to_later_stretch(tmp_path, loss):
    data = _live()
    records = data["learning_diagnostics"]["control_trace"]["records"]
    if loss == "incomplete":
        records[0]["payload"]["sample_complete"] = False
    elif loss == "overlap":
        records.append({**records[0], "payload": {**records[0]["payload"], "interval_start_ms": 92000}})
    elif loss == "missing":
        del records[0]
    elif loss == "foreign":
        records[2]["cook_id"] = "another"
    elif loss == "mismatch":
        records[2]["payload"]["delivered_on_seconds"] = 12
    elif loss == "outside_hold":
        data["events"][1]["starttime"] = 20000
    else:
        records[2]["payload"]["reset_reason"] = "safety"
    data["metadata"]["units"] = "C"
    (trace,) = load_cook(_cook(tmp_path, **data))
    assert trace.startup_c is None
    assert trace.duration_s == 20
    np.testing.assert_allclose(trace.temp_c, [122, 140])
    np.testing.assert_allclose(trace.target_c, [392])


@pytest.mark.parametrize("invalid", [None, True, "unavailable", float("nan"), 1e10])
def test_missing_boundary_measurement_is_not_interpolated(tmp_path, invalid):
    data = _live()
    data["raw_data"][-2]["P"]["PitProbe"] = invalid
    assert load_cook(_cook(tmp_path, **data)) == ()


def test_fixture_breaks_on_incomplete_delivery_session_change_and_clock_gap(tmp_path):
    frames = [
        {
            "frame_start_ms": start,
            "frame_end_ms": start + 20000,
            "frame_seconds": 20,
            "delivered_on_seconds": i,
            "sample_complete": i != 1,
            "output_source": "controller",
            "session_id": "a" if i < 3 else "b",
            "cook_id": "sanitized",
            "setpoint_c": 0 if i == 2 else 150,
            "actual_fan_duty": 0.7,
            "source_outcome": {"kind": "accepted"},
        }
        for i, start in enumerate([1000, 21000, 41000, 61000, 101000])
    ]
    frames.append(
        {
            **frames[-1],
            "frame_start_ms": 121000,
            "frame_end_ms": 141000,
            "boundary_reason": {"kind": "inhibit", "reason": "safety"},
        }
    )
    samples = [{"timestamp_ms": i * 20000 + 1000, "chamber_temperature_c": i + 50} for i in range(8)]
    traces = load_cook(
        _cook(
            tmp_path,
            metadata={"units": "C", "cook_id": "sanitized", "replay_kind": "exact-evidence"},
            frames=frames,
            chamber_samples=samples,
        )
    )
    assert [t.auger_s.tolist() for t in traces] == [[0], [2], [3], [4]]
    assert [t.temp_c.tolist() for t in traces] == [[50, 51], [52, 53], [53, 54], [55, 56]]
    assert np.isnan(traces[1].target_c[0])
    assert all(t.fan[0] == 0.7 and t.startup_c is None and t.cook_id == "sanitized" for t in traces)


def test_renamed_exports_with_new_ids_cannot_validate_their_own_fit(tmp_path, monkeypatch, capsys):
    data = _live()
    data["metadata"].update(starttime=1000, endtime=51000)
    archive = _cook(tmp_path, **data)
    copy = tmp_path / "copy"
    copy.mkdir()
    data["learning_diagnostics"]["cook_id"] = "renamed"
    for record in data["learning_diagnostics"]["control_trace"]["records"]:
        record["cook_id"] = "renamed"
    alias = _cook(copy, **data)
    monkeypatch.setattr("sys.argv", ["cook_sim", "--train", str(archive), "--validate", str(alias), "--same-grill"])
    with pytest.raises(SystemExit):
        main()
    assert "overlap" in capsys.readouterr().err


def test_sanitized_chamber_only_cooks_do_not_create_delivery():
    for name in ("2026-08-22--1636", "2026-09-20--1720"):
        assert load_cook(FIXTURES / f"{name}.pifire") == ()


def test_sanitized_physical_ramp_survives_missing_learning_outcomes():
    (trace,) = load_cook(FIXTURES / "2026-09-06--2005.pifire")
    assert trace.duration_s == 58 * 20
    assert trace.temp_c[0] == pytest.approx((186.6 - 32) / 1.8)
    assert np.all(trace.fan == 1.0)
    (trace,) = load_cook(FIXTURES / "2026-08-28--1931.pifire")
    assert trace.duration_s == 408 * 20
    assert np.isnan(trace.fan).all()
    assert trace.temp_c[0] == pytest.approx((103.8 - 32) / 1.8)
    assert trace.target_c[-1] > trace.target_c[0]
