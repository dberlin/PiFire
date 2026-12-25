import type { ProbeMap, ProbeModuleData } from "@pifire/core/contracts/wizard";
import { expect, it } from "@rstest/core";

import {
  addDevice,
  alnum,
  availableProbes,
  deleteDevice,
  devicePortOptions,
  editDevice,
  isVirtualDevice,
} from "../../../../src/helpers/wizard/probeReducer";

const ADS_MODULE: ProbeModuleData = {
  friendly_name: "ADS1115 Adafruit",
  filename: "ads1115_adafruit",
  device_specific: { ports: ["ADC0", "ADC1"], type: "adc", config: [] },
};
const empty = (): ProbeMap => ({ probe_devices: [], probe_info: [] });

it("alnum strips punctuation and spaces", () => {
  expect(alnum("ADS 1115!")).toBe("ADS1115");
  expect(alnum("---")).toBe("");
});

it("isVirtualDevice matches on module-key substring", () => {
  expect(
    isVirtualDevice({
      device: "V",
      module: "virtual_average",
      module_filename: "",
      ports: [],
      config: {},
    }),
  ).toBe(true);
  expect(
    isVirtualDevice({
      device: "A",
      module: "ads1115_adafruit",
      module_filename: "",
      ports: [],
      config: {},
    }),
  ).toBe(false);
});

it("addDevice copies ports from the manifest and stores sanitized name", () => {
  const r = addDevice(empty(), {
    name: "ADS 1115",
    module: "ads1115_adafruit",
    moduleData: ADS_MODULE,
    config: { i2c_bus_addr: "0x48" },
  });
  expect(r.ok).toBe(true);
  if (r.ok) {
    expect(r.probeMap.probe_devices[0].device).toBe("ADS1115");
    expect(r.probeMap.probe_devices[0].ports).toEqual(["ADC0", "ADC1"]);
    expect(r.probeMap.probe_devices[0].config.i2c_bus_addr).toBe("0x48");
  }
});

const cloudModule: ProbeModuleData = {
  friendly_name: "ThermoWorks Cloud",
  filename: "thermoworks_account",
  device_specific: { ports: [], type: "network", config: [] },
};
const cloud = {
  name: "Wireless",
  module: "thermoworks_cloud",
  moduleData: cloudModule,
  config: {
    api_key: "key",
    poll_interval: 30,
    channel_labels: { TWC_one_00: "Purple — Internal", TWC_two_01: "Pink — Sensor 1" },
  },
};

it("offers the named account channels without adding any probes", () => {
  const result = addDevice(empty(), cloud);
  if (!result.ok) throw new Error(result.error);
  expect(result.probeMap.probe_info).toEqual([]);
  expect(devicePortOptions(result.probeMap).map((o) => o.label)).toEqual([
    "Wireless -> Purple — Internal",
    "Wireless -> Pink — Sensor 1",
  ]);
});

it("names a saved RFX summary without changing the port or other PROBE labels", () => {
  const channel_labels = {
    TWC_41_30: "Pink — PROBE",
    TWC_41_31: "Pink — Sensor 1",
    TWC_41_32: "Pink — Sensor 2",
    TWC_41_33: "Pink — Sensor 3",
    TWC_41_34: "Pink — Sensor 4",
    TWC_42_30: "Other — PROBE",
  };
  const result = addDevice(empty(), { ...cloud, config: { ...cloud.config, channel_labels } });
  if (!result.ok) throw new Error(result.error);
  const options = devicePortOptions(result.probeMap);
  expect(options[0]).toEqual({
    value: "Wireless:TWC_41_30",
    label: "Wireless -> Pink — Coldest sensor",
    cloudName: "Pink — Coldest sensor",
  });
  expect(options.slice(1).map((option) => option.cloudName)).toEqual(
    Object.values(channel_labels).slice(1),
  );
  expect(channel_labels.TWC_41_30).toBe("Pink — PROBE");
});

it("rejects a duplicate account even under another name or after a key edit", () => {
  const first = addDevice(empty(), cloud);
  if (!first.ok) throw new Error(first.error);
  const second = { ...cloud, name: "Other", config: { ...cloud.config, api_key: " key " } };
  expect(addDevice(first.probeMap, second)).toMatchObject({
    ok: false,
    error: expect.stringMatching(/edit.*Wireless/i),
  });
  const another = addDevice(first.probeMap, {
    ...second,
    config: { ...cloud.config, api_key: "another-key" },
  });
  if (!another.ok) throw new Error(another.error);
  expect(
    editDevice(another.probeMap, {
      originalName: "Other",
      newName: "Other",
      config: cloud.config,
      moduleData: cloudModule,
    }),
  ).toMatchObject({ ok: false, error: expect.stringMatching(/edit.*Wireless/i) });
});

const legacy: ProbeMap = {
  probe_devices: [
    {
      device: "Wireless",
      module: "thermoworks_cloud",
      module_filename: "thermoworks_cloud",
      config: {
        device_serial: "serial",
        api_key: "key",
        num_probes: 2,
        channel_labels: { TWC1: "Pink" },
      },
      ports: ["TWC0", "TWC1"],
    },
    {
      device: "Other",
      module: "thermoworks_cloud",
      module_filename: "thermoworks_cloud",
      config: { device_serial: "different", api_key: "other-key", num_probes: 2 },
      ports: ["TWC0", "TWC1"],
    },
  ],
  probe_info: [
    {
      name: "Grill top",
      label: "Grilltop",
      device: "Wireless",
      port: "TWC1",
      type: "Primary",
      enabled: true,
      profile: {},
    },
    {
      name: "Food",
      label: "Food",
      device: "Other",
      port: "TWC1",
      type: "Food",
      enabled: false,
      profile: {},
    },
  ],
};
const edited = {
  originalName: "Wireless",
  newName: "Renamed",
  moduleData: cloudModule,
  config: cloud.config,
};
const row = {
  label: "Pink",
  serial: "serial",
  legacy_serial: "old",
  legacy_ports: { TWC1: "TWC_two_01" },
  channel_labels: { TWC_two_01: "Pink — Sensor 1" },
};

it("migrates by device ID and channel, preserving identity, role, and other devices", () => {
  const result = editDevice(legacy, { ...edited, thermoworksRows: [row] });
  if (!result.ok) throw new Error(result.error);
  expect(result.probeMap.probe_info).toEqual([
    { ...legacy.probe_info[0], device: "Renamed", port: "TWC_two_01" },
    legacy.probe_info[1],
  ]);
});

it("does not guess when a saved channel or original hardware cannot be identified", () => {
  const unrelated = { ...row, serial: "other" };
  for (const thermoworksRows of [
    [unrelated],
    [{ ...row, legacy_ports: {} }],
    [row, { ...unrelated, legacy_serial: "serial" }],
  ]) {
    const result = editDevice(legacy, { ...edited, thermoworksRows });
    expect(result).toMatchObject({ ok: false, error: expect.stringMatching(/Grill top.*Ports/i) });
  }
  expect(editDevice(legacy, { ...edited, config: legacy.probe_devices[0].config })).toMatchObject({
    ok: false,
    error: expect.stringMatching(/Test Connection/),
  });
});

it("rescans only replace available channels, never reassigning a missing one", () => {
  const migrated = editDevice(legacy, { ...edited, thermoworksRows: [row] });
  if (!migrated.ok) throw new Error(migrated.error);
  const result = editDevice(migrated.probeMap, {
    ...edited,
    originalName: "Renamed",
    config: {
      ...cloud.config,
      channel_labels: { TWC_one_00: "Purple — Updated" },
    },
  });
  if (!result.ok) throw new Error(result.error);
  expect(result.probeMap.probe_info).toEqual(migrated.probeMap.probe_info);
  expect(result.probeMap.probe_devices[0].ports).toEqual(["TWC_one_00", "TWC_two_01"]);
  expect(devicePortOptions(result.probeMap).filter((o) => o.value.startsWith("Renamed:"))).toEqual([
    {
      value: "Renamed:TWC_one_00",
      label: "Renamed -> Purple — Updated",
      cloudName: "Purple — Updated",
    },
  ]);
});

it("addDevice rejects a duplicate sanitized name", () => {
  const pm = (
    addDevice(empty(), {
      name: "ADS1115",
      module: "ads1115_adafruit",
      moduleData: ADS_MODULE,
      config: {},
    }) as {
      probeMap: ProbeMap;
    }
  ).probeMap;
  const r = addDevice(pm, {
    name: "ADS-1115",
    module: "ads1115_adafruit",
    moduleData: ADS_MODULE,
    config: {},
  });
  expect(r.ok).toBe(false);
});

it("addDevice rejects an all-punctuation name (empty after sanitize) [FIX 3]", () => {
  const r = addDevice(empty(), {
    name: "---",
    module: "ads1115_adafruit",
    moduleData: ADS_MODULE,
    config: {},
  });
  expect(r.ok).toBe(false);
});

it("editDevice keeps module/ports immutable and cascades the rename to probes [FIX 1]", () => {
  let pm = (
    addDevice(empty(), {
      name: "ADS1115",
      module: "ads1115_adafruit",
      moduleData: ADS_MODULE,
      config: {},
    }) as {
      probeMap: ProbeMap;
    }
  ).probeMap;
  pm = {
    ...pm,
    probe_info: [
      {
        name: "Grill",
        label: "Grill",
        type: "Primary",
        enabled: true,
        device: "ADS1115",
        port: "ADC0",
        profile: {},
      },
    ],
  };
  const r = editDevice(pm, { originalName: "ADS1115", newName: "Main ADC", config: {} });
  expect(r.ok).toBe(true);
  if (r.ok) {
    expect(r.probeMap.probe_devices[0].device).toBe("MainADC");
    expect(r.probeMap.probe_devices[0].ports).toEqual(["ADC0", "ADC1"]); // immutable
    expect(r.probeMap.probe_info[0].device).toBe("MainADC"); // cascaded
  }
});

it("editDevice rejects a rename to an existing different device's name", () => {
  let pm = empty();
  pm = (
    addDevice(pm, {
      name: "ADS1115",
      module: "ads1115_adafruit",
      moduleData: ADS_MODULE,
      config: {},
    }) as { probeMap: ProbeMap }
  ).probeMap;
  pm = (
    addDevice(pm, {
      name: "ADS2",
      module: "ads1115_adafruit",
      moduleData: ADS_MODULE,
      config: {},
    }) as { probeMap: ProbeMap }
  ).probeMap;
  const r = editDevice(pm, { originalName: "ADS1115", newName: "ADS2", config: {} });
  expect(r.ok).toBe(false);
});

it("editDevice returns ok:false when originalName matches no device", () => {
  const r = editDevice(empty(), { originalName: "NoSuchDevice", newName: "New", config: {} });
  expect(r.ok).toBe(false);
});

it("editDevice rename cascades to probe_info[].device even when a virtual device is present", () => {
  const pm: ProbeMap = {
    probe_devices: [
      {
        device: "ADS1115",
        module: "ads1115_adafruit",
        module_filename: "ads1115_adafruit",
        ports: ["ADC0"],
        config: {},
      },
      {
        device: "Avg",
        module: "virtual_average",
        module_filename: "virtual_average",
        ports: ["VIRT0"],
        config: { probes_list: ["Grill"] },
      },
    ],
    probe_info: [
      {
        name: "Grill",
        label: "Grill",
        type: "Aux",
        enabled: true,
        device: "ADS1115",
        port: "ADC0",
        profile: {},
      },
    ],
  };
  const r = editDevice(pm, { originalName: "ADS1115", newName: "ADC One", config: {} });
  expect(r.ok).toBe(true);
  if (r.ok) expect(r.probeMap.probe_info[0].device).toBe("ADCOne");
});

it("deleteDevice cascades probe deletion AND scrubs virtual probes_list [FIX 4]", () => {
  const pm: ProbeMap = {
    probe_devices: [
      {
        device: "ADS1115",
        module: "ads1115_adafruit",
        module_filename: "ads1115_adafruit",
        ports: ["ADC0"],
        config: {},
      },
      {
        device: "Avg",
        module: "virtual_average",
        module_filename: "virtual_average",
        ports: ["VIRT0"],
        config: { probes_list: ["Grill", "Probe2"] },
      },
    ],
    probe_info: [
      {
        name: "Grill",
        label: "Grill",
        type: "Aux",
        enabled: true,
        device: "ADS1115",
        port: "ADC0",
        profile: {},
      },
      {
        name: "Probe-2",
        label: "Probe2",
        type: "Aux",
        enabled: true,
        device: "Avg",
        port: "VIRT0",
        profile: {},
      },
    ],
  };
  const out = deleteDevice(pm, "ADS1115");
  expect(out.probe_devices.map((d) => d.device)).toEqual(["Avg"]);
  expect(out.probe_info.map((p) => p.label)).toEqual(["Probe2"]);
  expect(out.probe_devices[0].config.probes_list as string[]).toEqual(["Probe2"]); // "Grill" scrubbed
});

it("devicePortOptions builds device:port pairs", () => {
  const pm: ProbeMap = {
    probe_devices: [
      { device: "ADS1115", module: "m", module_filename: "m", ports: ["ADC0", "ADC1"], config: {} },
    ],
    probe_info: [],
  };
  expect(devicePortOptions(pm)).toEqual([
    { value: "ADS1115:ADC0", label: "ADS1115 -> ADC0" },
    { value: "ADS1115:ADC1", label: "ADS1115 -> ADC1" },
  ]);
});

it("availableProbes returns probe labels", () => {
  const pm: ProbeMap = {
    probe_devices: [],
    probe_info: [
      {
        name: "Grill",
        label: "Grill",
        type: "Primary",
        enabled: true,
        device: "D",
        port: "ADC0",
        profile: {},
      },
    ],
  };
  expect(availableProbes(pm)).toEqual(["Grill"]);
});
