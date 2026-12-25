import type { ProbeMap, ProbeProfile } from "@pifire/core/contracts/wizard";
import { afterEach, expect, it, rs } from "@rstest/core";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { PortsCard } from "../../../../../src/components/wizard/probes/PortsCard";

afterEach(cleanup);

const profiles: ProbeProfile[] = [{ A: 1, B: 2, C: 3, id: "PT-1000", name: "PT-1000" }];
const pmWith = (info: ProbeMap["probe_info"]): ProbeMap => ({
  probe_devices: [
    {
      device: "ADS1115",
      module: "ads1115_adafruit",
      module_filename: "ads1115_adafruit",
      ports: ["ADC0", "ADC1"],
      config: {},
    },
  ],
  probe_info: info,
});

it("lists probes and shows profile name only for ADC ports", () => {
  const pm = pmWith([
    {
      name: "Grill",
      label: "Grill",
      type: "Primary",
      enabled: true,
      device: "ADS1115",
      port: "ADC0",
      profile: { A: 1, B: 2, C: 3, id: "PT-1000", name: "PT-1000" },
    },
    {
      name: "Avg",
      label: "Avg",
      type: "Aux",
      enabled: true,
      device: "Avg",
      port: "VIRT0",
      profile: {},
    },
  ]);
  render(<PortsCard probeMap={pm} profiles={profiles} onChange={rs.fn()} />);
  expect(screen.getByText("PT-1000")).toBeInTheDocument();
  expect(screen.getByText("NA")).toBeInTheDocument();
});

const onePrimary = (): ProbeMap["probe_info"] => [
  {
    name: "Grill",
    label: "Grill",
    type: "Primary",
    enabled: true,
    device: "ADS1115",
    port: "ADC0",
    profile: {},
  },
];

it("shows discovered probe names and saves stable ports without renaming custom probes", () => {
  const pm = pmWith(onePrimary());
  pm.probe_devices.push({
    device: "Signals",
    module: "thermoworks_cloud",
    module_filename: "thermoworks_account",
    ports: ["TWC_pink_01", "TWC_purple_00"],
    config: {
      channel_labels: { TWC_pink_01: "Pink — Sensor 1", TWC_purple_00: "Purple — Internal" },
    },
  });
  pm.probe_info.push({
    name: "Brisket",
    label: "Brisket",
    enabled: true,
    type: "Food",
    device: "Signals",
    port: "TWC_pink_01",
    profile: {},
  });
  const onChange = rs.fn();
  render(<PortsCard probeMap={pm} profiles={profiles} onChange={onChange} />);
  expect(screen.getByText("Brisket")).toBeInTheDocument();
  expect(screen.getByText("Pink — Sensor 1")).toBeInTheDocument();
  expect(screen.getAllByRole("button", { name: /^Add / })).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "Add Probe" }));
  expect(screen.getByRole("option", { name: "Signals -> Pink — Sensor 1" })).toHaveValue(
    "Signals:TWC_pink_01",
  );
  expect(screen.getByRole("option", { name: "Signals -> Purple — Internal" })).toHaveValue(
    "Signals:TWC_purple_00",
  );
  expect(screen.queryByText(/TWC/)).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText(/Device & Port/), {
    target: { value: "Signals:TWC_purple_00" },
  });
  expect(screen.getByDisplayValue("Purple — Internal")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  expect(onChange).toHaveBeenCalledWith(
    expect.objectContaining({
      probe_info: expect.arrayContaining([
        expect.objectContaining({ name: "Purple — Internal", port: "TWC_purple_00", type: "Food" }),
      ]),
    }),
  );
});

it("keeps an unavailable cloud mapping editable but never offers it for new probes", () => {
  const pm: ProbeMap = {
    probe_devices: [
      {
        device: "Account",
        module: "thermoworks_cloud",
        module_filename: "thermoworks_account",
        ports: ["TWC_xyz_01"],
        config: { channel_labels: { TWC_xyz_01: "Pink — Sensor 1" } },
      },
    ],
    probe_info: [{ ...onePrimary()[0], device: "Account", port: "TWC_missing_00" }],
  };
  const onChange = rs.fn();
  render(<PortsCard probeMap={pm} profiles={profiles} onChange={onChange} />);
  expect(screen.getByText(/unavailable/i)).toBeInTheDocument();
  expect(screen.queryByText(/TWC|NaN/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Add Probe" }));
  expect(screen.queryByRole("option", { name: /unavailable/i })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  const port = screen.getByLabelText(/Device & Port/);
  expect(port).toHaveValue("Account:TWC_missing_00");
  expect(screen.getByRole("option", { name: /unavailable/i })).toBeInTheDocument();
  fireEvent.change(port, { target: { value: "Account:TWC_xyz_01" } });
  expect(screen.getByLabelText(/Probe Name/)).toHaveValue("Grill");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(onChange).toHaveBeenCalledWith({
    ...pm,
    probe_info: [{ ...pm.probe_info[0], port: "TWC_xyz_01" }],
  });
});

it("rejects an add if the selected channel disappears during a rescan", () => {
  const pm = pmWith(onePrimary());
  const account = {
    device: "Account",
    module: "thermoworks_cloud",
    module_filename: "thermoworks_account",
  };
  pm.probe_devices.push({
    ...account,
    ports: ["TWC_orig_01"],
    config: { channel_labels: { TWC_orig_01: "Pink — Sensor 1" } },
  });
  const onChange = rs.fn();
  const { rerender } = render(<PortsCard probeMap={pm} profiles={profiles} onChange={onChange} />);
  fireEvent.click(screen.getByRole("button", { name: "Add Probe" }));
  fireEvent.change(screen.getByLabelText(/Device & Port/), {
    target: { value: "Account:TWC_orig_01" },
  });
  expect(screen.getByLabelText(/Probe Name/)).toHaveValue("Pink — Sensor 1");
  const refreshed = pmWith(onePrimary());
  refreshed.probe_devices.push({
    ...account,
    ports: ["TWC_new_01"],
    config: { channel_labels: { TWC_new_01: "Pink — Sensor 1" } },
  });
  rerender(<PortsCard probeMap={refreshed} profiles={profiles} onChange={onChange} />);
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  expect(screen.getByRole("alert")).toHaveTextContent(/no longer available/i);
  expect(onChange).not.toHaveBeenCalled();
});

it("closes an open pit edit if the grill starts", () => {
  const onChange = rs.fn();
  const props = { probeMap: pmWith(onePrimary()), profiles, onChange };
  const { rerender } = render(<PortsCard {...props} />);
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  expect(screen.getByRole("dialog", { name: "edit probe" })).toBeInTheDocument();
  rerender(<PortsCard {...props} lockedLabels={new Set(["Grill"])} />);
  expect(screen.queryByRole("dialog", { name: "edit probe" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Edit" })).toBeDisabled();
  expect(onChange).not.toHaveBeenCalled();
});

it("deleting a probe asks first instead of deleting on the click", () => {
  const onChange = rs.fn();
  render(<PortsCard probeMap={pmWith(onePrimary())} profiles={profiles} onChange={onChange} />);
  fireEvent.click(screen.getByRole("button", { name: /^delete$/i }));
  expect(screen.getByText("Delete Probe?")).toBeInTheDocument();
  expect(onChange).not.toHaveBeenCalled();
});

it("cancelling the delete dialog closes it and deletes nothing", () => {
  const onChange = rs.fn();
  render(<PortsCard probeMap={pmWith(onePrimary())} profiles={profiles} onChange={onChange} />);
  fireEvent.click(screen.getByRole("button", { name: /^delete$/i }));
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByText("Delete Probe?")).not.toBeInTheDocument();
  expect(onChange).not.toHaveBeenCalled();
});

it("confirming the delete emits the updated map", () => {
  const onChange = rs.fn();
  render(<PortsCard probeMap={pmWith(onePrimary())} profiles={profiles} onChange={onChange} />);
  fireEvent.click(screen.getByRole("button", { name: /^delete$/i }));
  fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
  expect(onChange).toHaveBeenCalledTimes(1);
  expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ probe_info: [] }));
  expect(screen.queryByText("Delete Probe?")).not.toBeInTheDocument();
});

it("deleting the only Primary while a probe remains surfaces the guard error", () => {
  const pm = pmWith([
    ...onePrimary(),
    {
      name: "Food",
      label: "Food",
      type: "Food",
      enabled: true,
      device: "ADS1115",
      port: "ADC1",
      profile: {},
    },
  ]);
  const onChange = rs.fn();
  render(<PortsCard probeMap={pm} profiles={profiles} onChange={onChange} />);
  fireEvent.click(screen.getAllByRole("button", { name: /^delete$/i })[0]); // Grill (Primary)
  // The invariant is enforced after the confirmation, not instead of it: the
  // dialog closes either way and the guard error takes over the alert slot.
  fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
  expect(screen.queryByText("Delete Probe?")).not.toBeInTheDocument();
  expect(screen.getByRole("alert")).toHaveTextContent(/Primary/i);
  expect(onChange).not.toHaveBeenCalled();
});

it("editing a probe emits the updated map", () => {
  const pm = pmWith([
    {
      name: "Grill",
      label: "Grill",
      type: "Primary",
      enabled: true,
      device: "ADS1115",
      port: "ADC0",
      profile: {},
    },
  ]);
  const onChange = rs.fn();
  render(<PortsCard probeMap={pm} profiles={profiles} onChange={onChange} />);
  fireEvent.click(screen.getByRole("button", { name: /edit/i }));
  fireEvent.change(screen.getByLabelText(/probe name/i), {
    target: { value: "GrillTop" },
  });
  fireEvent.click(screen.getByRole("button", { name: /^add$|save/i }));
  expect(onChange).toHaveBeenCalledWith(
    expect.objectContaining({
      probe_info: expect.arrayContaining([expect.objectContaining({ label: "GrillTop" })]),
    }),
  );
});

it("cancelling the form clears it without emitting", () => {
  const pm = pmWith([
    {
      name: "Grill",
      label: "Grill",
      type: "Primary",
      enabled: true,
      device: "ADS1115",
      port: "ADC0",
      profile: {},
    },
  ]);
  const onChange = rs.fn();
  render(<PortsCard probeMap={pm} profiles={profiles} onChange={onChange} />);
  fireEvent.click(screen.getByRole("button", { name: /edit/i }));
  fireEvent.click(screen.getByRole("button", { name: /cancel/i }));
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(onChange).not.toHaveBeenCalled();
});

it("an add validation error surfaces inside the form dialog without emitting", () => {
  const pm = pmWith([
    {
      name: "Grill",
      label: "Grill",
      type: "Primary",
      enabled: true,
      device: "ADS1115",
      port: "ADC0",
      profile: {},
    },
  ]);
  const onChange = rs.fn();
  render(<PortsCard probeMap={pm} profiles={profiles} onChange={onChange} />);
  fireEvent.click(screen.getByRole("button", { name: /add probe/i }));
  // Leave name blank -- addProbe rejects an empty name.
  fireEvent.click(screen.getByRole("button", { name: /^add$|save/i }));
  expect(screen.getByRole("alert")).toHaveTextContent(/name/i);
  expect(onChange).not.toHaveBeenCalled();
});

it("disables row Edit/Delete buttons while the Add-Probe form is open", () => {
  const pm = pmWith([
    {
      name: "Grill",
      label: "Grill",
      type: "Primary",
      enabled: true,
      device: "ADS1115",
      port: "ADC0",
      profile: {},
    },
  ]);
  render(<PortsCard probeMap={pm} profiles={profiles} onChange={rs.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: /add probe/i }));
  expect(screen.getByRole("button", { name: /^edit$/i })).toBeDisabled();
  expect(screen.getByRole("button", { name: /^delete$/i })).toBeDisabled();
});

it("disables row Edit/Delete buttons while the edit form is open", () => {
  const pm = pmWith([
    {
      name: "Grill",
      label: "Grill",
      type: "Primary",
      enabled: true,
      device: "ADS1115",
      port: "ADC0",
      profile: {},
    },
  ]);
  render(<PortsCard probeMap={pm} profiles={profiles} onChange={rs.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: /^edit$/i }));
  expect(screen.getByRole("button", { name: /^edit$/i })).toBeDisabled();
  expect(screen.getByRole("button", { name: /^delete$/i })).toBeDisabled();
});

it("adding a probe emits the new map", () => {
  const onChange = rs.fn();
  render(<PortsCard probeMap={pmWith([])} profiles={profiles} onChange={onChange} />);
  fireEvent.click(screen.getByRole("button", { name: /add probe/i }));
  fireEvent.change(screen.getByLabelText(/probe name/i), {
    target: { value: "Grill" },
  });
  fireEvent.change(screen.getByLabelText(/device & port/i), {
    target: { value: "ADS1115:ADC0" },
  });
  fireEvent.change(screen.getByLabelText(/probe type/i), {
    target: { value: "Primary" },
  });
  fireEvent.click(screen.getByRole("button", { name: /^add$|save/i }));
  expect(onChange).toHaveBeenCalledWith(
    expect.objectContaining({
      probe_info: expect.arrayContaining([
        expect.objectContaining({
          label: "Grill",
          device: "ADS1115",
          port: "ADC0",
        }),
      ]),
    }),
  );
});
