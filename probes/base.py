"""
*****************************************
PiFire Probes Base Module
*****************************************

Description:
  This module serves as a base module for the probe devices.

"""

"""
*****************************************
 Imported Libraries
*****************************************
"""

import logging
import math
import os
import time
from collections.abc import Mapping

# find_i2c_bus lives in the shared factory; re-export so existing
# `from probes.base import find_i2c_bus` imports keep working.
from common.i2c_bus import find_i2c_bus  # noqa: F401  # public re-export
from probes.kalman import TempKalman
from probes.thermocouple_health import ThermocoupleHealthReport
from probes.thermocouple_inference import ThermocoupleJunctionSample

#: Per-reading Kalman tracing, OFF even at DEBUG. The dedup in apply_filters
#: only suppresses an unchanged line, and a live probe changes every tick, so
#: on real hardware this emitted a record per probe per tick and buried every
#: other debug message. Set PIFIRE_KALMAN_DEBUG=1 to get it back while working
#: on the filter itself.
KALMAN_DEBUG = os.environ.get("PIFIRE_KALMAN_DEBUG", "").strip().lower() not in ("", "0", "false", "no")

"""
*****************************************
 SPI Bus Helpers
*****************************************
"""

# Stored chip-select value -> board pin attribute name. The wizard stores the
# `list_values` entry, which for this field is the BCM name 'GPIOn'; the 'Dn'
# Adafruit name is accepted too so a legacy stored value or an in-code default
# still resolves. 'GPIO6' and 'D6' are the same physical pin (board.D6).
_SPI_CS_BOARD_PINS = {}
for _spi_cs_n in (2, 3, 4, 5, 6, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27):
    _SPI_CS_BOARD_PINS[f"GPIO{_spi_cs_n}"] = f"D{_spi_cs_n}"
    _SPI_CS_BOARD_PINS[f"D{_spi_cs_n}"] = f"D{_spi_cs_n}"
del _spi_cs_n

# Cache of opened MCP2210 bridges, keyed by serial. A USB-HID handle can be
# opened only once, so every probe on the same bridge must share one instance.
_MCP2210_CACHE = {}


def resolve_mcp2210(serial=None):
    """
    Open (and cache) a single MCP2210 USB-to-SPI bridge per serial and return
    the shared instance. The MCP2210 HID handle can be opened only once, so
    probes sharing a bridge must share one instance; the cache guarantees that.
    serial=None or '' selects the first MCP2210 by VID/PID (0x04D8/0x00DE) and is
    cached under one canonical key.
    """
    key = serial or ""  # None and '' both mean "the first/only bridge"
    if key not in _MCP2210_CACHE:
        from grillplat.mcp2210 import MCP2210

        _MCP2210_CACHE[key] = MCP2210(serial=serial or None)
    return _MCP2210_CACHE[key]


def _gp_index(cs):
    """
    Parse an MCP2210 GPIO chip-select spec to an int 0-8. Accepts 0-8, 'GP3', or
    'GPIO3'. Raises ValueError for anything else, so a misconfigured CS fails
    clearly rather than driving the wrong pin.
    """
    text = str(cs).strip().upper()
    if text.startswith("GPIO"):
        text = text[4:]
    elif text.startswith("GP"):
        text = text[2:]
    if not text.isdigit():
        raise ValueError(f"Invalid MCP2210 chip-select {cs!r}; expected GP0-GP8")
    index = int(text)
    if not 0 <= index <= 8:
        raise ValueError(f"MCP2210 chip-select out of range: {cs!r} (GP0-GP8)")
    return index


def resolve_spi_bus(config, default_cs):
    """
    Build the (spi, chip_select) pair for an SPI probe from its config dict.
      spi_bus_kind 'basic'   -> board.SPI() + digitalio.DigitalInOut(board pin)
      spi_bus_kind 'mcp2210' -> shared MCP2210.spi + mcp.digital_inout(GP index)
    Reads standardized keys: spi_bus_kind (default 'basic'), cs (default
    `default_cs`), mcp2210_serial (default ''). Returns objects ready for an
    adafruit_bus_device / SPIDevice-based sensor constructor. Raises ValueError
    on an unknown spi_bus_kind or an unknown board chip-select. board/digitalio
    are imported lazily so this module imports without Blinka present.
    """
    kind = config.get("spi_bus_kind", "basic")
    cs = config.get("cs", default_cs)
    if kind == "mcp2210":
        mcp = resolve_mcp2210(config.get("mcp2210_serial") or None)
        return mcp.spi, mcp.digital_inout(_gp_index(cs))
    if kind == "basic":
        import board
        import digitalio

        try:
            pin_attr = _SPI_CS_BOARD_PINS[cs]
        except KeyError:
            raise ValueError(f"Unknown SPI chip-select {cs!r} for native board.SPI()")
        return board.SPI(), digitalio.DigitalInOut(getattr(board, pin_attr))
    raise ValueError(f'Unknown spi_bus_kind {kind!r}; expected "basic" or "mcp2210"')


"""
*****************************************
 Class Definitions
*****************************************
"""


class ProbeInterface:
    # Whether ProbesMain.read_probes() applies each port's Kalman filter to this
    # device's output. Real sensor modules leave this True; virtual/derived probes
    # (which aggregate other, already-filtered probes) set it False to avoid
    # double-filtering and adding control-loop lag.
    applies_kalman = True

    # Some hardware devices intermittently fail their first initialization and
    # need a reinit, so _init_device() is retried up to this many times before
    # the failure is allowed to propagate. Delay (seconds) lets the hardware
    # settle between attempts.
    device_init_retries = 5
    device_init_retry_delay = 0.5

    def __init__(self, probe_info, device_info, units):
        self.logger = logging.getLogger("control")
        self.units = units
        self.device_info = device_info
        if self.device_info["config"].get("transient", "False") == "True":
            self.transient = True
        else:
            self.transient = False
        self.remap_ports(probe_info)
        self._init_device_with_retries()

    def remap_ports(self, probe_info):
        """Change logical ports between samples without touching the hardware."""
        old_map = getattr(self, "port_map", {})
        old_profiles = getattr(self, "probe_profiles", {})
        self.set_profiles(probe_info)
        self._build_port_map(probe_info)
        self._build_output_data(probe_info)
        retained = {}
        for port, label in self.port_map.items():
            if old_map.get(port) == label and old_profiles[port] == self.probe_profiles[port]:
                self.probe_profiles[port] = old_profiles[port]
                retained[port] = self.port_filters[port]
        self._build_ports(retained)
        self.primary_port = None
        self.food_ports = []
        self.aux_ports = []
        self._discover_port_types(probe_info)

    def _init_device(self):
        self.time_delay = 0
        self.device = FakeDevice(self.port_map, self.primary_port, self.units)

    def _init_device_with_retries(self):
        """Initialize the hardware device, retrying on failure.

        Some devices intermittently fail their first init and need a reinit,
        so attempt _init_device() up to device_init_retries times before giving
        up and re-raising the last exception.
        """
        device_name = self.device_info.get("device", "unknown")
        last_exception = None
        for attempt in range(1, self.device_init_retries + 1):
            try:
                self._init_device()
                if attempt > 1:
                    self.logger.info(f'Device "{device_name}" initialized on attempt {attempt}.')
                return
            except Exception as exception:
                last_exception = exception
                self.logger.warning(
                    f'Device "{device_name}" init attempt {attempt} of {self.device_init_retries} failed: {exception}'
                )
                if attempt < self.device_init_retries:
                    time.sleep(self.device_init_retry_delay)
        self.logger.error(f'Device "{device_name}" failed to initialize after {self.device_init_retries} attempts.')
        raise last_exception

    def _discover_port_types(self, probe_info):
        """Find attached ports and identify their types"""
        for probe in probe_info:
            if probe["device"] == self.device_info["device"]:
                if probe["type"] == "Primary":
                    self.primary_port = probe["port"]
                if probe["type"] == "Food":
                    self.food_ports.append(probe["port"])
                if probe["type"] == "Aux":
                    self.aux_ports.append(probe["port"])

    def _build_port_map(self, probe_info):
        """Build port mapping"""
        self.port_map = {}
        for port in self.device_info["ports"]:
            for probe in probe_info:
                if (probe["device"] == self.device_info["device"]) and (probe["port"] == port):
                    self.port_map[port] = probe["label"]

    def _build_output_data(self, probe_info):
        """Build output data structure for probes"""
        self.output_data = {"primary": {}, "food": {}, "aux": {}, "tr": {}}
        for probe in probe_info:
            if probe["device"] == self.device_info["device"]:
                if probe["type"] == "Primary":
                    self.output_data["primary"][probe["label"]] = 0
                elif probe["type"] == "Food":
                    self.output_data["food"][probe["label"]] = 0
                elif probe["type"] == "Aux":
                    self.output_data["aux"][probe["label"]] = 0
        """ Build output data structure for Tr tuning data """
        for port in self.port_map:
            self.output_data["tr"][self.port_map[port]] = 0

    def _build_ports(self, retained=None):
        """Build filters only for new or remapped ports."""
        self.port_filters = retained if retained is not None else {}
        for port in self.port_map:
            if port not in self.port_filters:
                self.port_filters[port] = TempKalman(units=self.units)

    def _read_indexed_ports(self, values, units):
        """BLE frames use physical channel order, even when a port is unmapped."""
        for index, port in enumerate(self.device_info["ports"]):
            if port not in self.port_map:
                continue
            value = values[index] if values is not None and index < len(values) else None
            if units != self.units:
                value = self._to_celsius(value) if units == "F" else self._to_fahrenheit(value)
            label = self.port_map[port]
            self.output_data["tr"][label] = 0
            if port == self.primary_port:
                self.output_data["primary"][label] = value
            elif port in self.food_ports:
                self.output_data["food"][label] = value
            elif port in self.aux_ports:
                self.output_data["aux"][label] = value
        return self.output_data

    def _temp_to_resistance(self, temp, probe_profile):
        """
        Determine the resistance value Tr for the port.
        Prototype uses the temperature and probe profile to determine the Tr value.
        """
        A = probe_profile["A"]
        B = probe_profile["B"]
        C = probe_profile["C"]

        try:
            if self.units == "F":
                tempK = ((temp - 32) * (5 / 9)) + 273.15
            else:
                tempK = temp + 273.15

            """
			 https://en.wikipedia.org/wiki/Steinhart%E2%80%93Hart_equation
			 Inverse of the equation, to determine Tr = Resistance Value of the thermistor
			"""

            x = (1 / (2 * C)) * (A - (1 / tempK))

            y = math.sqrt(math.pow((B / (3 * C)), 3) + math.pow(x, 2))

            Tr = math.exp(((y - x) ** (1 / 3)) - ((y + x) ** (1 / 3)))
        except:
            Tr = 0

        return Tr

    def _voltage_to_temp(self, voltage, probe_profile, port=None):
        if voltage == None:
            """ Transient probe detected. """
            return None, 0

        """ Check to make sure voltage is between 0V and Vs defined in profile, plus some guard band """
        if (voltage > 0) and (voltage <= ((probe_profile["Vs"] * 1000) * 1.01)):
            """
				Voltage at the divider (i.e. input to the ADC)
			"""
            Vo = voltage / 1000  # mV to V of ADC (at the divider)

            """
			Thermistor Resistor Value Ohms (R1)
			 R1 = ( (Vin * R2) - (Vout * R2) ) / Vout
			 Tr = ((probe_profile['Vs'] * probe_profile['Rd']) - (Vo * probe_profile['Rd'])) / Vo
			 R2 = ( Vout * R1 ) / ( Vin - Vout )
			"""

            if Vo < probe_profile["Vs"]:
                Tr = (Vo * probe_profile["Rd"]) / (probe_profile["Vs"] - Vo)
            else:
                Tr = (Vo * probe_profile["Rd"]) / (0.001)

            """ Coefficient a, b, & c values """
            a = probe_profile["A"]
            b = probe_profile["B"]
            c = probe_profile["C"]

            """
		    Steinhart Hart Equation
			 1/T = A + B(ln(R)) + C(ln(R))^3
			 T = 1/(a + b[ln(ohm)] + c[ln(ohm)]^3)
			"""
            lnohm = math.log(Tr)  # ln(ohms)

            t1 = b * lnohm  # b[ln(ohm)]

            t2 = c * math.pow(lnohm, 3)  # c[ln(ohm)]^3

            tempK = 1 / (a + t1 + t2)  # calculate temperature in Kelvin

            tempC = tempK - 273.15  # Kelvin to Celsius

            tempF = tempC * (9 / 5) + 32  # Celsius to Farenheit

            """ Check bounds for realistic temperature values (ex. 0-600F, 0-314C), else report 0 """
            if (tempF < 0) or (tempF > 600):
                tempF = 0
            if (tempC < 0) or (tempC > 314):
                tempC = 0

        else:
            tempF = 0.0
            tempC = 0.0
            Tr = 0
            error_event = (
                f"An error occurred reading the voltage from device: {self.device_info['device']}, "
                f"port: {port}. The voltage read {(voltage / 1000):,.2f}V ({voltage}mV) "
                f"was outside the expected range of 0mV to {probe_profile['Vs']}V.  This usually means that "
                f"the voltage reference is set too low in the probe device configuration.  To fix this issue, "
                f"please set the voltage reference to a value greater than {(voltage / 1000):,.2f}V in the configuration wizard."
            )
            self.logger.debug(error_event)

        if self.units == "F":
            return tempF, round(Tr)  # Return Calculated Temperature and Thermistor Value in Ohms
        else:
            return tempC, round(Tr)  # Return Calculated Temperature and Thermistor Value in Ohms

    def read_all_ports(self, output_data):
        port_values = {}

        for port in self.port_map:
            """ Read Ports from Device """
            port_values[port] = self.device.read_voltage(port)

            """ Convert Voltage to Temperature and Tr """
            try:
                port_values[port], self.output_data["tr"][self.port_map[port]] = self._voltage_to_temp(
                    port_values[port], self.probe_profiles[port], port=port
                )
            except ArithmeticError, KeyError, TypeError, ValueError:
                # An empty or invalid food calibration on a shared ADC must
                # not discard the board's independent pit temperature.
                if port not in self.food_ports:
                    raise
                port_values[port] = None
                self.output_data["tr"][self.port_map[port]] = 0

            """ Store the raw temperature; Kalman filtering is applied centrally in
			ProbesMain.read_probes() via apply_filters() so every probe module gets it. """
            if port == self.primary_port:
                self.output_data["primary"][self.port_map[port]] = port_values[port]
            elif port in self.food_ports:
                self.output_data["food"][self.port_map[port]] = port_values[port]
            elif port in self.aux_ports:
                self.output_data["aux"][self.port_map[port]] = port_values[port]

            if self.time_delay:
                time.sleep(self.time_delay)  # Time delay, if needed for single-shot mode on some ADC's

        return self.output_data

    def apply_filters(self, output_data):
        """Apply each port's Kalman filter to this device's raw temperature output,
        in place, and (at DEBUG) log the raw reading vs. filtered output and filter
        state. Called by ProbesMain.read_probes() after read_all_ports() so filtering
        is uniform across every probe module (each module's read_all_ports stores raw
        temperatures). Skipped for devices with applies_kalman = False."""
        if not self.applies_kalman:
            return output_data

        # Remember the last DEBUG line emitted per port so a steady probe doesn't
        # flood the log every tick -- only log when the line actually changes.
        if not hasattr(self, "_last_kalman_log"):
            self._last_kalman_log = {}

        for port, label in self.port_map.items():
            if port == self.primary_port:
                group = "primary"
            elif port in self.food_ports:
                group = "food"
            elif port in self.aux_ports:
                group = "aux"
            else:
                continue
            if label not in output_data[group]:
                continue

            raw = output_data[group][label]
            kalman = self.port_filters[port]
            output_value = kalman.update(raw)  # None passes through
            output_data[group][label] = output_value

            if KALMAN_DEBUG and self.logger.isEnabledFor(logging.DEBUG):
                msg = (
                    f"Kalman[{label}] raw={raw} output={output_value} "
                    f"est={round(kalman.x, 2) if kalman.x is not None else None} "
                    f"rate={round(kalman.v, 3)}/s outlier={kalman.outlier} none_streak={kalman.none_streak}"
                )
                if msg != self._last_kalman_log.get(port):
                    self.logger.debug(msg)
                    self._last_kalman_log[port] = msg

        return output_data

    def close(self):
        """Release whatever this device owns; called by
        ProbesMain._close_probe_devices() before the device list is rebuilt.

        A no-op by default, and correctly so for most modules: a virtual/derived
        probe owns nothing, and the I2C and SPI bus objects handed to the
        Adafruit-based modules are process-global and cached on purpose
        (common.i2c_bus.open_i2c_bus, probes.base.resolve_mcp2210) -- every
        device on one physical bus shares one handle, so no single device may
        close it. Modules that DO own a per-instance resource (a spidev fd, an
        smbus2 fd, a BLE connection, a polling thread) override this.

        Overriding rather than duck-typing at the call site is deliberate: the
        underlying teardown is spelled differently per library (close(), stop(),
        disconnect()), and the base declaration is what makes "this device owns
        nothing" an answer rather than an omission.

        Implementations must be idempotent and must not raise for a device that
        never finished initializing; the caller isolates failures, but a probe
        that cannot be closed still leaks.
        """
        return

    def update_units(self, units):
        self.units = "C" if units == "C" else "F"
        self._init_device_with_retries()

    def set_profiles(self, probe_info):
        """Set the probe profile for each of the probes."""
        profiles = {}
        for port in self.device_info["ports"]:
            for probe in probe_info:
                if probe["device"] == self.device_info["device"] and probe["port"] == port:
                    profiles[port] = {
                        **probe["profile"],
                        "Rd": int(self.device_info["config"].get(port + "_rd", 10000)),
                        "Vs": float(self.device_info["config"].get("voltage_ref", 3.28)),
                    }
        self.probe_profiles = profiles

    def get_port_map(self):
        return self.port_map

    def get_thermocouple_health(self) -> dict[str, ThermocoupleHealthReport]:
        return {}

    def get_thermocouple_samples(self) -> Mapping[str, ThermocoupleJunctionSample]:
        return {}

    def invalidate_acquisition_history(self) -> None:
        """Discard filter history without revoking independently acquired receipts."""
        for kalman in self.port_filters.values():
            kalman.reset()

    def invalidate_clock_domain(self) -> None:
        """Discard device-local timing authority after a runtime generation change."""
        self.invalidate_acquisition_history()

    def get_device_info(self):
        status = self.device.get_status()
        health = self.get_thermocouple_health()
        if health:
            status = dict(status)
            status["thermocouple_health"] = {label: report.as_dict() for label, report in health.items()}
        self.device_info["status"] = status
        return self.device_info

    def _to_celsius(self, fahrenheit):
        if fahrenheit is not None:
            return (fahrenheit - 32) * 5 / 9
        else:
            return None

    def _to_fahrenheit(self, celsius):
        if celsius is not None:
            return round(celsius * 9 / 5 + 32, 1)
        else:
            return None


class FakeDevice:
    def __init__(self, port_map, primary_port, units):
        pass

    def read_voltage(self, port):
        pass
