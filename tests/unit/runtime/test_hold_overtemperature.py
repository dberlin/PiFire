from dataclasses import replace

import pytest

from common.control_delta import control_delta
from common.modes import StatusState
from controller.runtime.store import InMemoryStore
from tests.characterization.fixtures import base_control, base_pellet_db, base_settings
from tests.characterization.harness import run_mode
from tests.fakes.grill import FakeGrillPlatform
from tests.fakes.probes import FakeProbes
from tests.fakes.runner import FakeControllerRunner
from tests.unit.runtime.conftest import _output

# Allow the initial zero-duty seed frame to complete before interrupting fuel.
_FEED_TICKS = 405


def _run(temperatures, *, units="F", sear=False, manual=None, warmup=2):
    settings = base_settings()
    settings["safety"]["maxtemp"] = 550 if units == "F" else 288
    settings["globals"]["units"] = units
    control = base_control(mode="Hold")
    control.update(status=StatusState.ACTIVE, cook_id="limit-test", sear=sear)
    settings["safety"]["allow_manual_changes"] = True
    store = InMemoryStore(control=control, settings=settings, pellet_db=base_pellet_db())
    grill = FakeGrillPlatform()
    observed = []

    class Probes(FakeProbes):
        def read_probes(self, **kwargs):
            observed.append(grill.get_output_status()["auger"])
            if manual and len(observed) == 4:
                store.enqueue_control_delta(control_delta(set_values={"manual": {"change": manual, "output": True}}))
            return super().read_probes(**kwargs)

    result = replace(
        _output(0.8),
        revision=1,
        solve_start_monotonic=0.01,
        solve_end_monotonic=0.02,
        solve_duration_seconds=0.01,
        completed_wall_time=0.02,
    )
    runner = FakeControllerRunner(period=0.1).script([result])
    samples = [200, 200, *([200] * warmup), *temperatures]
    outcome = run_mode(
        "Hold",
        settings=settings,
        control_data=control,
        pellet_db=base_pellet_db(),
        grill=grill,
        probes=Probes().script(samples),
        probe_cap=len(samples),
        store=store,
        runner=runner,
    )
    return outcome, runner, observed[2 + warmup :]


@pytest.mark.parametrize("units,limit", [("F", 550), ("C", 288)])
def test_marginal_spikes_interrupt_feed_without_latching_or_teaching_the_controller(units, limit):
    outcome, runner, observed = _run([limit + 0.2, limit, limit + 1, limit - 1], units=units, warmup=_FEED_TICKS)
    assert outcome.final_control["mode"] == "Hold"
    assert "Grill_Error_01" not in outcome.notifications
    assert observed[0] and not observed[1] and not observed[3]
    assert runner.submitted_temps == [200] * _FEED_TICKS + [limit, limit - 1]


@pytest.mark.parametrize("units,limit", [("F", 550), ("C", 288)])
def test_persistent_marginal_overrun_stays_off_then_trips_once(units, limit):
    outcome, runner, observed = _run([limit + 0.5] * 30, units=units, warmup=_FEED_TICKS)
    assert outcome.final_control["mode"] == "Error"
    assert outcome.notifications.count("Grill_Error_01") == 1
    assert runner.submitted_temps == [200] * _FEED_TICKS
    assert 1.0 <= (len(observed) - 1) * 0.05 <= 1.05
    assert observed[0] and not any(observed[1:])


def test_manual_ignition_requested_on_spike_is_discarded_not_delayed():
    outcome, _, _ = _run([551, 549], manual="igniter")
    assert outcome.final_control["mode"] == "Hold"
    assert outcome.final_control["manual"]["change"] is False
    assert ("igniter_on", ()) not in outcome.grill_calls


@pytest.mark.parametrize("units,hot,sear", [("F", 555, False), ("C", 291, False), ("F", 800, True)])
def test_large_excursion_and_sear_trip_are_immediate(units, hot, sear):
    outcome, runner, observed = _run([hot, 200], units=units, sear=sear)
    assert outcome.final_control["mode"] == "Error"
    assert outcome.notifications.count("Grill_Error_01") == 1
    assert runner.submitted_temps == [200, 200]
    assert len(observed) == 1
