"""In-cook probe edits must preserve the complete source of the pit temperature."""


def _pit_inputs(probe_map):
    probes = probe_map["probe_info"]
    devices = probe_map["probe_devices"]
    by_label = {p["label"]: p for p in probes}
    by_name = {d["device"]: d for d in devices}
    primary = [p for p in probes if p["type"] == "Primary"]
    if len(primary) != 1 or not primary[0]["enabled"] or len(by_label) != len(probes) or len(by_name) != len(devices):
        return None

    pending = [primary[0]["label"]]
    sources = {}
    protected = set()
    while pending:
        label = pending.pop()
        if label in sources:
            continue
        probe = by_label.get(label)
        if probe is None:
            return None
        device = by_name.get(probe["device"])
        if device is None or probe["port"] not in device["ports"]:
            return None
        # Drivers attach electrical constants to profiles and live status to
        # devices. Neither is a field submitted by the probe editor.
        profile = {k: v for k, v in probe["profile"].items() if k not in ("Rd", "Vs")}
        sources[label] = {**probe, "profile": profile}
        protected.add(device["device"])
        if device["module"].startswith("virtual_"):
            inputs = device["config"].get("probes_list", [])
            if not isinstance(inputs, list) or not all(isinstance(value, str) for value in inputs):
                return None
            pending.extend(inputs)
    ports = {(p["device"], p["port"]) for p in sources.values()}
    if sum((p["device"], p["port"]) in ports for p in probes) != len(ports):
        return None
    # A virtual probe reads the outputs of preceding devices in map order.
    return sources, [{k: v for k, v in d.items() if k != "status"} for d in devices if d["device"] in protected]


def protected_device_names(probe_map):
    """Only isolate a failed reader when it is known not to supply the pit."""
    inputs = _pit_inputs(probe_map)
    devices = inputs[1] if inputs is not None else probe_map["probe_devices"]
    return {device["device"] for device in devices}


def active_map_compatible(live_map, new_map):
    """Allow food edits, including on shared hardware, without changing the pit input."""
    current = _pit_inputs(live_map)
    return current is not None and current == _pit_inputs(new_map)
