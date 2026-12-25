"""ThermoWorks Cloud API discovery and background temperature polling.

One account poll retrieves all devices. Port identities are independent of
display names, device order and channel order. Probe reads never block on I/O.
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
    # PiFire uses ":" to separate device and port, while device IDs can be
    # MAC addresses. Encode both parts injectively without reserved characters.
    device_id = device.device_id or device.serial
    if not device_id:
        return
    prefix = f"TWC_{device_id.encode().hex()}_"
    for channel in device.channels or ():
        channel_id = channel.id or channel.number
        if channel_id and channel.units in (None, "C", "F"):
            yield prefix + channel_id.encode().hex(), channel


async def poll_once(client):
    return {port: channel for device in await client.get_devices() for port, channel in _channels(device)}


async def gather_readings(api_key):
    """Fetch the full account once, including nested channels and RFX channel zero."""
    if not api_key.strip():
        raise ValueError(_KEY_REQUIRED)
    async with ClientSession(timeout=_TIMEOUT) as session:
        return await ThermoworksClient(session, api_key.strip(), _API_URL).get_devices()


def _channel_name(device, channel):
    name = (channel.label or "").strip()
    kind = (channel.type or "").strip()
    if kind.lower() == "computed":
        if (device.device_name or "").strip().lower() == "rfx meat" and name in ("", "PROBE"):
            return "Coldest sensor"
        return name or "Internal"
    if name:
        return name
    number = channel.number or channel.id
    if kind.lower() == "rfx meat sensor":
        return f"Sensor {number}"
    return kind or f"Channel {number}"


async def discover(api_key):
    rows = []
    for device in await gather_readings(api_key):
        serial = device.device_id or device.serial
        label = (device.label or "").strip() or device.device_name or serial
        labels = {}
        legacy_ports = {}
        for port, channel in _channels(device):
            labels[port] = f"{label} — {_channel_name(device, channel)}"
            # Only old per-device settings used numbered TWC0..TWC7 ports.
            number = channel.number or channel.id
            if number.isdecimal() and 1 <= int(number) <= 8:
                legacy_ports[f"TWC{int(number) - 1}"] = port
        if labels:
            rows.append(
                {
                    "serial": serial,
                    "legacy_serial": device.serial or serial,
                    "label": label,
                    "channel_labels": labels,
                    "legacy_ports": legacy_ports,
                }
            )
    return rows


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
        poll_interval,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.api_key = api_key.strip()
        self.poll_interval = poll_interval
        self.logger = logging.getLogger("control")

        self._monotonic = monotonic
        self._cache: dict[str, tuple[float | None, float]] = {}
        self._cache_generation = 0
        self._lock = threading.Lock()
        self.status = {"connected": False, "last_error": None, "last_poll_time": None}

        self._thread = None
        self._stop_event = threading.Event()

    def get_channel_celsius(self, port):
        with self._lock:
            entry = self._cache.get(port)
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
                        channels = await poll_once(client)
                        with self._lock:
                            if not stop_event.is_set() and cache_generation == self._cache_generation:
                                received_monotonic_s = self._monotonic()
                                now = datetime.now(UTC)
                                for port, data in channels.items():
                                    failed = data.probe_failed or data.enabled is False or data.status == "NO PROBE"
                                    value = None if failed else _channel_to_celsius(data)
                                    self._cache[port] = (value, received_monotonic_s)
                                self.status.update(connected=True, last_error=None, last_poll_time=now.isoformat())
                        await asyncio.sleep(self.poll_interval)
            except Exception as exc:
                delay = max(self.poll_interval, 60)
                if isinstance(exc, ApiAuthenticationError):
                    message = "ThermoWorks Cloud rejected the API key."
                elif isinstance(exc, RateLimitError):
                    message = "ThermoWorks Cloud rate limit exceeded."
                    delay = max(delay, exc.retry_after or 0)
                else:
                    message = f"Could not read ThermoWorks Cloud ({type(exc).__name__})."
                self.status.update(connected=False, last_error=message)
                self.logger.error("thermoworks_cloud: %s", message)
                await asyncio.sleep(delay)


class ReadProbes(ProbeInterface):
    def __init__(self, probe_info, device_info, units):
        config = device_info["config"]
        self.api_key = config.get("api_key", "")
        self.poll_interval = max(15, int(config.get("poll_interval", 30)))
        super().__init__(probe_info, device_info, units)

    def _init_device(self):
        self.time_delay = 0
        self.device = ThermoworksCloudDevice(self.api_key, self.poll_interval)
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
            celsius = self.device.get_channel_celsius(port)
            output_value = celsius if self.units == "C" else self._to_fahrenheit(celsius)

            self.output_data["tr"][self.port_map[port]] = 0  # resistance NA

            if port == self.primary_port:
                self.output_data["primary"][self.port_map[port]] = output_value
            elif port in self.food_ports:
                self.output_data["food"][self.port_map[port]] = output_value
            elif port in self.aux_ports:
                self.output_data["aux"][self.port_map[port]] = output_value

        return self.output_data
