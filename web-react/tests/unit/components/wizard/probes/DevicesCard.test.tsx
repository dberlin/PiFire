import type { ProbeMap, ProbeModuleData, ThermoworksRow } from "@pifire/core/contracts/wizard";
import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { DevicesCard } from "../../../../../src/components/wizard/probes/DevicesCard";
import { expectConsole } from "../../../../consoleGuard";

rs.mock("../../../../../src/helpers/wizard/wizardApi", () => ({
  validateBusKinds: rs.fn(async () => ({ ok: true })),
  scanThermoworks: rs.fn(),
}));

import { scanThermoworks, validateBusKinds } from "../../../../../src/helpers/wizard/wizardApi";

beforeEach(() => {
  (validateBusKinds as ReturnType<typeof rs.fn>).mockClear();
});

afterEach(cleanup);

const modules: Record<string, ProbeModuleData> = {
  ads1115_adafruit: {
    friendly_name: "ADS1115 Adafruit",
    filename: "ads1115_adafruit",
    image: "ads1115.png",
    device_specific: {
      ports: ["ADC0", "ADC1"],
      type: "adc",
      config: [
        {
          label: "i2c_bus_addr",
          friendly_name: "I2C Bus Address",
          type: "list",
          default: "0x48",
          list_values: ["0x48"],
          list_labels: ["0x48"],
        },
      ],
    },
  },
};
const emptyMap: ProbeMap = { probe_devices: [], probe_info: [] };

it("lists existing devices with module name", () => {
  const pm: ProbeMap = {
    probe_devices: [
      {
        device: "ADS1115",
        module: "ads1115_adafruit",
        module_filename: "ads1115_adafruit",
        ports: ["ADC0"],
        config: {},
      },
    ],
    probe_info: [],
  };
  render(<DevicesCard probeMap={pm} modules={modules} baseUrl="" onChange={rs.fn()} />);
  expect(screen.getByText("ADS1115")).toBeInTheDocument();
  expect(screen.getByRole("cell", { name: "ADS1115 Adafruit" })).toBeInTheDocument();
});

it("adding a device runs the reducer and emits the new probe_map", async () => {
  const onChange = rs.fn();
  render(<DevicesCard probeMap={emptyMap} modules={modules} baseUrl="" onChange={onChange} />);
  fireEvent.change(screen.getByLabelText(/add device module/i), {
    target: { value: "ads1115_adafruit" },
  });
  // default name pre-filled from friendly_name -> "ADS1115Adafruit"
  fireEvent.click(screen.getByRole("button", { name: /^add$/i }));
  await waitFor(() =>
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({
        probe_devices: expect.arrayContaining([
          expect.objectContaining({ device: "ADS1115Adafruit" }),
        ]),
      }),
    ),
  );
});

const tw: ProbeModuleData = {
  friendly_name: "ThermoWorks Cloud",
  filename: "thermoworks_account",
  device_specific: {
    type: "network",
    ports: [],
    config: [
      {
        label: "api_key",
        friendly_name: "API Key",
        type: "string",
        description: "ThermoWorks Cloud → Settings → Account Settings → Integrations",
      },
      {
        label: "channel_labels",
        friendly_name: "Channels",
        type: "string",
        hidden: true,
        default: null,
      },
      { label: "poll_interval", friendly_name: "Poll interval", type: "int", default: 30, min: 15 },
    ],
  },
};
const discovered: ThermoworksRow[] = [
  {
    label: "Purple",
    serial: "S1",
    legacy_serial: "OTHER",
    channel_labels: { TWC_one_00: "Purple — Internal" },
    legacy_ports: { TWC0: "TWC_one_00" },
  },
  {
    label: "Pink",
    serial: "S2",
    legacy_serial: "OLD",
    channel_labels: { TWC_two_01: "Pink — Sensor 1" },
    legacy_ports: { TWC0: "TWC_two_01" },
  },
];
const accountLabels = { ...discovered[0].channel_labels, ...discovered[1].channel_labels };

it("adds all discovered channels without selecting a device or creating any probes", async () => {
  const onChange = rs.fn();
  rs.mocked(scanThermoworks).mockClear().mockResolvedValueOnce({ rows: discovered, error: null });
  render(
    <DevicesCard
      probeMap={emptyMap}
      modules={{ thermoworks_cloud: tw }}
      baseUrl=""
      onChange={onChange}
    />,
  );
  fireEvent.change(screen.getByLabelText(/add device module/i), {
    target: { value: "thermoworks_cloud" },
  });
  expect(screen.queryByLabelText(/Device Serial/i)).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("API Key"), { target: { value: " api-key " } });
  fireEvent.click(screen.getByRole("button", { name: "Test Connection" }));
  await screen.findByText("Purple — Internal");
  expect(screen.getByText("Pink — Sensor 1")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  await waitFor(() =>
    expect(onChange).toHaveBeenCalledWith({
      probe_devices: [
        {
          device: "ThermoWorksCloud",
          module: "thermoworks_cloud",
          module_filename: "thermoworks_account",
          config: { api_key: "api-key", poll_interval: 30, channel_labels: accountLabels },
          ports: Object.keys(accountLabels),
        },
      ],
      probe_info: [],
    }),
  );
  expect(scanThermoworks).toHaveBeenCalledTimes(1);
});

it("replaces a legacy login and migrates only the matching device's probe", async () => {
  const pm: ProbeMap = {
    probe_devices: [
      {
        device: "Wireless",
        module: "thermoworks_cloud",
        module_filename: "thermoworks_cloud",
        ports: ["TWC0", "TWC1"],
        config: {
          email: "old@example.com",
          password: "old-password",
          device_serial: "OLD",
          num_probes: 1,
          poll_interval: 60,
        },
      },
    ],
    probe_info: [
      {
        device: "Wireless",
        port: "TWC0",
        name: "Old name",
        label: "Oldname",
        enabled: true,
        type: "Food",
        profile: {},
      },
    ],
  };
  const onChange = rs.fn();
  rs.mocked(scanThermoworks).mockClear().mockResolvedValueOnce({ rows: discovered, error: null });
  render(
    <DevicesCard
      probeMap={pm}
      modules={{ thermoworks_cloud: tw }}
      baseUrl=""
      onChange={onChange}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  const key = screen.getByLabelText("API Key");
  expect(key).toHaveAttribute("type", "password");
  expect(key).toHaveValue("");
  expect(screen.getByText(/Account Settings → Integrations/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Test Connection" }));
  expect(screen.getByRole("alert")).toHaveTextContent(/API key/i);
  expect(scanThermoworks).not.toHaveBeenCalled();
  fireEvent.change(key, { target: { value: "new-key" } });
  fireEvent.click(screen.getByRole("button", { name: "Test Connection" }));
  await screen.findByText("Pink — Sensor 1");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(onChange).toHaveBeenCalled());
  expect(onChange.mock.calls[0][0].probe_devices[0]).toEqual({
    ...pm.probe_devices[0],
    module_filename: tw.filename,
    ports: Object.keys(accountLabels),
    config: { api_key: "new-key", channel_labels: accountLabels, poll_interval: 60 },
  });
  expect(onChange.mock.calls[0][0].probe_info).toEqual([
    { ...pm.probe_info[0], port: "TWC_two_01" },
  ]);
});

it("requires a fresh discovery after changing the API key", async () => {
  const onChange = rs.fn();
  rs.mocked(scanThermoworks).mockResolvedValueOnce({ rows: discovered, error: null });
  render(
    <DevicesCard
      probeMap={emptyMap}
      modules={{ thermoworks_cloud: tw }}
      baseUrl=""
      onChange={onChange}
    />,
  );
  fireEvent.change(screen.getByLabelText(/add device module/i), {
    target: { value: "thermoworks_cloud" },
  });
  const key = screen.getByLabelText("API Key");
  fireEvent.change(key, { target: { value: "one" } });
  fireEvent.click(screen.getByRole("button", { name: "Test Connection" }));
  await screen.findByText("Pink — Sensor 1");
  fireEvent.change(key, { target: { value: "two" } });
  expect(screen.queryByText("Pink — Sensor 1")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  expect(screen.getByRole("alert")).toHaveTextContent(/Test Connection/);
  expect(onChange).not.toHaveBeenCalled();
});

it("rescans a saved account without retargeting a probe from a missing device", async () => {
  const account = {
    device: "Wireless",
    module: "thermoworks_cloud",
    module_filename: tw.filename,
    ports: Object.keys(accountLabels),
    config: { api_key: "stored", channel_labels: accountLabels, poll_interval: 45 },
  };
  const pm: ProbeMap = {
    probe_devices: [account],
    probe_info: [
      {
        device: "Wireless",
        port: "TWC_two_01",
        name: "Custom",
        label: "Custom",
        type: "Aux",
        enabled: false,
        profile: {},
      },
    ],
  };
  const onChange = rs.fn();
  rs.mocked(scanThermoworks).mockResolvedValueOnce({ rows: [discovered[0]], error: null });
  render(
    <DevicesCard
      probeMap={pm}
      modules={{ thermoworks_cloud: tw }}
      baseUrl=""
      onChange={onChange}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  expect(screen.getByLabelText("API Key")).toHaveValue("stored");
  fireEvent.click(screen.getByRole("button", { name: "Test Connection" }));
  await screen.findByText("Purple — Internal");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(onChange).toHaveBeenCalledWith({
      probe_devices: [
        {
          ...account,
          ports: ["TWC_one_00", "TWC_two_01"],
          config: { ...account.config, channel_labels: discovered[0].channel_labels },
        },
      ],
      probe_info: pm.probe_info,
    }),
  );
});

it("surfaces a duplicate-name error without emitting", async () => {
  const pm: ProbeMap = {
    probe_devices: [
      {
        device: "ADS1115Adafruit",
        module: "ads1115_adafruit",
        module_filename: "ads1115_adafruit",
        ports: ["ADC0"],
        config: {},
      },
    ],
    probe_info: [],
  };
  const onChange = rs.fn();
  render(<DevicesCard probeMap={pm} modules={modules} baseUrl="" onChange={onChange} />);
  fireEvent.change(screen.getByLabelText(/add device module/i), {
    target: { value: "ads1115_adafruit" },
  });
  fireEvent.click(screen.getByRole("button", { name: /^add$/i }));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/already exists/i));
  expect(onChange).not.toHaveBeenCalled();
  expect(validateBusKinds).not.toHaveBeenCalled();
});

it("blocks an add whose bus kind conflicts and shows the detail [inline validate]", async () => {
  (validateBusKinds as ReturnType<typeof rs.fn>).mockResolvedValueOnce({
    ok: false,
    detail: "'basic' I2C can't share a process with a USB-HID bus",
  });
  const onChange = rs.fn();
  render(<DevicesCard probeMap={emptyMap} modules={modules} baseUrl="" onChange={onChange} />);
  fireEvent.change(screen.getByLabelText(/add device module/i), {
    target: { value: "ads1115_adafruit" },
  });
  fireEvent.click(screen.getByRole("button", { name: /^add$/i }));
  expect(await screen.findByRole("alert")).toHaveTextContent(/USB-HID/i);
  expect(onChange).not.toHaveBeenCalled();
});

it("emits when the bus kind validates clean", async () => {
  const onChange = rs.fn();
  render(<DevicesCard probeMap={emptyMap} modules={modules} baseUrl="" onChange={onChange} />);
  fireEvent.change(screen.getByLabelText(/add device module/i), {
    target: { value: "ads1115_adafruit" },
  });
  fireEvent.click(screen.getByRole("button", { name: /^add$/i }));
  await waitFor(() => expect(onChange).toHaveBeenCalled());
});

it("proceeds (fail-open) when validateBusKinds rejects [inline validate]", async () => {
  (validateBusKinds as ReturnType<typeof rs.fn>).mockRejectedValueOnce(new Error("network"));
  // Proceeding is right; proceeding without a trace is not.
  expectConsole("warn", /bus-kind validation unavailable.*network/);
  const onChange = rs.fn();
  render(<DevicesCard probeMap={emptyMap} modules={modules} baseUrl="" onChange={onChange} />);
  fireEvent.change(screen.getByLabelText(/add device module/i), {
    target: { value: "ads1115_adafruit" },
  });
  fireEvent.click(screen.getByRole("button", { name: /^add$/i }));
  await waitFor(() => expect(onChange).toHaveBeenCalled());
});

// Deleting a device CASCADES (probeReducer.deleteDevice): every probe sitting
// on it goes too. These four cases pin that the user is told so first.
const pmWithAttachedProbe: ProbeMap = {
  probe_devices: [
    {
      device: "ADS1115",
      module: "ads1115_adafruit",
      module_filename: "ads1115_adafruit",
      ports: ["ADC0"],
      config: {},
    },
  ],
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

describe("deleting a device", () => {
  it("cancels a pending cascade when the device becomes protected", () => {
    const onChange = rs.fn();
    const props = { probeMap: pmWithAttachedProbe, modules, baseUrl: "", onChange };
    const { rerender } = render(<DevicesCard {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(screen.getByRole("button", { name: "Confirm" })).toBeInTheDocument();
    rerender(<DevicesCard {...props} lockedDevices={new Set(["ADS1115"])} />);
    expect(screen.queryByRole("button", { name: "Confirm" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("asks first instead of deleting on the click", () => {
    const onChange = rs.fn();
    render(
      <DevicesCard
        probeMap={pmWithAttachedProbe}
        modules={modules}
        baseUrl=""
        onChange={onChange}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^delete$/i }));
    expect(screen.getByText("Delete Probe Device?")).toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("names the cascade in the dialog", () => {
    render(
      <DevicesCard
        probeMap={pmWithAttachedProbe}
        modules={modules}
        baseUrl=""
        onChange={rs.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^delete$/i }));
    expect(
      screen.getByText("All probes associated with this device will also be deleted."),
    ).toBeInTheDocument();
  });

  it("cancelling closes the dialog and deletes nothing", () => {
    const onChange = rs.fn();
    render(
      <DevicesCard
        probeMap={pmWithAttachedProbe}
        modules={modules}
        baseUrl=""
        onChange={onChange}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^delete$/i }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByText("Delete Probe Device?")).not.toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByText("ADS1115")).toBeInTheDocument();
  });

  it("confirming emits the cascade-updated map exactly once", () => {
    const onChange = rs.fn();
    render(
      <DevicesCard
        probeMap={pmWithAttachedProbe}
        modules={modules}
        baseUrl=""
        onChange={onChange}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^delete$/i }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(onChange).toHaveBeenCalledTimes(1);
    // Both halves matter: the device row AND the probe that rode on it.
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ probe_devices: [], probe_info: [] }),
    );
    expect(screen.queryByText("Delete Probe Device?")).not.toBeInTheDocument();
  });
});

it("opening edit backfills manifest defaults absent from saved config", () => {
  const pm: ProbeMap = {
    probe_devices: [
      {
        device: "ADS1115",
        module: "ads1115_adafruit",
        module_filename: "ads1115_adafruit",
        ports: ["ADC0"],
        config: {},
      },
    ],
    probe_info: [],
  };
  render(<DevicesCard probeMap={pm} modules={modules} baseUrl="" onChange={rs.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: /edit/i }));
  expect(screen.getByDisplayValue("0x48")).toBeInTheDocument();
});

it("cancelling the form clears it without emitting", () => {
  const pm: ProbeMap = {
    probe_devices: [
      {
        device: "ADS1115",
        module: "ads1115_adafruit",
        module_filename: "ads1115_adafruit",
        ports: ["ADC0"],
        config: {},
      },
    ],
    probe_info: [],
  };
  const onChange = rs.fn();
  render(<DevicesCard probeMap={pm} modules={modules} baseUrl="" onChange={onChange} />);
  fireEvent.click(screen.getByRole("button", { name: /edit/i }));
  fireEvent.click(screen.getByRole("button", { name: /cancel/i }));
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(onChange).not.toHaveBeenCalled();
});

describe("module select placeholder", () => {
  it("selecting the empty placeholder option does not open a form", () => {
    render(<DevicesCard probeMap={emptyMap} modules={modules} baseUrl="" onChange={rs.fn()} />);
    fireEvent.change(screen.getByLabelText(/add device module/i), { target: { value: "" } });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});
