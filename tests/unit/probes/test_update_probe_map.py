"""ProbesMain.update_probe_map() had ZERO callers before 2026-07-26 (verified
with `grep -rn update_probe_map`), and its `error = self._setup_probe_devices(...)`
was dead: _setup_probe_devices returned None unconditionally. Both are fixed
here, because POST /api/probe_map is now its caller."""

from threading import Event, current_thread

import pytest

from probes import prototype, thermoworks_account
from probes.main import ProbesMain
from probes.thermocouple_health import ThermocoupleHealthReport
from probes.thermocouple_inference import ThermocoupleJunctionSample

VIRT = {
    "config": {"probes_list": []},
    "device": "VirtDev",
    "module": "virtual_average",
    "module_filename": "virtual_average",
    "ports": ["VIRT0"],
}
BOGUS = {
    "config": {},
    "device": "Ghost",
    "module": "no_such_module",
    "module_filename": "no_such_module",
    "ports": ["X0"],
}


def _map(devices, probes=()):
    return {"probe_devices": list(devices), "probe_info": list(probes)}


def test_update_probe_map_rebuilds_the_device_list():
    pm = ProbesMain(_map([]), "F")
    assert pm.probe_device_list == []

    errors = pm.update_probe_map(_map([VIRT]))

    assert errors == []
    assert len(pm.probe_device_list) == 1
    assert pm.probe_devices == [VIRT]


def test_update_probe_map_shrinks_as_well_as_grows():
    pm = ProbesMain(_map([VIRT]), "F")
    assert len(pm.probe_device_list) == 1

    pm.update_probe_map(_map([]))

    assert pm.probe_device_list == []


def test_pre_account_cloud_configuration_waits_for_a_key_without_disabling_module():
    old = {
        "device": "Cloud",
        "module": "thermoworks_cloud",
        "module_filename": "thermoworks_cloud",
        "ports": ["TWC0"],
        "config": {"device_serial": "old", "num_probes": 1},
    }
    pm = ProbesMain(_map([]), "F")
    assert pm.update_probe_map(_map([old])) == []
    (reader,) = pm.probe_device_list
    assert "API key" in reader.device.get_status()["last_error"]
    assert old["module"] == "thermoworks_cloud"


def test_update_probe_map_reports_a_module_that_will_not_import():
    """An unimportable module degrades to probes.disabled rather than raising
    -- _setup_probe_devices:44-53 -- but the caller must be able to SEE it."""
    pm = ProbesMain(_map([]), "F")

    errors = pm.update_probe_map(_map([dict(BOGUS)]))

    assert len(errors) == 1
    assert "no_such_module" in errors[0]
    assert len(pm.probe_device_list) == 1  # the disabled stand-in


def _probe(label, device, port, role="Food"):
    return {
        "name": label,
        "label": label,
        "device": device,
        "port": port,
        "type": role,
        "enabled": True,
        "profile": {"A": 0.00073431401, "B": 0.0002157437, "C": 9.515686e-8},
    }


def _active_map(*food, devices=()):
    board = {"device": "Board", "module": "prototype", "ports": ["A", "B", "C"], "config": {"B_rd": "5000"}}
    return _map([board, *devices], [_probe("Pit", "Board", "A", "Primary"), *food])


def _cloud(key="first", label="Pink"):
    account = {
        "device": "Cloud",
        "module": "thermoworks_cloud",
        "module_filename": "thermoworks_account",
        "ports": ["TWC0"],
        "config": {"api_key": key},
    }
    return _active_map(_probe(label, "Cloud", "TWC0"), devices=[account])


def _finish_io(pm):
    # Barrier on the single device lifecycle worker; no sleeps or polling.
    pm._device_io.submit(lambda: None).result(timeout=2)
    pm.get_device_info()


def test_active_shared_board_port_changes_keep_pit_filter_health_and_time(monkeypatch):
    pm = ProbesMain(_active_map(_probe("Old", "Board", "C")), "F")
    (reader,) = pm.probe_device_list
    hardware = reader.device
    pit_filter = reader.port_filters["A"]
    profile = reader.probe_profiles["A"]
    report = ThermocoupleHealthReport.healthy(1.0)
    monkeypatch.setattr(reader, "get_thermocouple_health", lambda: {"Pit": report})
    monkeypatch.setattr(reader, "get_thermocouple_samples", lambda: {"A": ThermocoupleJunctionSample(90, 20)})
    pm.read_probes(monotonic_s=1.0, wall_s=100.0)
    pm.get_device_info()
    stamp = pm.last_clock_stamp
    health = pm.get_thermocouple_health()["Pit"]
    inference = pm._thermocouple_inference_engines[("Board", "A")]
    estimate = pit_filter.x

    new = _active_map(_probe("Ribs", "Board", "B"))
    new["probe_devices"][0]["status"] = {"connected": True}
    new["probe_info"][0]["profile"].update(Rd=10000, Vs=3.28)
    assert pm.request_probe_map(new) == []
    assert pm.last_clock_stamp is stamp
    assert pm.get_thermocouple_health()["Pit"] is health
    assert pm._thermocouple_inference_engines[("Board", "A")] is inference
    assert [event.label for event in pm.consume_thermocouple_health_transitions()] == ["Pit"]
    assert pm.probe_device_list == [reader]
    assert reader.device is hardware
    assert reader.port_filters["A"] is pit_filter and pit_filter.x == estimate
    assert reader.probe_profiles["A"] is profile
    assert reader.probe_profiles["B"]["Rd"] == 5000
    data = pm.read_probes(monotonic_s=2.0, wall_s=101.0)
    assert set(data["food"]) == {"Ribs"}
    assert set(data["tr"]) == {"Pit", "Ribs"}
    assert pm.last_clock_stamp.observed_monotonic_s == 2.0
    assert pm.request_probe_map(_active_map()) == []
    assert pm.read_probes(monotonic_s=3.0, wall_s=102.0)["food"] == {}


def test_bad_food_profile_and_unavailable_virtual_input_cannot_interrupt_pit_read():
    pm = ProbesMain(_active_map(), "F")
    bad = _probe("Bad", "Board", "B")
    bad["profile"] = {}
    virtual = _probe("Derived", "VirtDev", "VIRT0")
    assert pm.request_probe_map(_active_map(bad, virtual, devices=[VIRT])) == []
    _finish_io(pm)
    data = pm.read_probes()
    assert data["primary"]["Pit"] is not None
    assert data["food"]["Bad"] is None
    assert "Derived" not in data["food"]
    assert any("VirtDev" in error for error in pm.get_errors())


def test_active_rejects_pit_change_without_detaching_devices():
    pm = ProbesMain(_active_map(_probe("Ribs", "Board", "B")), "F")
    (reader,) = pm.probe_device_list
    new = _active_map()
    new["probe_devices"][0]["config"]["A_rd"] = "3000"
    assert pm.request_probe_map(new)
    assert pm.probe_device_list == [reader]
    assert set(pm.read_probes()["food"]) == {"Ribs"}


def test_account_edits_reuse_poller_and_close_before_replacement(monkeypatch):
    owner = current_thread()
    events = []

    def record(op, device):
        events.append((op, device.api_key, current_thread() is owner))

    monkeypatch.setattr(thermoworks_account.ThermoworksCloudDevice, "start", lambda d: record("open", d))
    monkeypatch.setattr(thermoworks_account.ThermoworksCloudDevice, "stop", lambda d: record("close", d))
    pm = ProbesMain(_active_map(), "F")
    (pit,) = pm.probe_device_list
    assert pm.request_probe_map(_cloud()) == []
    _finish_io(pm)
    account = pm.probe_device_list[1]
    assert pm.request_probe_map(_cloud(label="Purple")) == []
    assert pm.probe_device_list == [pit, account]
    assert pm.read_probes()["food"] == {"Purple": None}
    assert pm.request_probe_map(_cloud("second")) == []
    _finish_io(pm)
    assert pm.probe_device_list[1] is not account
    assert pm.request_probe_map(_active_map()) == []
    assert pm.read_probes()["food"] == {}
    _finish_io(pm)
    assert events == [
        ("open", "first", False),
        ("close", "first", False),
        ("open", "second", False),
        ("close", "second", False),
    ]


def test_stale_open_never_reaches_acquisition_or_overlaps_replacement(monkeypatch):
    started, release = Event(), Event()
    events = []

    def start(device):
        events.append(("start", device.api_key))
        if device.api_key == "first":
            started.set()
            assert release.wait(timeout=2)

    def stop(device):
        events.append(("stop", device.api_key))

    monkeypatch.setattr(thermoworks_account.ThermoworksCloudDevice, "start", start)
    monkeypatch.setattr(thermoworks_account.ThermoworksCloudDevice, "stop", stop)
    pm = ProbesMain(_active_map(), "F")
    try:
        assert pm.request_probe_map(_cloud()) == []
        assert started.wait(timeout=2)
        assert pm.request_probe_map(_cloud("second", "Latest")) == []
        data = pm.read_probes(monotonic_s=5.0, wall_s=200.0)
        assert set(data["primary"]) == {"Pit"} and not data["food"]
        assert pm.last_clock_stamp.observed_monotonic_s == 5.0
    finally:
        release.set()
    _finish_io(pm)
    assert events == [("start", "first"), ("stop", "first"), ("start", "second")]
    assert pm.read_probes(monotonic_s=6.0, wall_s=201.0)["food"] == {"Latest": None}


@pytest.mark.parametrize("failure", ["import", "hardware"])
def test_active_device_failure_isolated_from_pit_and_other_additions(monkeypatch, failure):
    pm = ProbesMain(_active_map(), "F")
    (pit,) = pm.probe_device_list
    bad = dict(BOGUS)
    if failure == "hardware":
        bad.update(module="prototype", module_filename="prototype")

        def fail(_reader):
            raise OSError("hardware unavailable")

        monkeypatch.setattr(prototype.ReadProbes, "_init_device_with_retries", fail)
    new = _active_map(_probe("Ribs", "Board", "B"), _probe("Bad", "Ghost", "X0"), devices=[bad])
    assert pm.request_probe_map(new) == []
    _finish_io(pm)
    assert any("Ghost" in error for error in pm.get_errors())
    assert pm.probe_device_list == [pit]
    data = pm.read_probes()
    assert set(data["primary"]) == {"Pit"}
    assert set(data["food"]) == {"Ribs"}
