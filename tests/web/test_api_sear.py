import pytest

from common.control_delta import ControlDeltaError, control_delta
from common.modes import Mode, StatusState
from common.persistence.control import (
    execute_control_writes,
    flush_control,
    read_control,
    read_pending_control_writes,
    write_control_snapshot,
)
from common.persistence.runtime import read_settings
from tests.fakes.clock import clock_stamp


@pytest.fixture
def hold(ds):
    control = read_control()
    control.update(mode=Mode.HOLD, status=StatusState.ACTIVE, updated=False, cook_id="cook-1", primary_setpoint=225)
    write_control_snapshot(control, origin="test")
    return control


def test_sear_toggles_only_the_live_override(client, hold):
    settings = read_settings()
    assert hold["sear"] is False
    for enabled in (True, False):
        response = client.post(f"/api/set/sear/{str(enabled).lower()}")
        assert response.status_code == 201
        assert response.get_json()["result"] == "OK"
        assert read_control()["sear"] is not enabled
        execute_control_writes(timer_now=clock_stamp())
        assert read_control() == {**hold, "sear": enabled}
    assert read_settings() == settings


@pytest.mark.parametrize("suffix", ("", "/on", "/1", "/TRUE", "/true/extra"))
def test_invalid_sear_token_never_changes_control(client, hold, suffix):
    assert client.post(f"/api/set/sear{suffix}").get_json()["result"] == "ERROR"
    assert not read_pending_control_writes()


def test_sear_cannot_be_armed_by_a_get_or_generic_patch(client, hold):
    assert client.get("/api/set/sear/true").status_code == 405
    assert client.post("/api/control", json={"sear": True}).status_code == 400
    assert not read_pending_control_writes()


@pytest.mark.parametrize(
    "change", ({"mode": Mode.SMOKE}, {"mode": Mode.RECIPE}, {"updated": True}, {"status": "inactive"})
)
def test_only_an_active_hold_accepts_enable_but_clear_is_unconditional(client, hold, change):
    write_control_snapshot({**hold, **change, "sear": True}, origin="test")
    assert client.post("/api/set/sear/true").get_json()["result"] == "ERROR"
    assert not read_pending_control_writes()
    assert client.post("/api/set/sear/false").get_json()["result"] == "OK"
    execute_control_writes(timer_now=clock_stamp())
    assert read_control()["sear"] is False


@pytest.mark.parametrize(
    "change", ({"mode": Mode.STOP}, {"updated": True}, {"cook_id": "cook-2"}, {"primary_setpoint": 350})
)
def test_delayed_enable_cannot_arm_another_hold(client, hold, change):
    assert client.post("/api/set/sear/true").get_json()["result"] == "OK"
    write_control_snapshot({**hold, **change}, origin="test")
    execute_control_writes(timer_now=clock_stamp())
    assert read_control()["sear"] is False


@pytest.mark.parametrize("command", ("psp/325", "mode/hold/325", "mode/shutdown"))
@pytest.mark.parametrize("sear_first", (True, False))
def test_mode_change_and_retarget_cancel_sear_regardless_of_queue_order(client, hold, command, sear_first):
    write_control_snapshot({**hold, "sear": True}, origin="test")
    paths = ("sear/true", command) if sear_first else (command, "sear/true")
    for path in paths:
        assert client.post(f"/api/set/{path}").get_json()["result"] == "OK"
    execute_control_writes(timer_now=clock_stamp())
    control = read_control()
    assert control["sear"] is False
    if command == "mode/shutdown":
        assert control["mode"] == Mode.SHUTDOWN
    else:
        assert control["primary_setpoint"] == 325


def test_restart_drops_live_and_pending_sear_even_for_a_retained_cook(client, hold):
    write_control_snapshot({**hold, "sear": True}, origin="test")
    assert client.post("/api/set/sear/true").get_json()["result"] == "OK"
    assert flush_control(cook_id=hold["cook_id"], preserve_pending_writes=True)["sear"] is False
    assert not read_pending_control_writes()


@pytest.mark.parametrize("enabled", (1, "true", None))
def test_sear_operation_requires_a_boolean(enabled):
    with pytest.raises(ControlDeltaError, match="enabled"):
        control_delta(ops=[{"op": "hold.set_sear", "enabled": enabled, "cook_id": "cook-1", "setpoint": 225}])
