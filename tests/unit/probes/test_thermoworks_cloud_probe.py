import asyncio
import json
import logging
import time
import types
from datetime import UTC, datetime, timedelta

import pytest
from thermoworks_cloud import ApiAuthenticationError, RateLimitError
from thermoworks_cloud.models import Device, DeviceChannel

from common.clock_domain import RuntimeClockDomain
from probes import thermoworks_account as probe
from probes.main import ProbesMain

PORT = "TWC_534e31_31"  # SN1, channel ID 1


def _channel(number, value=100.0, units="C", **kwargs):
    return DeviceChannel(number=str(number), value=value, units=units, **kwargs)


def _wait_for(predicate, timeout=2.0, interval=0.005):
    """Poll `predicate()` until it returns truthy or `timeout` seconds have
    elapsed, then return its final value. Used instead of a single blind
    `time.sleep()` to synchronize with a background thread/poll loop: it
    returns as soon as the condition is met (usually far under `timeout`)
    rather than hardcoding a fixed wait that may be too short under load or
    needlessly long otherwise."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(interval)


def test_named_discovery_and_readings_share_one_api_request(monkeypatch):
    requests = []

    class Response:
        ok = True
        status = 200

        def __init__(self):
            self.headers = {}

        async def json(self):
            return {
                "devices": [
                    {
                        "id": "SN1",
                        "label": "Signals",
                        "type": "signals",
                        "channels": [
                            {"id": "3", "number": 3, "label": "Purple", "units": "F", "value": 212},
                            {"id": "1", "number": 1, "label": "Pink", "units": "C", "value": 75},
                        ],
                    },
                    {
                        "id": "SN2",
                        "serial": "legacy",
                        "label": "Pink",
                        "channels": [
                            {"id": "0", "number": 0, "type": "computed", "units": "F", "value": 95},
                            {"id": "1", "number": None, "label": "Sensor 1"},
                            {"id": "9", "number": 9, "label": "Sensor 9"},
                        ],
                    },
                    {
                        "id": "SN3",
                        "label": "Blue",
                        "model": "rfx meat",
                        "channels": [
                            {"id": "0", "number": 0, "type": "computed", "label": "PROBE"},
                            {"id": "1", "number": 1, "type": "rfx meat sensor"},
                            {"id": "2", "number": 2, "type": "rfx meat sensor", "label": "PROBE"},
                        ],
                    },
                    {
                        "id": "SN4",
                        "label": "Red",
                        "model": "rfx meat",
                        "channels": [{"id": "0", "number": 0, "type": "computed", "label": "Brisket"}],
                    },
                ]
            }

    async def request(self, method, url, *, headers):
        requests.append((method, url, headers["authorization"]))
        return Response()

    monkeypatch.setattr(probe.ClientSession, "request", request)
    rows = asyncio.run(probe.discover(" test-key "))
    assert requests == [("get", "https://cloud.thermoworks.com/api/v1/devices", "Bearer test-key")]
    assert rows[0] == {
        "serial": "SN1",
        "legacy_serial": "SN1",
        "label": "Signals",
        "channel_labels": {PORT: "Signals — Pink", "TWC_534e31_33": "Signals — Purple"},
        "legacy_ports": {"TWC0": PORT, "TWC2": "TWC_534e31_33"},
    }
    assert rows[1]["legacy_serial"] == "legacy"
    assert rows[1]["channel_labels"] == {
        "TWC_534e32_30": "Pink — Internal",
        "TWC_534e32_31": "Pink — Sensor 1",
        "TWC_534e32_39": "Pink — Sensor 9",
    }
    assert rows[1]["legacy_ports"] == {"TWC0": "TWC_534e32_31"}
    assert rows[2]["channel_labels"] == {
        "TWC_534e33_30": "Blue — Coldest sensor",
        "TWC_534e33_31": "Blue — Sensor 1",
        "TWC_534e33_32": "Blue — PROBE",
    }
    assert rows[3]["channel_labels"] == {"TWC_534e34_30": "Red — Brisket"}


def test_one_poll_keeps_channels_separate_across_reordering_and_renames():
    class FakeClient:
        def __init__(self):
            self.calls = 0
            self.devices = [
                Device(device_id="A:B", label="Pink", channels=[_channel(1, 999, id="1")]),
                Device(device_id="SN1", label="Purple", channels=[_channel(0, 55, id="avg"), _channel(1, 90, id="1")]),
            ]

        async def get_devices(self):
            self.calls += 1
            return self.devices

    client = FakeClient()
    readings = asyncio.run(probe.poll_once(client))
    assert client.calls == 1
    assert {k: v.value for k, v in readings.items()} == {
        PORT: 90,
        "TWC_534e31_617667": 55,
        "TWC_413a42_31": 999,
    }
    client.devices.reverse()
    client.devices[0].channels.reverse()
    client.devices[0].channels[0].number = "5"
    client.devices[0].label = "Green"
    client.devices[0].channels[0].value = 88
    assert asyncio.run(probe.poll_once(client))[PORT].value == 88
    assert client.calls == 2


def test_channel_to_celsius_converts_fahrenheit():

    class FakeReading:
        def __init__(self, value, units):
            self.value = value
            self.units = units

    assert probe._channel_to_celsius(FakeReading(value=32.0, units="F")) == pytest.approx(0.0)
    assert probe._channel_to_celsius(FakeReading(value=100.0, units="C")) == pytest.approx(100.0)
    assert probe._channel_to_celsius(FakeReading(value=None, units="F")) is None


@pytest.fixture
def cloud_poll(monkeypatch):

    class Clock:
        monotonic_s = 100.0
        wall = datetime(2026, 9, 8, tzinfo=UTC)
        suspend_offset_s = 0.0

        def monotonic(self) -> float:
            return self.monotonic_s

    clock = Clock()

    class WallClock:
        @staticmethod
        def now(tz):
            return clock.wall

    class FakeClient:
        response = types.SimpleNamespace(value=100.0, units="C")
        before_response = None

        async def get_devices(self):
            if self.before_response is not None:
                self.before_response()
            if isinstance(self.response, Exception):
                raise self.response
            channels = [] if self.response is None else [_channel(1, **vars(self.response))]
            return [Device(device_id="SN1", channels=channels)]

    client = FakeClient()

    async def finish_poll(delay):
        raise asyncio.CancelledError

    monkeypatch.setattr(probe, "datetime", WallClock)
    monkeypatch.setattr(probe, "ThermoworksClient", lambda session, key, url: client)
    monkeypatch.setattr(probe.asyncio, "sleep", finish_poll)
    device = probe.ThermoworksCloudDevice(
        api_key="test-key",
        poll_interval=10,
        monotonic=clock.monotonic,
    )

    def poll():
        async def run():
            try:
                await device._main()
            except asyncio.CancelledError:
                pass

        asyncio.run(run())

    reader = probe.ReadProbes.__new__(probe.ReadProbes)
    reader.device = device
    reader.logger = logging.getLogger("control")
    reader.device_info = {"device": "cloud"}
    reader.units = "C"
    reader.port_map = {PORT: "Grill"}
    reader.primary_port = PORT
    reader.food_ports = []
    reader.aux_ports = []
    reader.output_data = {"primary": {"Grill": None}, "food": {}, "aux": {}, "tr": {}}
    reader._build_ports()
    monkeypatch.setattr("probes.kalman.time.monotonic", clock.monotonic)
    domain = RuntimeClockDomain(
        monotonic=clock.monotonic,
        wall_time=lambda: clock.wall.timestamp(),
        boot_id="00000000-0000-0000-0000-000000000001",
        boottime=lambda: clock.monotonic_s + clock.suspend_offset_s,
    )
    main = ProbesMain({"probe_devices": [], "probe_info": []}, "C", clock_domain=domain)
    main.probe_device_list = [reader]
    return types.SimpleNamespace(
        probe=probe,
        device=device,
        clock=clock,
        client=client,
        poll=poll,
        reader=reader,
        main=main,
        domain=domain,
    )


@pytest.mark.parametrize(
    ("value", "units", "expected"),
    [("212", "F", 100.0), ("32", "F", 0.0), ("100", "C", 100.0), ("0", "C", 0.0)],
)
def test_cloud_numeric_strings_reach_probe_reader(cloud_poll, value, units, expected):
    cloud_poll.client.response = types.SimpleNamespace(value=value, units=units)
    cloud_poll.poll()

    assert cloud_poll.device.status["connected"] is True
    assert cloud_poll.device.status["last_error"] is None
    assert cloud_poll.reader.read_all_ports({})["primary"]["Grill"] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("error", "backoff", "message"),
    [(ApiAuthenticationError("secret"), 60, "API key"), (RateLimitError("secret", 120), 120, "rate limit")],
)
def test_cloud_retries_and_resumes_readings(cloud_poll, monkeypatch, error, backoff, message):
    delays = []
    cloud_poll.client.response = error

    async def advance_retry(delay):
        delays.append(delay)
        if len(delays) == 1:
            assert cloud_poll.device.status["connected"] is False
            assert message in cloud_poll.device.status["last_error"]
            assert "secret" not in cloud_poll.device.status["last_error"]
            assert cloud_poll.reader.read_all_ports({})["primary"]["Grill"] is None
            cloud_poll.client.response = types.SimpleNamespace(value="212", units="F")
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr(probe.asyncio, "sleep", advance_retry)
    cloud_poll.poll()

    assert delays == [backoff, 10]
    assert cloud_poll.device.status["connected"] is True
    assert cloud_poll.device.status["last_error"] is None
    assert cloud_poll.reader.read_all_ports({})["primary"]["Grill"] == pytest.approx(100.0)


def test_cloud_cache_uses_receipt_monotonic_boundary(cloud_poll):
    device, clock = cloud_poll.device, cloud_poll.clock
    assert device.get_channel_celsius(PORT) is None
    cloud_poll.poll()
    assert device.get_channel_celsius(PORT) == 100.0
    assert device.status["last_poll_time"] == "2026-09-08T00:00:00+00:00"
    clock.monotonic_s = 130.0
    assert device.get_channel_celsius(PORT) == 100.0
    clock.monotonic_s = 130.001
    assert device.get_channel_celsius(PORT) is None
    clock.monotonic_s = 99.999
    assert device.get_channel_celsius(PORT) is None


def test_cloud_outage_does_not_revive_cache_on_wall_rollback(cloud_poll):
    cloud_poll.poll()
    cloud_poll.clock.monotonic_s = 120.0
    cloud_poll.client.response = RuntimeError("network unavailable")
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(PORT) == 100.0
    cloud_poll.clock.monotonic_s = 130.001
    cloud_poll.clock.wall -= timedelta(seconds=3600)
    assert cloud_poll.device.get_channel_celsius(PORT) is None
    assert cloud_poll.reader.read_all_ports({})["primary"]["Grill"] is None


def test_cloud_wall_forward_step_does_not_expire_fresh_receipt(cloud_poll):
    cloud_poll.poll()
    cloud_poll.clock.wall += timedelta(seconds=3600)
    cloud_poll.clock.monotonic_s = 130.0
    assert cloud_poll.device.get_channel_celsius(PORT) == 100.0
    assert cloud_poll.reader.read_all_ports({})["primary"]["Grill"] == 100.0
    cloud_poll.clock.monotonic_s = 130.001
    assert cloud_poll.device.get_channel_celsius(PORT) is None


def test_missing_channel_does_not_renew_receipt(cloud_poll):
    cloud_poll.poll()
    cloud_poll.clock.monotonic_s = 120.0
    cloud_poll.client.response = None
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(PORT) == 100.0
    cloud_poll.clock.monotonic_s = 130.001
    assert cloud_poll.device.get_channel_celsius(PORT) is None


def test_successful_none_temperature_replaces_prior_value(cloud_poll):
    cloud_poll.poll()
    cloud_poll.client.response = types.SimpleNamespace(value=None, units="C")
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(PORT) is None


def test_stop_and_restart_require_new_cloud_receipt(cloud_poll, monkeypatch):
    cloud_poll.poll()
    cloud_poll.device.stop()
    assert cloud_poll.device.get_channel_celsius(PORT) is None
    monkeypatch.setattr(cloud_poll.device, "_run_loop", lambda stop_event: None)
    cloud_poll.device.start()
    assert cloud_poll.device.get_channel_celsius(PORT) is None
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(PORT) == 100.0
    cloud_poll.device.start()
    assert cloud_poll.device.get_channel_celsius(PORT) is None
    cloud_poll.device.stop()


def test_clock_invalidation_discards_cached_and_inflight_receipts(cloud_poll):
    cloud_poll.poll()
    cloud_poll.reader.invalidate_clock_domain()
    assert cloud_poll.reader.read_all_ports({})["primary"]["Grill"] is None
    cloud_poll.client.before_response = cloud_poll.reader.invalidate_clock_domain
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(PORT) is None
    cloud_poll.client.before_response = None
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(PORT) == 100.0


def test_idle_acquisition_gap_preserves_fresh_cloud_receipt_but_resets_old_filter(cloud_poll):
    cloud_poll.client.response = types.SimpleNamespace(value=250.0, units="C")
    for now in range(89, 101):
        cloud_poll.clock.monotonic_s = float(now)
        cloud_poll.poll()
        assert cloud_poll.main.read_probes()["primary"]["Grill"] == 250.0

    # The background poller continues while the control probe loop is stopped.
    cloud_poll.clock.monotonic_s = 199.0
    cloud_poll.client.response = types.SimpleNamespace(value=500.0, units="C")
    cloud_poll.poll()
    cloud_poll.clock.monotonic_s = 200.0
    assert cloud_poll.main.read_probes()["primary"]["Grill"] == 500.0
    assert cloud_poll.device.get_channel_celsius(PORT) == 500.0
    cloud_poll.clock.monotonic_s = 229.001
    assert cloud_poll.main.read_probes()["primary"]["Grill"] is None


@pytest.mark.parametrize("discontinuity", ["runtime", "boot", "suspend", "monotonic"])
def test_probe_discontinuity_fences_inflight_cloud_response_and_resets_filter(cloud_poll, discontinuity):
    cloud_poll.client.response = types.SimpleNamespace(value=250.0, units="C")
    for now in range(89, 101):
        cloud_poll.clock.monotonic_s = float(now)
        cloud_poll.poll()
        assert cloud_poll.main.read_probes()["primary"]["Grill"] == 250.0

    def cross_boundary():
        if discontinuity == "runtime":
            cloud_poll.domain.rotate_runtime()
        elif discontinuity == "boot":
            cloud_poll.domain.boot_id = "00000000-0000-0000-0000-000000000002"
        elif discontinuity == "suspend":
            cloud_poll.clock.suspend_offset_s += 61.0
        else:
            cloud_poll.clock.monotonic_s = 99.0
        assert cloud_poll.main.read_probes()["primary"]["Grill"] is None

    cloud_poll.client.before_response = cross_boundary
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(PORT) is None
    cloud_poll.client.before_response = None
    cloud_poll.client.response = types.SimpleNamespace(value=500.0, units="C")
    cloud_poll.poll()
    for _ in range(5):
        cloud_poll.clock.monotonic_s += 1.0
        assert cloud_poll.main.read_probes()["primary"]["Grill"] == 500.0


@pytest.mark.parametrize("action", ["stop", "start"])
def test_lifecycle_change_rejects_inflight_response(cloud_poll, monkeypatch, action):
    cloud_poll.poll()
    monkeypatch.setattr(cloud_poll.device, "_run_loop", lambda stop_event: None)
    cloud_poll.client.before_response = getattr(cloud_poll.device, action)
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(PORT) is None
    cloud_poll.device.stop()


def test_receipt_age_starts_when_response_arrives(cloud_poll):
    def delay_response():
        cloud_poll.clock.monotonic_s = 120.0

    cloud_poll.client.before_response = delay_response
    cloud_poll.poll()
    cloud_poll.clock.monotonic_s = 150.0
    assert cloud_poll.device.get_channel_celsius(PORT) == 100.0
    cloud_poll.clock.monotonic_s = 150.001
    assert cloud_poll.device.get_channel_celsius(PORT) is None


def test_initial_status_is_disconnected(cloud_poll):
    assert cloud_poll.device.get_status() == {"connected": False, "last_error": None, "last_poll_time": None}


def test_main_populates_serializable_status_on_success(cloud_poll):
    cloud_poll.poll()
    assert isinstance(cloud_poll.device.status["last_poll_time"], str)
    json.dumps(cloud_poll.device.status)


@pytest.mark.parametrize("flags", [{"probe_failed": True}, {"enabled": False}, {"status": "NO PROBE"}])
def test_disconnected_channel_replaces_prior_value(cloud_poll, flags):
    cloud_poll.poll()
    cloud_poll.client.response = types.SimpleNamespace(value=100, units="C", **flags)
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(PORT) is None


def test_missing_api_key_does_not_attempt_password_login():
    device = probe.ThermoworksCloudDevice("", 30)
    device.start()
    assert not device.status["connected"]
    assert "API key" in device.status["last_error"]
    assert device.get_channel_celsius(PORT) is None


def test_start_spawns_thread_and_populates_cache(cloud_poll, monkeypatch):
    device = cloud_poll.device

    async def wait_until_stopped(delay):
        device._stop_event.wait(timeout=2)

    monkeypatch.setattr(probe.asyncio, "sleep", wait_until_stopped)
    device.start()
    try:
        assert _wait_for(lambda: device.get_channel_celsius(PORT)) == pytest.approx(100.0)
    finally:
        device.stop()


def test_account_driver_maps_only_selected_ports_across_devices(monkeypatch):
    responses = {PORT: 35.0, "TWC_534e32_31": 77.0, "TWC_534e32_30": 99.0}
    monkeypatch.setattr(probe.ThermoworksCloudDevice, "start", lambda self: None)
    monkeypatch.setattr(probe.ThermoworksCloudDevice, "get_channel_celsius", lambda self, port: responses.get(port))
    device = {
        "device": "Cloud",
        "module": "thermoworks_cloud",
        "module_filename": "thermoworks_account",
        "config": {"api_key": "example-key", "poll_interval": "45"},
        "ports": [*responses, "TWC_534e33_31"],
    }
    info = [
        {"device": "Cloud", "port": port, "label": label, "name": label, "type": kind, "profile": {}, "enabled": True}
        for port, label, kind in [
            (PORT, "Grill", "Primary"),
            ("TWC_534e32_31", "Pink", "Food"),
            ("TWC_534e33_31", "Offline", "Aux"),
        ]
    ]
    main = ProbesMain({"probe_devices": [device], "probe_info": info}, "F")
    (reader,) = main.probe_device_list
    assert reader.device.poll_interval == 45
    assert reader.device.api_key == "example-key"
    result = reader.read_all_ports({})
    assert result["primary"] == {"Grill": reader._to_fahrenheit(35.0)}
    assert result["food"] == {"Pink": reader._to_fahrenheit(77.0)}
    assert result["aux"] == {"Offline": None}
    assert result["tr"] == {"Grill": 0, "Pink": 0, "Offline": 0}


def test_close_stops_the_background_poll_thread(monkeypatch):
    """The poll thread outlives the ReadProbes instance that started it (it
    holds a reference back to the device), so a rebuild that only dropped the
    reference would leave it polling forever."""
    calls = []

    class FakeDevice:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            calls.append("start")

        def stop(self):
            calls.append("stop")

    monkeypatch.setattr(probe, "ThermoworksCloudDevice", FakeDevice)

    read_probes = probe.ReadProbes.__new__(probe.ReadProbes)
    read_probes.api_key = "example-key"
    read_probes.poll_interval = 30
    read_probes._init_device()

    read_probes.close()

    assert calls == ["start", "stop"]
