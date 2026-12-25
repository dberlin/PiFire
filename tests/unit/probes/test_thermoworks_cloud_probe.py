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
from probes import thermoworks_cloud as probe
from probes.main import ProbesMain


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
                            {"number": 3, "label": "Purple", "units": "F", "value": 212},
                            {"number": 1, "label": "Pink", "units": "C", "value": 75},
                        ],
                    },
                    {"id": "SN2", "serial": None, "channels": [{"id": "1", "number": None, "label": None}]},
                ]
            }

    async def request(self, method, url, *, headers):
        requests.append((method, url, headers["authorization"]))
        return Response()

    monkeypatch.setattr(probe.ClientSession, "request", request)
    readings = asyncio.run(probe.gather_readings(" test-key "))
    assert requests == [("get", "https://cloud.thermoworks.com/api/v1/devices", "Bearer test-key")]
    row, channels = readings[0]
    assert row == {
        "serial": "SN1",
        "label": "Signals",
        "type": "signals",
        "num_channels": 3,
        "channel_labels": {"TWC0": "Pink", "TWC2": "Purple"},
    }
    assert channels[1].value == 75
    assert channels[2] is None
    assert channels[3].value == 212
    assert readings[1][0]["serial"] == "SN2"
    assert readings[1][0]["channel_labels"] == {"TWC0": "Channel 1"}


def test_poll_once_matches_device_and_channel_not_response_order():
    class FakeClient:
        async def get_devices(self):
            return [
                Device(device_id="other", channels=[_channel(1, 999)]),
                Device(device_id="SN1", channels=[_channel(3, 55), _channel(1, 90)]),
            ]

    result = asyncio.run(probe.poll_once(FakeClient(), "SN1", 3))
    assert result[1].value == 90
    assert result[2] is None
    assert result[3].value == 55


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
        device_serial="SN1",
        num_probes=1,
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
    reader.num_probes = 1
    reader.port_map = {"TWC0": "Grill"}
    reader.primary_port = "TWC0"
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
    assert device.get_channel_celsius(1) is None
    cloud_poll.poll()
    assert device.get_channel_celsius(1) == 100.0
    assert device.status["last_poll_time"] == "2026-09-08T00:00:00+00:00"
    clock.monotonic_s = 130.0
    assert device.get_channel_celsius(1) == 100.0
    clock.monotonic_s = 130.001
    assert device.get_channel_celsius(1) is None
    clock.monotonic_s = 99.999
    assert device.get_channel_celsius(1) is None


def test_cloud_outage_does_not_revive_cache_on_wall_rollback(cloud_poll):
    cloud_poll.poll()
    cloud_poll.clock.monotonic_s = 120.0
    cloud_poll.client.response = RuntimeError("network unavailable")
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(1) == 100.0
    cloud_poll.clock.monotonic_s = 130.001
    cloud_poll.clock.wall -= timedelta(seconds=3600)
    assert cloud_poll.device.get_channel_celsius(1) is None
    assert cloud_poll.reader.read_all_ports({})["primary"]["Grill"] is None


def test_cloud_wall_forward_step_does_not_expire_fresh_receipt(cloud_poll):
    cloud_poll.poll()
    cloud_poll.clock.wall += timedelta(seconds=3600)
    cloud_poll.clock.monotonic_s = 130.0
    assert cloud_poll.device.get_channel_celsius(1) == 100.0
    assert cloud_poll.reader.read_all_ports({})["primary"]["Grill"] == 100.0
    cloud_poll.clock.monotonic_s = 130.001
    assert cloud_poll.device.get_channel_celsius(1) is None


def test_missing_channel_does_not_renew_receipt(cloud_poll):
    cloud_poll.poll()
    cloud_poll.clock.monotonic_s = 120.0
    cloud_poll.client.response = None
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(1) == 100.0
    cloud_poll.clock.monotonic_s = 130.001
    assert cloud_poll.device.get_channel_celsius(1) is None


def test_successful_none_temperature_replaces_prior_value(cloud_poll):
    cloud_poll.poll()
    cloud_poll.client.response = types.SimpleNamespace(value=None, units="C")
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(1) is None


def test_stop_and_restart_require_new_cloud_receipt(cloud_poll, monkeypatch):
    cloud_poll.poll()
    cloud_poll.device.stop()
    assert cloud_poll.device.get_channel_celsius(1) is None
    monkeypatch.setattr(cloud_poll.device, "_run_loop", lambda stop_event: None)
    cloud_poll.device.start()
    assert cloud_poll.device.get_channel_celsius(1) is None
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(1) == 100.0
    cloud_poll.device.start()
    assert cloud_poll.device.get_channel_celsius(1) is None
    cloud_poll.device.stop()


def test_clock_invalidation_discards_cached_and_inflight_receipts(cloud_poll):
    cloud_poll.poll()
    cloud_poll.reader.invalidate_clock_domain()
    assert cloud_poll.reader.read_all_ports({})["primary"]["Grill"] is None
    cloud_poll.client.before_response = cloud_poll.reader.invalidate_clock_domain
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(1) is None
    cloud_poll.client.before_response = None
    cloud_poll.poll()
    assert cloud_poll.device.get_channel_celsius(1) == 100.0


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
    assert cloud_poll.device.get_channel_celsius(1) == 500.0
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
    assert cloud_poll.device.get_channel_celsius(1) is None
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
    assert cloud_poll.device.get_channel_celsius(1) is None
    cloud_poll.device.stop()


def test_receipt_age_starts_when_response_arrives(cloud_poll):
    def delay_response():
        cloud_poll.clock.monotonic_s = 120.0

    cloud_poll.client.before_response = delay_response
    cloud_poll.poll()
    cloud_poll.clock.monotonic_s = 150.0
    assert cloud_poll.device.get_channel_celsius(1) == 100.0
    cloud_poll.clock.monotonic_s = 150.001
    assert cloud_poll.device.get_channel_celsius(1) is None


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
    assert cloud_poll.device.get_channel_celsius(1) is None


def test_missing_api_key_does_not_attempt_password_login():
    device = probe.ThermoworksCloudDevice("", "SN1", 1, 30)
    device.start()
    assert not device.status["connected"]
    assert "API key" in device.status["last_error"]
    assert device.get_channel_celsius(1) is None


def test_start_spawns_thread_and_populates_cache(cloud_poll, monkeypatch):
    device = cloud_poll.device

    async def wait_until_stopped(delay):
        device._stop_event.wait(timeout=2)

    monkeypatch.setattr(probe.asyncio, "sleep", wait_until_stopped)
    device.start()
    try:
        assert _wait_for(lambda: device.get_channel_celsius(1)) == pytest.approx(100.0)
    finally:
        device.stop()


def test_init_device_wires_config_into_thermoworks_cloud_device(monkeypatch):

    captured = {}

    class FakeDevice:
        def __init__(self, api_key, device_serial, num_probes, poll_interval):
            captured["args"] = (api_key, device_serial, num_probes, poll_interval)

        def start(self):
            captured["started"] = True

    monkeypatch.setattr(probe, "ThermoworksCloudDevice", FakeDevice)

    read_probes = probe.ReadProbes.__new__(probe.ReadProbes)
    device_info = {
        "config": {
            "api_key": "example-key",
            "device_serial": "SN1",
            "num_probes": "4",
            "poll_interval": "45",
        }
    }
    read_probes.api_key = device_info["config"]["api_key"]
    read_probes.device_serial = device_info["config"]["device_serial"]
    read_probes.num_probes = int(device_info["config"]["num_probes"])
    read_probes.poll_interval = int(device_info["config"]["poll_interval"])

    read_probes._init_device()

    assert captured["args"] == ("example-key", "SN1", 4, 45)
    assert captured["started"] is True


def test_read_all_ports_maps_port_name_to_channel_and_respects_num_probes(monkeypatch):

    class FakeDevice:
        def __init__(self):
            self.readings = {1: 35.0, 3: 77.0}  # TWC0 -> channel 1, TWC2 -> channel 3

        def get_channel_celsius(self, channel_number):
            return self.readings.get(channel_number)

    read_probes = probe.ReadProbes.__new__(probe.ReadProbes)
    read_probes.units = "F"
    read_probes.num_probes = 3
    read_probes.device = FakeDevice()
    # Deliberately skip TWC1 to prove channel# comes from the port name, not
    # from enumerate() position.
    read_probes.port_map = {"TWC0": "Grill", "TWC2": "Food1", "TWC7": "Extra"}
    read_probes.primary_port = "TWC0"
    read_probes.food_ports = ["TWC2", "TWC7"]
    read_probes.aux_ports = []
    read_probes.output_data = {
        "primary": {"Grill": -999},
        "food": {"Food1": -999, "Extra": -999},
        "aux": {},
        "tr": {"Grill": -999, "Food1": -999, "Extra": -999},
    }

    result = read_probes.read_all_ports(read_probes.output_data)

    assert result["primary"]["Grill"] == read_probes._to_fahrenheit(35.0)
    assert result["food"]["Food1"] == read_probes._to_fahrenheit(77.0)
    assert result["tr"]["Grill"] == 0
    assert result["tr"]["Food1"] == 0
    # TWC7 -> channel 8, which is beyond num_probes=3, so it's skipped
    # entirely and its pre-existing sentinel value is untouched.
    assert result["food"]["Extra"] == -999
    assert result["tr"]["Extra"] == -999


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
    read_probes.device_serial = "SN1"
    read_probes.num_probes = 1
    read_probes.poll_interval = 30
    read_probes._init_device()

    read_probes.close()

    assert calls == ["start", "stop"]
