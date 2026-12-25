import type {
  Config,
  Probe,
  ProbeDevice,
  ProbeMap,
  ProbeModuleData,
  ProbeProfile,
  ProbeType,
  ThermoworksRow,
  WireValue,
} from "@pifire/core/contracts/wizard";

export type ReducerResult = { ok: true; probeMap: ProbeMap } | { ok: false; error: string };

// Python str.isalnum() analog over ASCII device/probe names (matches
// "".join(c for c in name if c.isalnum()), blueprints/probeconfig/routes.py:57).
export function alnum(s: string): string {
  return Array.from(s)
    .filter((c) => /[0-9A-Za-z]/.test(c))
    .join("");
}

function stringList(value: WireValue | undefined): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is string => typeof item === "string");
}

// "virtual" in device["module"] -- a substring match on the module KEY,
// NOT the manifest device_specific.type field.
export function isVirtualDevice(d: ProbeDevice): boolean {
  return d.module.includes("virtual");
}

export function availableProbes(pm: ProbeMap): string[] {
  return pm.probe_info.map((p) => p.label);
}

interface PortOption {
  value: string;
  label: string;
  cloudName?: string;
}

export function devicePortOptions(pm: ProbeMap): PortOption[] {
  const opts: PortOption[] = [];
  for (const d of pm.probe_devices) {
    if (d.module === "thermoworks_cloud") {
      const labels = d.config.channel_labels;
      if (labels && typeof labels === "object" && !Array.isArray(labels)) {
        for (const [port, savedName] of Object.entries(labels)) {
          if (typeof savedName !== "string" || !savedName) continue;
          let name = savedName;
          // Older scans saved no model metadata. Recognize RFX channel zero
          // only alongside its four sensor ports (hex-encoded ASCII digits).
          if (port.endsWith("_30") && savedName.endsWith(" — PROBE")) {
            const prefix = port.slice(0, -1);
            const device = savedName.slice(0, -"PROBE".length);
            const channels = labels as Record<string, unknown>;
            if ([1, 2, 3, 4].every((i) => channels[prefix + i] === `${device}Sensor ${i}`)) {
              name = `${device}Coldest sensor`;
            }
          }
          opts.push({
            value: `${d.device}:${port}`,
            label: `${d.device} -> ${name}`,
            cloudName: name,
          });
        }
      }
      continue;
    }
    for (const port of d.ports) {
      opts.push({ value: `${d.device}:${port}`, label: `${d.device} -> ${port}` });
    }
  }
  return opts;
}

function deviceSettings(
  pm: ProbeMap,
  module: string,
  config: Config,
  ports: string[],
  originalName?: string,
): { ok: true; config: Config; ports: string[] } | { ok: false; error: string } {
  if (module !== "thermoworks_cloud") return { ok: true, config: { ...config }, ports: [...ports] };
  const key = typeof config.api_key === "string" ? config.api_key.trim() : "";
  if (!key) return { ok: false, error: "Enter a ThermoWorks Cloud API key before saving." };
  const duplicate = pm.probe_devices.find(
    (d) =>
      d.module === module &&
      d.device !== originalName &&
      typeof d.config.api_key === "string" &&
      d.config.api_key.trim() === key,
  );
  if (duplicate)
    return {
      ok: false,
      error: `This API key is already in use. Edit ${duplicate.device} and click Test Connection to refresh its channels.`,
    };
  const labels = config.channel_labels;
  const discovered =
    labels && typeof labels === "object" && !Array.isArray(labels) ? Object.keys(labels) : [];
  if (!discovered.length || discovered.some((port) => /^TWC\d+$/.test(port))) {
    return {
      ok: false,
      error: "Click Test Connection to discover your ThermoWorks Cloud channels before saving.",
    };
  }
  const interval = Number(config.poll_interval);
  if (!Number.isInteger(interval) || interval < 15) {
    return { ok: false, error: "Enter a polling interval of at least 15 seconds." };
  }
  return {
    ok: true,
    ports: discovered,
    config: { api_key: key, channel_labels: labels, poll_interval: interval },
  };
}

export function addDevice(
  pm: ProbeMap,
  input: {
    name: string;
    module: string;
    moduleData: ProbeModuleData;
    config: Config;
  },
): ReducerResult {
  const deviceName = alnum(input.name);
  if (input.name === "")
    return {
      ok: false,
      error: "Device name is blank. Please enter a device name.",
    };
  // FIX 3: an all-punctuation name sanitizes to "" -- reject (legacy checked
  // only the raw name and let an empty sanitized key through).
  if (deviceName === "")
    return {
      ok: false,
      error: "Device name has no letters or numbers. Please enter a valid name.",
    };
  if (pm.probe_devices.some((d) => d.device === deviceName)) {
    return {
      ok: false,
      error: "Device name already exists. Please choose a unique name.",
    };
  }
  const settings = deviceSettings(
    pm,
    input.module,
    input.config,
    input.moduleData.device_specific.ports,
  );
  if (!settings.ok) return settings;
  const device: ProbeDevice = {
    device: deviceName,
    module: input.module,
    module_filename: input.moduleData.filename ?? input.module,
    ports: settings.ports,
    config: settings.config,
  };
  return { ok: true, probeMap: { ...pm, probe_devices: [...pm.probe_devices, device] } };
}

export function editDevice(
  pm: ProbeMap,
  input: {
    originalName: string;
    newName: string;
    config: Config;
    moduleData?: ProbeModuleData;
    thermoworksRows?: ThermoworksRow[];
  },
): ReducerResult {
  const newName = alnum(input.newName);
  if (input.newName === "")
    return {
      ok: false,
      error: "Device name is blank. Please enter a device name.",
    };
  if (newName === "")
    return {
      ok: false,
      error: "Device name has no letters or numbers. Please enter a valid name.",
    };
  const idx = pm.probe_devices.findIndex((d) => d.device === input.originalName);
  if (idx === -1) return { ok: false, error: "Device not found." };
  if (newName !== input.originalName && pm.probe_devices.some((d) => d.device === newName)) {
    return {
      ok: false,
      error: "Device name already exists. Please choose a unique name.",
    };
  }
  const original = pm.probe_devices[idx];
  const settings = deviceSettings(
    pm,
    original.module,
    input.config,
    original.ports,
    original.device,
  );
  if (!settings.ok) return settings;

  const cloud = original.module === "thermoworks_cloud";
  let probe_info = pm.probe_info;
  if (cloud || newName !== original.device) {
    // Legacy port numbers are local to one physical device. Match the old
    // configuration, never the first result or the order of account channels.
    const serial = original.config.device_serial;
    const matches =
      cloud && serial
        ? input.thermoworksRows?.filter(
            (row) => row.serial === serial || row.legacy_serial === serial,
          )
        : undefined;
    const source = matches?.length === 1 ? matches[0] : undefined;
    for (const [i, probe] of pm.probe_info.entries()) {
      if (probe.device !== original.device) continue;
      let port = probe.port;
      if (cloud && /^TWC\d+$/.test(port)) {
        const mapped = source?.legacy_ports[port];
        if (!mapped || !source?.channel_labels[mapped] || !settings.ports.includes(mapped)) {
          return {
            ok: false,
            error: `Cannot match "${probe.name}" to its original ThermoWorks channel. Check the account and click Test Connection again, or remap or remove this probe under Ports before saving.`,
          };
        }
        port = mapped;
      }
      // The driver must keep reading assigned ports even when absent from
      // discovery. Only channel_labels supplies options for new probes.
      if (cloud && !settings.ports.includes(port)) settings.ports.push(port);
      if (port === probe.port && newName === original.device) continue;
      if (probe_info === pm.probe_info) probe_info = [...pm.probe_info];
      probe_info[i] = { ...probe, device: newName, port };
    }
  }
  const probe_devices = [...pm.probe_devices];
  probe_devices[idx] = {
    ...original,
    device: newName,
    module_filename: cloud
      ? (input.moduleData?.filename ?? original.module_filename)
      : original.module_filename,
    ports: settings.ports,
    config: settings.config,
  };
  return { ok: true, probeMap: { probe_devices, probe_info } };
}

export function deleteDevice(pm: ProbeMap, name: string): ProbeMap {
  const doomed = new Set(pm.probe_info.filter((p) => p.device === name).map((p) => p.label));
  const probe_devices = pm.probe_devices
    .filter((d) => d.device !== name)
    .map((d) => {
      // FIX 4: scrub the cascade-deleted probe labels out of any virtual
      // device's probes_list (legacy leaves them dangling).
      if (!isVirtualDevice(d)) return d;
      const list = stringList(d.config.probes_list);
      const scrubbed = list.filter((label) => !doomed.has(label));
      return scrubbed.length === list.length
        ? d
        : { ...d, config: { ...d.config, probes_list: scrubbed } };
    });
  const probe_info = pm.probe_info.filter((p) => p.device !== name);
  return { probe_devices, probe_info };
}

export interface ProbeInput {
  name: string;
  devicePort: string;
  type: ProbeType;
  profileId: string;
  enabled: boolean;
}

function buildProbe(profiles: ProbeProfile[], input: ProbeInput): Probe {
  const [device, port] = input.devicePort.split(":");
  const matched = profiles.find((p) => p.id === input.profileId);
  return {
    name: input.name,
    label: alnum(input.name),
    type: input.type,
    enabled: input.enabled,
    device,
    port,
    // Value copy, not a FK -- probes carry a profile snapshot.
    profile: matched ? { ...matched } : {},
  };
}

function primaryCount(list: Probe[]): number {
  return list.filter((p) => p.type === "Primary").length;
}

// FIX 2: zero primaries are valid ONLY when there are zero probes. Any result
// with >=1 probe and 0 primaries is rejected on a delete/type-change path.
function violatesPrimaryRule(list: Probe[]): boolean {
  return list.length > 0 && primaryCount(list) === 0;
}

// A delete/type-change breaks the invariant only when it takes a map that
// HAS a Primary into a >0-probes / 0-Primary state (delta-based). Do NOT
// replace call sites with a raw post-state check.
function breaksPrimaryInvariant(before: Probe[], after: Probe[]): boolean {
  return !violatesPrimaryRule(before) && violatesPrimaryRule(after);
}

export function addProbe(pm: ProbeMap, profiles: ProbeProfile[], input: ProbeInput): ReducerResult {
  if (input.name === "")
    return {
      ok: false,
      error: "Probe name is empty. Please enter a probe name.",
    };
  if (!input.devicePort?.includes(":")) {
    return {
      ok: false,
      error: "Please select a device and port for this probe.",
    };
  }
  const probe = buildProbe(profiles, input);
  // exactly-one-Primary: a NEW Primary conflicts with any existing Primary.
  if (probe.type === "Primary" && primaryCount(pm.probe_info) > 0) {
    return {
      ok: false,
      error: "There must be only one Primary probe. Change the existing Primary first.",
    };
  }
  if (pm.probe_info.some((p) => p.label === probe.label)) {
    return {
      ok: false,
      error: "Probe name is already used or too similar to another. Choose a different name.",
    };
  }
  // New adds append at the end (legacy branch, routes.py:360-363).
  return {
    ok: true,
    probeMap: { ...pm, probe_info: [...pm.probe_info, probe] },
  };
}

export function editProbe(
  pm: ProbeMap,
  profiles: ProbeProfile[],
  originalLabel: string,
  input: ProbeInput,
): ReducerResult {
  if (input.name === "")
    return {
      ok: false,
      error: "Probe name is empty. Please enter a probe name.",
    };
  if (!input.devicePort?.includes(":")) {
    return {
      ok: false,
      error: "Please select a device and port for this probe.",
    };
  }
  const found = pm.probe_info.findIndex((p) => p.label === originalLabel);
  if (found === -1) return { ok: false, error: "Error editing probe. Please try again." };
  const probe = buildProbe(profiles, input);
  // exactly-one-Primary, skipping the probe being edited.
  if (probe.type === "Primary") {
    const otherPrimary = pm.probe_info.some((p, i) => i !== found && p.type === "Primary");
    if (otherPrimary)
      return {
        ok: false,
        error: "There must be only one Primary probe. Change the existing Primary first.",
      };
  }
  // A rename must not collide with a DIFFERENT existing probe.
  if (
    probe.label !== originalLabel &&
    pm.probe_info.some((p, i) => i !== found && p.label === probe.label)
  ) {
    return {
      ok: false,
      error: "Probe name is already used or too similar to another. Choose a different name.",
    };
  }
  // Rename cascade into virtual probes_list: rewrite the old label to the
  // new one everywhere it is consumed.
  const probe_devices =
    probe.label === originalLabel
      ? pm.probe_devices
      : pm.probe_devices.map((d) => {
          if (!isVirtualDevice(d)) return d;
          const list = stringList(d.config.probes_list);
          if (!list.includes(originalLabel)) return d;
          return {
            ...d,
            config: {
              ...d.config,
              probes_list: list.map((l) => (l === originalLabel ? probe.label : l)),
            },
          };
        });
  // Virtual-port reposition (branches 3a/3b/3c below), reproducing
  // blueprints/probeconfig/routes.py:321-358 exactly. Build the working
  // probe_info as a mutable copy; the reposition branches splice it in
  // place, mirroring legacy list.insert/pop index arithmetic.
  const info = [...pm.probe_info];

  if (
    probe.port.includes("VIRT") &&
    !pm.probe_devices.some((d) => d.device === probe.device && d.module === "thermoworks_cloud")
  ) {
    // 3a: this probe IS a virtual device's output entry. Ensure its config
    // entry sorts after every one of that device's input probes.
    const owning = probe_devices.find((d) => isVirtualDevice(d) && d.device === probe.device);
    const inputProbes = stringList(owning?.config.probes_list);
    for (let i = info.length - 1; i >= 0; i--) {
      if (i === found) {
        // Own entry reached first (by index, not label) -- already correct.
        info[found] = probe;
        break;
      }
      if (inputProbes.includes(info[i].label)) {
        // Hit an input probe at a higher index -- relocate right after it.
        info.splice(i + 1, 0, probe);
        info.splice(found, 1);
        break;
      }
    }
  } else {
    // Does this probe feed any virtual device? (mirrors the legacy
    // `in_virtual_device` list, routes.py:306)
    const consuming = probe_devices
      .filter((d) => isVirtualDevice(d) && stringList(d.config.probes_list).includes(probe.label))
      .map((d) => d.device);
    if (consuming.length > 0) {
      // 3b: ensure this input's entry sorts before the consuming virtual entry.
      for (let i = 0; i < info.length; i++) {
        if (info[i].label === originalLabel) {
          info[i] = probe; // own slot reached first -- already correct.
          break;
        }
        if (consuming.includes(info[i].device)) {
          info.splice(i, 0, probe); // insert before the virtual entry
          info.splice(found + 1, 1); // +1: the insert shifted the stale copy up
          break;
        }
      }
    } else {
      // 3c: ordinary probe -- in-place replace.
      info[found] = probe;
    }
  }

  const probe_info = info;
  // FIX 2 is delta-based: reject only when THIS edit is what breaks the
  // invariant (was compliant, would become non-compliant). A pre-existing
  // out-of-invariant state (e.g. a fixture with no Primary at all) is left
  // alone -- the guard exists to stop actions from causing the violation,
  // not to retroactively re-block every other field on an already-broken map.
  if (breaksPrimaryInvariant(pm.probe_info, probe_info)) {
    return {
      ok: false,
      error: "At least one probe must be Primary while probes are configured.",
    };
  }
  return { ok: true, probeMap: { probe_devices, probe_info } };
}

export function deleteProbe(pm: ProbeMap, label: string): ReducerResult {
  const probe_info = pm.probe_info.filter((p) => p.label !== label);
  // FIX 2 (delta-based, see editProbe above): only reject when deleting is
  // what pushes a compliant map into zero-Primary-with-probes-remaining.
  if (breaksPrimaryInvariant(pm.probe_info, probe_info)) {
    return {
      ok: false,
      error:
        "At least one probe must be Primary while probes are configured. Reassign Primary before deleting.",
    };
  }
  const probe_devices = pm.probe_devices.map((d) => {
    if (!isVirtualDevice(d)) return d;
    const list = stringList(d.config.probes_list);
    if (!list.includes(label)) return d;
    return {
      ...d,
      config: { ...d.config, probes_list: list.filter((l) => l !== label) },
    };
  });
  return { ok: true, probeMap: { probe_devices, probe_info } };
}
