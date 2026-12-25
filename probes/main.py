"""
*****************************************
PiFire Probes Main Module
*****************************************

Description:
  This module is the high level module that reports temperatures from
  the device(s) hardware.

"""

"""
*****************************************
 Imported Libraries
*****************************************
"""
import importlib
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from common.clock_domain import CONTROL_DISCONTINUITY_SECONDS, ClockStamp, RuntimeClockDomain, stamp_age_s
from common.probe_map import active_map_compatible, protected_device_names
from probes.thermocouple_health import (
    ThermocoupleHealthReport,
    ThermocoupleHealthState,
    ThermocoupleHealthTransition,
)
from probes.thermocouple_inference import (
    ThermocoupleExcitationContext,
    ThermocoupleInferenceEngine,
    ThermocoupleInferencePolicy,
    ThermocoupleJunctionSample,
    ThermocoupleWitnessSample,
    fuse_thermocouple_health,
)


class ProbesMain:
    def __init__(
        self,
        probe_map,
        units,
        disable=False,
        inference_policy=ThermocoupleInferencePolicy.OBSERVE,
        *,
        clock_domain: RuntimeClockDomain | None = None,
    ):
        policy = ThermocoupleInferencePolicy(inference_policy)
        self.errors = []
        self.logger = logging.getLogger("control")
        self.units = units
        self.disable = disable
        self.probe_devices = probe_map["probe_devices"]
        self.probe_info = probe_map["probe_info"]
        self.device_info_list = []
        self.thermocouple_inference_policy = policy
        self._clock_domain = clock_domain or RuntimeClockDomain.for_system(
            monotonic=lambda: time.monotonic(),
            wall_time=lambda: time.time(),
        )
        self.last_clock_stamp: ClockStamp | None = None
        self._thermocouple_inference_engines: dict[tuple[str, str], ThermocoupleInferenceEngine] = {}
        self._thermocouple_health: dict[str, ThermocoupleHealthReport] = {}
        self._thermocouple_health_by_device: dict[str, dict[str, ThermocoupleHealthReport]] = {}
        self._thermocouple_health_transitions: list[ThermocoupleHealthTransition] = []
        # Only the controller owns the live readers. One FIFO worker owns
        # detached devices and pending opens, so close always precedes reopen.
        self._device_io = ThreadPoolExecutor(max_workers=1, thread_name_prefix="probe-map")
        self._opening = {}
        self._clock_generation = 0
        self._optional_devices = set()
        self._setup_probe_devices(self.probe_devices)

    def _close_probe_devices(self, devices):
        """Release the resources of the devices built by the previous call.

        Called before the device list is rebuilt so a device that owns an OS
        handle (a bluepy Peripheral and its helper process, a spidev fd, an
        smbus2 fd, a polling thread) gives it up deterministically, rather than
        at garbage collection -- or never, when a live background thread still
        references the device object. The replacement instance re-opens the same
        hardware immediately afterwards, so this ordering is the whole point.

        Every device is closed even if one of them raises: the rebuild is the
        recovery path, so a failure here is logged and stepped over rather than
        allowed to abort it. ProbeInterface.close() is a no-op by default, so
        modules with nothing to release need no special-casing here.
        """
        for device in devices:
            try:
                device.close()
            except Exception as exception:
                self.logger.error(
                    f"An error occurred closing probe device "
                    f"[{getattr(device, 'device_info', {}).get('device', 'unknown')}]: {exception}"
                )

    def _module_name(self, device):
        if self.disable:
            return "disabled"
        name = device.get("module_filename", device["module"])
        # Existing maps predate account-wide ThermoWorks discovery.
        return "thermoworks_account" if name == "thermoworks_cloud" else name

    def _setup_probe_devices(self, probe_devices):
        """Construct one ReadProbes instance per configured device.

        Closes the previously constructed devices first (see
        _close_probe_devices), then rebinds self.probe_device_list.

        Returns the errors raised THIS call (also appended to self.errors,
        which accumulates across calls). The return value matters now that
        update_probe_map() is live: a rebuild triggered from the web tier has
        no other way to report that a module failed to import. Close failures
        are NOT reported that way: they are logged, because they say something
        about the configuration that is going away rather than about the one
        being applied.
        """
        error_event = None
        errors = []
        self._close_probe_devices(getattr(self, "probe_device_list", ()))
        self._thermocouple_inference_engines.clear()
        self._thermocouple_health.clear()
        self._thermocouple_health_by_device.clear()
        self._thermocouple_health_transitions.clear()
        self.last_clock_stamp = None
        self.probe_device_list = []
        for device in probe_devices:
            modulename = self._module_name(device)
            devicename = device["device"]
            try:
                newmodule = importlib.import_module(f"probes.{modulename}")
            except Exception:
                newmodule = importlib.import_module("probes.disabled")
                device["module"] = "disabled"
                error_event = (
                    f"An error occurred loading the [{modulename}] probe module for [{devicename}]. "
                    f"PiFire will not display probe data for this device ({devicename}). "
                    f"This sometimes means that the hardware is not connected properly, or the module is not configured. "
                    f"Please run the configuration wizard again from the admin panel to fix this issue. "
                )
                self.errors.append(error_event)
                errors.append(error_event)
                self.logger.error(error_event)

            # Drivers write status and hardware-discovered ports; keep those
            # out of the configured map used to compare subsequent edits.
            self.probe_device_list.append(newmodule.ReadProbes(self.probe_info, dict(device), self.units))

        return errors

    def _reproject_cached_health_without_inference(self) -> None:
        probe_is_primary = {
            (str(probe["device"]), str(probe["label"])): probe["type"] == "Primary" for probe in self.probe_info
        }
        health = {}
        health_by_device = {}
        for device in self.probe_device_list:
            device_name = str(getattr(device, "device_info", {}).get("device", ""))
            hardware = dict(device.get_thermocouple_health())
            reports = dict(hardware)
            for label, previous in self._thermocouple_health_by_device.get(device_name, {}).items():
                reports[label] = fuse_thermocouple_health(
                    hardware.get(label),
                    previous,
                    ThermocoupleInferencePolicy.OFF,
                    probe_is_primary.get((device_name, label), False),
                )
            normalized = {}
            previous_reports = self._thermocouple_health_by_device.get(device_name, {})
            for label, report in reports.items():
                detail = dict(report.detail)
                detail["policy"] = ThermocoupleInferencePolicy.OFF.value
                previous = previous_reports.get(label)
                normalized[label] = replace(
                    report,
                    observed_monotonic_s=previous.observed_monotonic_s
                    if previous is not None
                    else report.observed_monotonic_s,
                    clock_stamp=previous.clock_stamp if previous is not None else None,
                    detail=detail,
                )
            health.update(normalized)
            health_by_device[device_name] = normalized
        self._thermocouple_health = health
        self._thermocouple_health_by_device = health_by_device
        self._thermocouple_health_transitions.clear()

    def invalidate_control_history(self, *, clock_discontinuity: bool = True) -> None:
        """Reset acquisition history, preserving independent receipts on an idle gap.

        Clock-domain loss also revokes device-local receipt authority. Confirmed
        faults survive either reset until their normal acknowledgment/recovery.
        """
        if clock_discontinuity:
            self._clock_generation += 1
        for engine in self._thermocouple_inference_engines.values():
            engine.invalidate_clock_domain()
        for device in self.probe_device_list:
            if clock_discontinuity:
                device.invalidate_clock_domain()
            else:
                device.invalidate_acquisition_history()
        self.last_clock_stamp = None
        self._thermocouple_health = {
            label: replace(report, clock_stamp=None) for label, report in self._thermocouple_health.items()
        }
        self._thermocouple_health_by_device = {
            device: {label: replace(report, clock_stamp=None) for label, report in reports.items()}
            for device, reports in self._thermocouple_health_by_device.items()
        }
        self._thermocouple_health_transitions.clear()

    def set_thermocouple_inference_policy(self, policy) -> None:
        next_policy = ThermocoupleInferencePolicy(policy)
        if next_policy is ThermocoupleInferencePolicy.OFF:
            self._thermocouple_inference_engines.clear()
            self._reproject_cached_health_without_inference()
        self.thermocouple_inference_policy = next_policy

    def read_probes(
        self,
        *,
        excitation=None,
        monotonic_s: float | None = None,
        wall_s: float | None = None,
        clock_domain: RuntimeClockDomain | None = None,
    ):
        """Acquire using one identity-qualified monotonic/wall pair."""
        self._collect_openings()
        domain = clock_domain or self._clock_domain
        stamp = domain.capture(monotonic_s=monotonic_s, wall_s=wall_s)
        previous_stamp = self.last_clock_stamp
        age_s = (
            stamp_age_s(
                previous_stamp,
                monotonic_s=stamp.observed_monotonic_s,
                boot_id=stamp.boot_id,
                runtime_id=stamp.runtime_id,
                suspend_offset_s=stamp.suspend_offset_s,
            )
            if previous_stamp is not None
            else None
        )
        discontinuous = previous_stamp is not None and (age_s is None or age_s > CONTROL_DISCONTINUITY_SECONDS)
        if discontinuous:
            self.invalidate_control_history(clock_discontinuity=age_s is None)
        observed_monotonic_s = stamp.observed_monotonic_s
        base_excitation = excitation or ThermocoupleExcitationContext(
            active_cook=False,
            primary_setpoint_c=0.0,
            delivered_heat_on_s=0.0,
        )
        if discontinuous:
            base_excitation = replace(base_excitation, delivered_heat_on_s=0.0)
        output_data = {"primary": {}, "food": {}, "aux": {}, "tr": {}}
        probe_by_identity = {(str(probe["device"]), str(probe["port"])): probe for probe in self.probe_info}
        current_samples = {}
        hardware_health = {}
        hardware_by_device = {}

        # Phase A owns all hardware reads. No inferred state changes until every
        # current sample and hardware report has been captured.
        for device in self.probe_device_list:
            # Fixed-channel drivers index their first mapped port directly.
            if not getattr(device, "port_map", True):
                continue
            device_info = getattr(device, "device_info", {})
            device_name = str(device_info.get("device", ""))
            try:
                device_data = device.read_all_ports(output_data)
                device.apply_filters(device_data)
            except Exception as exc:
                # A food device (e.g. a reducer whose inputs are still opening)
                # must not abort acquisition. Never mask a pit input failure.
                if device_name not in self._optional_devices:
                    raise
                message = f"Could not read probe device [{device_name}] ({type(exc).__name__})."
                if message not in self.errors:
                    self.errors.append(message)
                    self.logger.error(message)
                continue
            for group in device_data:
                for probe in device_data[group]:
                    output_data[group][probe] = device_data[group][probe]

            device_health = device.get_thermocouple_health()
            hardware_health.update(device_health)
            hardware_by_device[device_name] = dict(device_health)
            samples = device.get_thermocouple_samples()
            for port, sample in samples.items():
                if not isinstance(sample, ThermocoupleJunctionSample):
                    continue
                identity = (device_name, str(port))
                probe = probe_by_identity.get(identity)
                if probe is None:
                    continue
                current_samples[identity] = (
                    probe,
                    sample,
                    device_health.get(probe["label"]),
                )

        policy = self.thermocouple_inference_policy
        if policy is not ThermocoupleInferencePolicy.OFF:
            for identity in current_samples:
                if identity not in self._thermocouple_inference_engines:
                    self._thermocouple_inference_engines[identity] = ThermocoupleInferenceEngine()

        # Witness eligibility is frozen before observation. Consequently a
        # report produced for one thermocouple in this pass cannot affect any
        # other thermocouple's witnesses in the same pass.
        prepass_health = {}
        if policy is not ThermocoupleInferencePolicy.OFF:
            for identity, (probe, _sample, hardware) in current_samples.items():
                prepass_health[identity] = fuse_thermocouple_health(
                    hardware,
                    self._thermocouple_inference_engines[identity].current_report(),
                    policy,
                    probe["type"] == "Primary",
                )

        health = dict(hardware_health)
        fused_by_device = {device_name: dict(reports) for device_name, reports in hardware_by_device.items()}
        if policy is not ThermocoupleInferencePolicy.OFF:
            for identity in sorted(current_samples):
                probe, sample, hardware = current_samples[identity]
                witnesses = tuple(
                    ThermocoupleWitnessSample(
                        source=candidate_identity,
                        temperature_c=candidate_sample.hot_c,
                    )
                    for candidate_identity, (
                        candidate_probe,
                        candidate_sample,
                        _candidate_hardware,
                    ) in sorted(current_samples.items())
                    if candidate_identity != identity
                    and candidate_probe["type"] in ("Primary", "Aux")
                    and prepass_health[candidate_identity].state is ThermocoupleHealthState.HEALTHY
                    and prepass_health[candidate_identity].temperature_valid
                )
                inferred = self._thermocouple_inference_engines[identity].observe(
                    sample,
                    replace(base_excitation, witnesses=witnesses),
                    probe["type"] == "Primary",
                    observed_monotonic_s,
                )
                fused = fuse_thermocouple_health(
                    hardware,
                    inferred,
                    policy,
                    probe["type"] == "Primary",
                )
                label = probe["label"]
                health[label] = fused
                fused_by_device.setdefault(identity[0], {})[label] = fused

        normalized_health = {}
        normalized_by_device = {}
        for device_name, reports in fused_by_device.items():
            normalized_reports = {}
            for label, report in reports.items():
                detail = dict(report.detail)
                detail["policy"] = policy.value
                normalized = replace(
                    report,
                    observed_monotonic_s=observed_monotonic_s,
                    clock_stamp=stamp,
                    detail=detail,
                )
                normalized_reports[label] = normalized
                normalized_health[label] = normalized
            normalized_by_device[device_name] = normalized_reports
        health = normalized_health
        fused_by_device = normalized_by_device

        for probe in self.probe_info:
            report = health.get(probe["label"])
            if report is None or report.temperature_valid:
                continue
            group = {
                "Primary": "primary",
                "Food": "food",
                "Aux": "aux",
            }.get(probe["type"])
            if group is not None and probe["label"] in output_data[group]:
                output_data[group][probe["label"]] = None

        for label, current in health.items():
            previous = self._thermocouple_health.get(
                label, ThermocoupleHealthReport.unmonitored(current.observed_monotonic_s)
            )
            if (previous.state, previous.faults) != (current.state, current.faults):
                self._thermocouple_health_transitions.append(ThermocoupleHealthTransition(label, previous, current))
        self._thermocouple_health = health
        self._thermocouple_health_by_device = fused_by_device
        self.last_clock_stamp = stamp
        return output_data

    def _open_device(self, device, probe_info):
        module = importlib.import_module(f"probes.{self._module_name(device)}")
        return module.ReadProbes(probe_info, dict(device), self.units)

    def _close_superseded(self, future):
        # Runs behind the corresponding open on the same worker. Its result
        # has already been removed from the controller's adoption list.
        if future.exception() is None:
            self._close_probe_devices((future.result(),))

    def _discard_opening(self, name):
        future, _, _ = self._opening.pop(name)
        if not future.cancel():
            self._device_io.submit(self._close_superseded, future)

    def _collect_openings(self):
        """Non-blocking handoff at an acquisition or idle status boundary."""
        if not self._opening:
            return
        added = False
        for name, (future, initial_info, generation) in list(self._opening.items()):
            if not future.done():
                continue
            del self._opening[name]
            reader = None
            try:
                reader = future.result()
                if initial_info is not self.probe_info:
                    reader.remap_ports(self.probe_info)
                if generation != self._clock_generation:
                    reader.invalidate_clock_domain()
            except Exception as exc:
                if reader is not None:
                    self._device_io.submit(self._close_probe_devices, (reader,))
                # Do not expose credentials from a driver's exception text.
                error = f"Could not initialize probe device [{name}] ({type(exc).__name__})."
                self.errors.append(error)
                self.logger.error(error)
                continue
            self.probe_device_list.append(reader)
            added = True
        if added:
            self._order_readers()

    def _order_readers(self):
        # Virtual reducers consume earlier devices, independent of open order.
        order = {device["device"]: index for index, device in enumerate(self.probe_devices)}
        self.probe_device_list.sort(key=lambda reader: order[reader.device_info["device"]])

    def _retain_health(self, retained):
        labels = set(retained.values())
        self._thermocouple_inference_engines = {
            key: engine for key, engine in self._thermocouple_inference_engines.items() if key in retained
        }
        self._thermocouple_health = {
            label: report for label, report in self._thermocouple_health.items() if label in labels
        }
        self._thermocouple_health_by_device = {
            name: {label: report for label, report in reports.items() if label in labels}
            for name, reports in self._thermocouple_health_by_device.items()
            if any(label in labels for label in reports)
        }
        self._thermocouple_health_transitions = [
            event for event in self._thermocouple_health_transitions if event.label in labels
        ]

    def request_probe_map(self, probe_map):
        """Apply an active edit between samples. Never open, join or close here."""
        live = {"probe_devices": self.probe_devices, "probe_info": self.probe_info}
        if not active_map_compatible(live, probe_map):
            return ["Cannot change the active pit probe or its inputs."]
        devices = probe_map["probe_devices"]
        probes = probe_map["probe_info"]
        protected = protected_device_names(probe_map)
        previous = {device["device"]: device for device in self.probe_devices}
        unchanged = protected | {device["device"] for device in devices if previous.get(device["device"]) == device}

        # Remove superseded work before it can be harvested. A pending reader
        # with the same hardware can instead take the latest logical mapping.
        for name in self._opening.keys() - unchanged:
            self._discard_opening(name)
        retained = {}
        retired = []
        readers = {}
        for reader in self.probe_device_list:
            name = reader.device_info["device"]
            if name not in unchanged:
                retired.append(reader)
                continue
            readers[name] = reader
            old = [p for p in self.probe_info if p["device"] == name]
            new = [p for p in probes if p["device"] == name]
            if old == new:
                retained.update({(name, p["port"]): p["label"] for p in new})
            else:
                # Electrical constants are derived by the driver. Filter
                # identity compares the effective profile, not its wire form.
                old_filters = reader.port_filters
                reader.remap_ports(new)
                for port, kalman in reader.port_filters.items():
                    if old_filters.get(port) is kalman:
                        retained[(name, port)] = reader.port_map[port]

        self._optional_devices = {device["device"] for device in devices} - protected
        self.probe_devices = devices
        self.probe_info = probes
        self.probe_device_list = list(readers.values())
        self._order_readers()
        self._retain_health(retained)
        if retired:
            self._device_io.submit(self._close_probe_devices, retired)
        for device in devices:
            name = device["device"]
            if name not in readers and name not in self._opening:
                future = self._device_io.submit(self._open_device, device, probes)
                self._opening[name] = (future, probes, self._clock_generation)
        return []

    def update_probe_map(self, probe_map):
        """Rebuild every probe device from a new map, in place.

        Called by the control loop when control["probe_map_update"] is set
        (controller/runtime/controller.py) -- i.e. after POST /api/probe_map
        wrote a new settings["probe_settings"]["probe_map"].

        NOT equivalent to update_probe_profiles(): that only refills per-port
        profiles on already-constructed devices (probes/base.py:393-401) and
        cannot see an added, removed or renamed probe.

        The previous devices are closed before the new ones are built (see
        _close_probe_devices), so a Bluetooth/USB-HID/SPI handle is released
        before its replacement re-opens the same hardware. Callers still gate
        this on control mode == Stop, for the independent reason that the
        rebuild leaves the probes unreadable for its duration.
        """
        # Only the stopped path may wait for outstanding physical I/O.
        for name in tuple(self._opening):
            self._discard_opening(name)
        self._device_io.shutdown()
        self._device_io = ThreadPoolExecutor(max_workers=1, thread_name_prefix="probe-map")
        self._optional_devices.clear()
        self.probe_devices = probe_map["probe_devices"]
        self.probe_info = probe_map["probe_info"]
        return self._setup_probe_devices(self.probe_devices)

    def update_probe_profiles(self, probe_info):
        self.probe_info = probe_info
        for device in self.probe_device_list:
            device.set_profiles(probe_info)

    def update_units(self, units):
        """
        Update the units of all probe devices in the probe device list.

        :param units: The units to update the probe devices to.
        :type units: Any

        :return: None
        """
        self.units = units
        for device in self.probe_device_list:
            device.update_units(units)

    def get_thermocouple_health(self) -> dict[str, ThermocoupleHealthReport]:
        return dict(self._thermocouple_health)

    def consume_thermocouple_health_transitions(
        self,
    ) -> tuple[ThermocoupleHealthTransition, ...]:
        transitions = tuple(self._thermocouple_health_transitions)
        self._thermocouple_health_transitions.clear()
        return transitions

    def get_errors(self):
        return self.errors

    def get_device_info(self):
        """Return driver information with the fused health used by safety."""
        self._collect_openings()
        self.device_info_list = []
        for device in self.probe_device_list:
            driver_info = device.get_device_info()
            info = dict(driver_info)
            status = dict(info.get("status", {}))
            device_name = str(info.get("device", ""))
            fused = self._thermocouple_health_by_device.get(device_name, {})
            if fused:
                status["thermocouple_health"] = {label: report.as_dict() for label, report in fused.items()}
            else:
                status.pop("thermocouple_health", None)
            info["status"] = status
            self.device_info_list.append(info)
        return self.device_info_list
