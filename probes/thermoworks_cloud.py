"""ThermoWorks Cloud API discovery and background temperature polling.

The wizard saves the selected device ID and port labels. TWC0 through TWC7
always represent physical channels 1 through 8, independent of cloud labels
and response order. Probe reads never block on the network.
"""

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

from aiohttp import ClientSession, ClientTimeout
from thermoworks_cloud import ApiAuthenticationError, RateLimitError, ThermoworksClient

from probes.base import ProbeInterface

_API_URL = "https://cloud.thermoworks.com/api"
_TIMEOUT = ClientTimeout(total=15)
_KEY_REQUIRED = "Enter a ThermoWorks Cloud API key in the probe configuration."


def _channels(device):
    """Use channel identity, never array order. RFX channel 0 is computed."""
    channels = {}
    for channel in device.channels or ():
        number = channel.number if channel.number is not None else channel.id
        if number and number.isdecimal() and 1 <= (index := int(number)) <= 8:
            channels[index] = channel
    return channels


async def poll_once(client, device_serial, num_probes):
    for device in await client.get_devices():
        if (device.device_id or device.serial) == device_serial:
            channels = _channels(device)
            return {n: channels.get(n) for n in range(1, num_probes + 1)}
    raise LookupError("Configured ThermoWorks device not found")


async def gather_readings(api_key):
    """A single rate-limited request supplies all devices and their probes."""
    if not api_key.strip():
        raise ValueError(_KEY_REQUIRED)
    async with ClientSession(timeout=_TIMEOUT) as session:
        devices = await ThermoworksClient(session, api_key.strip(), _API_URL).get_devices()

    readings = []
    for device in devices:
        serial = device.device_id or device.serial
        channels = _channels(device)
        if not serial or not channels:
            continue
        count = max(channels)
        labels = {f"TWC{n - 1}": (channels[n].label or "").strip() or f"Channel {n}" for n in sorted(channels)}
        row = {
            "serial": serial,
            "label": device.label or device.device_name or serial,
            "type": device.type or "",
            "num_channels": count,
            "channel_labels": labels,
        }
        readings.append((row, {n: channels.get(n) for n in range(1, count + 1)}))
    return readings


async def discover(api_key):
    return [row for row, _ in await gather_readings(api_key)]


_STALE_MULTIPLIER = 3  # a cached channel reading is considered stale (-> None)
# after this many missed poll intervals


def _channel_to_celsius(data):
    if data.value is None or data.units not in ("F", "C"):
        return None
    value = float(data.value)
    if data.units == "F":
        return (value - 32) * 5 / 9
    return value


class ThermoworksCloudDevice:
    """Owns process-local channel receipts populated by a background poll thread."""

    def __init__(
        self,
        api_key,
        device_serial,
        num_probes,
        poll_interval,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.api_key = api_key.strip()
        self.device_serial = device_serial
        self.num_probes = num_probes
        self.poll_interval = poll_interval
        self.logger = logging.getLogger("control")

        self._monotonic = monotonic
        self._cache: dict[int, tuple[float | None, float]] = {}
        self._cache_generation = 0
        self._lock = threading.Lock()
        self.status = {"connected": False, "last_error": None, "last_poll_time": None}

        self._thread = None
        self._stop_event = threading.Event()

    def get_channel_celsius(self, channel_number):
        with self._lock:
            entry = self._cache.get(channel_number)
            if entry is None:
                return None
            celsius, received_monotonic_s = entry
            age_s = self._monotonic() - received_monotonic_s
            if age_s < 0 or age_s > self.poll_interval * _STALE_MULTIPLIER:
                return None
            return celsius

    def get_status(self):
        return self.status

    def start(self):
        with self._lock:
            self._stop_event.set()
            self._stop_event = threading.Event()
            self._cache.clear()
            self._cache_generation += 1
            stop_event = self._stop_event
        if not self.api_key:
            self.status.update(connected=False, last_error=_KEY_REQUIRED)
            return
        self._thread = threading.Thread(target=self._run_loop, args=(stop_event,), daemon=True)
        self._thread.start()

    def stop(self):
        """Signal the background poll loop to exit and join its thread.

        The loops in _main() check their own stop event, so a restarted device
        cannot revive an old poll loop or admit its pending response.
        """
        with self._lock:
            self._stop_event.set()
            self._cache.clear()
            self._cache_generation += 1
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2)

    def invalidate_cache(self) -> None:
        """Discard receipts, including any response already in flight."""
        with self._lock:
            self._cache.clear()
            self._cache_generation += 1

    def _run_loop(self, stop_event: threading.Event):
        asyncio.run(self._main(stop_event))

    async def _main(self, stop_event: threading.Event | None = None):
        if stop_event is None:
            stop_event = self._stop_event
        while not stop_event.is_set():
            try:
                async with ClientSession(timeout=_TIMEOUT) as session:
                    client = ThermoworksClient(session, self.api_key, _API_URL)
                    while not stop_event.is_set():
                        with self._lock:
                            cache_generation = self._cache_generation
                        channels = await poll_once(client, self.device_serial, self.num_probes)
                        with self._lock:
                            if not stop_event.is_set() and cache_generation == self._cache_generation:
                                received_monotonic_s = self._monotonic()
                                now = datetime.now(UTC)
                                for channel, data in channels.items():
                                    if data is not None:
                                        failed = data.probe_failed or data.enabled is False or data.status == "NO PROBE"
                                        value = None if failed else _channel_to_celsius(data)
                                        self._cache[channel] = (value, received_monotonic_s)
                                self.status.update(connected=True, last_error=None, last_poll_time=now.isoformat())
                        await asyncio.sleep(self.poll_interval)
            except Exception as exc:
                delay = max(self.poll_interval, 60)
                if isinstance(exc, ApiAuthenticationError):
                    message = "ThermoWorks Cloud rejected the API key."
                elif isinstance(exc, RateLimitError):
                    message = "ThermoWorks Cloud rate limit exceeded."
                    delay = max(delay, exc.retry_after or 0)
                elif isinstance(exc, LookupError):
                    message = "ThermoWorks device not found. Select it again in probe configuration."
                else:
                    message = f"Could not read ThermoWorks Cloud ({type(exc).__name__})."
                self.status.update(connected=False, last_error=message)
                self.logger.error("thermoworks_cloud: %s", message)
                await asyncio.sleep(delay)


class ReadProbes(ProbeInterface):
    def __init__(self, probe_info, device_info, units):
        config = device_info["config"]
        self.api_key = config.get("api_key", "")
        self.device_serial = config.get("device_serial", "")
        self.num_probes = int(config.get("num_probes", 0))
        self.poll_interval = max(15, int(config.get("poll_interval", 30)))
        super().__init__(probe_info, device_info, units)

    def _init_device(self):
        self.time_delay = 0
        self.device = ThermoworksCloudDevice(self.api_key, self.device_serial, self.num_probes, self.poll_interval)
        self.device.start()

    def close(self):
        """Stop the background poll loop. Its thread holds a reference back to
        the device, so a probe-map rebuild that only dropped this instance would
        leave it polling the cloud API forever."""
        self.device.stop()

    def invalidate_clock_domain(self) -> None:
        super().invalidate_clock_domain()
        self.device.invalidate_cache()

    def read_all_ports(self, output_data):
        for port in self.port_map:
            channel_number = int(port.replace("TWC", "")) + 1
            if channel_number > self.num_probes:
                continue  # unused port beyond this device's discovered channel count

            celsius = self.device.get_channel_celsius(channel_number)
            output_value = celsius if self.units == "C" else self._to_fahrenheit(celsius)

            self.output_data["tr"][self.port_map[port]] = 0  # resistance NA

            if port == self.primary_port:
                self.output_data["primary"][self.port_map[port]] = output_value
            elif port in self.food_ports:
                self.output_data["food"][self.port_map[port]] = output_value
            elif port in self.aux_ports:
                self.output_data["aux"][self.port_map[port]] = output_value

        return self.output_data
