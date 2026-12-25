"""End-to-end work-cycle tests against a REAL (hermetic, temp-file) SQLite DB.

These re-run a subset of the golden-master characterization scenarios
(tests/characterization/test_modes_golden.py) with the control-loop state
living in a real on-disk SQLite database via `SqliteStore`, instead of the
hermetic `InMemoryStore`. Everything else stays a fake: grill/probes/distance
devices, the notifier (`FakeNotifier`), and the clock (`ManualClock`). Only the
STORE is real, so these exercise common.common's live SQLite-backed funcs
(queued control deltas, metrics replace-last, the display queue).

WHY THESE PROVE PARITY: each scenario asserts the exact same outcomes the
InMemoryStore golden test asserts for the same inputs. If a scenario passes
under InMemoryStore but diverges here, the InMemoryStore fake has drifted from
real SQLite-backed semantics -- fix the fake, not the test.

ONE UNAVOIDABLE SERIALIZATION DIFFERENCE: the display queue round-trips through
JSON in the real SQLite-backed queue (common/sqlite_queue.py), so a command
pushed as the tuple ('text', 'ERROR') reads back as the list ['text', 'ERROR'].
That is real production behavior (JSON has no tuple type), not a bug, so the
display-command assertions here use list form. All other observable state
(grill calls, notifications, final control mode/flags, metrics) is
store-independent or JSON-clean and matches the golden values exactly.

SETTINGS ARE SQLITE-BACKED HERE TOO: scenario fixtures are persisted
directly because their fractional durations intentionally bypass the public
write validator, while `SqliteStore.read_settings()` still exercises the same
`common.persistence.runtime` read path as production.

Each test gets its own temp-file SQLite DB (via the `store` fixture), so tests
are fully isolated and hermetic -- no shared server, no residue to restore.
"""

import pytest

from common.persistence import runtime as runtime_persistence
from tests.characterization.fixtures import base_control, base_pellet_db, base_settings
from tests.characterization.harness import run_mode
from tests.fakes.grill import FakeGrillPlatform
from tests.fakes.probes import FakeProbes
from tests.fakes.runner import FakeControllerRunner


@pytest.fixture
def store(tmp_path):
    from common import datastore

    datastore._reset_for_tests(str(tmp_path / "t.db"))
    datastore.init()
    from controller.runtime.store import SqliteStore

    yield SqliteStore()
    datastore._reset_for_tests(None)


def run_sqlite_scenario(
    monkeypatch, store, mode, *, settings, control_data, pellet_db, probes, grill=None, probe_cap=None, runner=None
):
    """Seed a real (temp-DB) SqliteStore, run one work cycle against it.

    Returns the same `CaptureResult` shape as the InMemoryStore harness, so
    scenario assertions are identical to the golden tests (modulo the display
    queue's JSON tuple->list round-trip -- see module docstring)."""

    runtime_persistence.write_settings_store(settings)

    store.system_commands().flush()
    store.system_output().flush()
    store.display_commands().flush()
    store.flush_metrics()
    store.write_control_snapshot(control_data, origin="test-e2e")
    store.write_pellet_db(pellet_db)

    return run_mode(
        mode,
        settings=settings,
        control_data=control_data,
        pellet_db=pellet_db,
        probes=probes,
        grill=grill,
        probe_cap=probe_cap,
        runner=runner,
        store=store,
    )


@pytest.mark.parametrize("old,new,expected", [(550, 650, "Hold"), (650, 550, "Error")])
def test_hold_uses_edited_limit_on_next_tick(monkeypatch, store, old, new, expected):
    settings = runtime_persistence.read_settings()
    settings["safety"]["maxtemp"] = old

    class EditingProbes(FakeProbes):
        def read_probes(self, **kwargs):
            sample = super().read_probes(**kwargs)
            if len(self.read_calls) == 3:  # first in-loop reading
                edited = runtime_persistence.read_settings()
                edited["safety"]["maxtemp"] = new
                runtime_persistence.write_settings(edited)
            return sample

    runner = FakeControllerRunner()
    result = run_sqlite_scenario(
        monkeypatch,
        store,
        "Hold",
        settings=settings,
        control_data=base_control(mode="Hold"),
        pellet_db=base_pellet_db(),
        probes=EditingProbes().script([200, 200, 200, 560]),
        probe_cap=4,
        runner=runner,
    )
    assert result.final_control["mode"] == expected
    assert runner.submitted_temps == ([200, 560] if expected == "Hold" else [200])
    assert result.final_control["settings_update"] is False


def test_e2e_smoke_over_maxtemp_triggers_error_and_notifies(monkeypatch, store):
    settings = base_settings()
    settings["safety"]["maxtemp"] = 500
    probes = FakeProbes().script([550, 550, 550])
    control_data = base_control(mode="Smoke")
    result = run_sqlite_scenario(
        monkeypatch,
        store,
        "Smoke",
        settings=settings,
        control_data=control_data,
        pellet_db=base_pellet_db(),
        probes=probes,
    )
    assert result.final_control["mode"] == "Error"
    assert "Grill_Error_01" in result.notifications
    # display queue round-trips through JSON in the real store -> list, not tuple.
    assert ["text", "ERROR"] in result.display_commands


def test_e2e_smoke_flameout_with_retries_triggers_reignite(monkeypatch, store):
    settings = base_settings()
    control_data = base_control(mode="Smoke")
    control_data["safety"]["startuptemp"] = 150
    control_data["safety"]["afterstarttemp"] = 100
    control_data["safety"]["reigniteretries"] = 2
    probes = FakeProbes().script([100, 100, 100])
    result = run_sqlite_scenario(
        monkeypatch,
        store,
        "Smoke",
        settings=settings,
        control_data=control_data,
        pellet_db=base_pellet_db(),
        probes=probes,
    )
    assert result.final_control["mode"] == "Reignite"
    assert result.final_control["safety"]["reigniteretries"] == 1  # decremented
    assert result.final_control["safety"]["reignitelaststate"] == "Smoke"
    assert "Grill_Error_03" in result.notifications
    assert ["text", "Re-Ignite"] in result.display_commands


def test_e2e_smoke_flameout_without_retries_triggers_error(monkeypatch, store):
    settings = base_settings()
    control_data = base_control(mode="Smoke")
    control_data["safety"]["startuptemp"] = 150
    control_data["safety"]["afterstarttemp"] = 100
    control_data["safety"]["reigniteretries"] = 0
    probes = FakeProbes().script([100, 100, 100])
    result = run_sqlite_scenario(
        monkeypatch,
        store,
        "Smoke",
        settings=settings,
        control_data=control_data,
        pellet_db=base_pellet_db(),
        probes=probes,
    )
    assert result.final_control["mode"] == "Error"
    assert result.final_control["safety"]["reigniteretries"] == 0
    assert "Grill_Error_02" in result.notifications
    assert ["text", "ERROR"] in result.display_commands


def test_e2e_hold_pwm_duty_from_temp_profile(monkeypatch, store):
    # Hold cycle: pwm_control + dc_fan -> duty_cycle set from the temp-profile
    # table and pushed to the grill. Exercises the deferred control delta
    # (duty_cycle) landing in the real store via execute_control_writes.
    settings = base_settings()
    settings["platform"]["dc_fan"] = True
    settings["pwm"]["update_time"] = 0
    control_data = base_control(mode="Hold")
    control_data["pwm_control"] = True
    control_data["primary_setpoint"] = 225
    probes = FakeProbes().script([210] * 8)
    grill = FakeGrillPlatform(dc_fan=True)
    result = run_sqlite_scenario(
        monkeypatch,
        store,
        "Hold",
        settings=settings,
        control_data=control_data,
        pellet_db=base_pellet_db(),
        probes=probes,
        probe_cap=6,
        grill=grill,
    )
    assert result.final_control["duty_cycle"] == 75
    assert ("set_duty_cycle", (75,)) in result.grill_calls


def test_e2e_prime_elapses_after_prime_duration(monkeypatch, store):
    settings = base_settings()
    settings["globals"]["augerrate"] = 10
    control_data = base_control(mode="Prime")
    control_data["prime_amount"] = 10  # -> prime_duration = 1 (tiny)
    control_data["next_mode"] = "Startup"
    probes = FakeProbes().script([70] * 5)
    result = run_sqlite_scenario(
        monkeypatch,
        store,
        "Prime",
        settings=settings,
        control_data=control_data,
        pellet_db=base_pellet_db(),
        probes=probes,
    )
    assert result.final_control["mode"] == "Prime"
    assert result.final_control["updated"] is False
    assert ("power_on", ()) in result.grill_calls
    assert result.grill_calls[-2:] == [("fan_off", ()), ("power_off", ())]
    assert result.final_metrics["augerontime"] > 0
