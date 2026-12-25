import type { ThermoworksRow } from "@pifire/core/contracts/wizard";
import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";

import { ThermoworksPicker } from "../../../../../src/components/wizard/probes/ThermoworksPicker";
import { scanThermoworks } from "../../../../../src/helpers/wizard/wizardApi";

rs.mock("../../../../../src/helpers/wizard/wizardApi", () => ({
  scanThermoworks: rs.fn(),
}));

afterEach(cleanup);

describe("ThermoworksPicker", () => {
  const rows: ThermoworksRow[] = [
    {
      label: "Purple",
      serial: "device1",
      legacy_serial: "SN1",
      channel_labels: { TWC_abc_00: "Purple — Internal" },
      legacy_ports: { TWC0: "TWC_abc_00" },
    },
    {
      label: "Pink",
      serial: "device2",
      legacy_serial: "SN2",
      channel_labels: { TWC_xyz_01: "Pink — Sensor 1", TWC_xyz_03: "Pink — Sensor 3" },
      legacy_ports: { TWC0: "TWC_xyz_01", TWC2: "TWC_xyz_03" },
    },
  ];

  it("applies the entire account in one request and groups the preview without a picker", async () => {
    rs.mocked(scanThermoworks).mockClear().mockResolvedValueOnce({ rows, error: null });
    const onDiscover = rs.fn();
    render(<ThermoworksPicker apiKey=" secret " baseUrl="" onDiscover={onDiscover} />);
    fireEvent.click(screen.getByRole("button", { name: /test connection/i }));
    const pink = await screen.findByRole("group", { name: "Pink" });
    expect(within(pink).getByText("Pink — Sensor 1")).toBeInTheDocument();
    expect(within(pink).getByText("Pink — Sensor 3")).toBeInTheDocument();
    expect(
      within(screen.getByRole("group", { name: "Purple" })).getByText("Purple — Internal"),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("button")).toHaveLength(1);
    expect(screen.queryByText(/TWC_|device1|SN2/)).not.toBeInTheDocument();
    expect(scanThermoworks).toHaveBeenCalledTimes(1);
    expect(scanThermoworks).toHaveBeenCalledWith("", "secret");
    expect(onDiscover).toHaveBeenCalledWith(rows);
  });

  it("ignores a late response even when the old key is re-entered", async () => {
    rs.mocked(scanThermoworks).mockResolvedValueOnce({ rows, error: null });
    const onDiscover = rs.fn();
    const picker = (apiKey: string) => (
      <ThermoworksPicker apiKey={apiKey} baseUrl="" onDiscover={onDiscover} />
    );
    const { rerender } = render(picker("original"));
    fireEvent.click(screen.getByRole("button", { name: /test connection/i }));
    rerender(picker("other"));
    rerender(picker("original"));
    await act(async () => {
      await Promise.resolve();
    });
    expect(onDiscover).not.toHaveBeenCalled();
    expect(screen.queryByText(/Purple/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /test connection/i })).toBeEnabled();
  });

  it("suggests how to recover when no channels are found", async () => {
    rs.mocked(scanThermoworks).mockResolvedValueOnce({ rows: [], error: null });
    render(<ThermoworksPicker apiKey="x" baseUrl="" onDiscover={rs.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: /test connection/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/no .*channels.*try again/i);
  });

  it("renders the connection error", async () => {
    rs.mocked(scanThermoworks).mockResolvedValueOnce({
      rows: [],
      error: "API key rejected.",
    });
    render(<ThermoworksPicker apiKey="x" baseUrl="" onDiscover={rs.fn()} />);

    fireEvent.click(screen.getByRole("button", { name: /test connection/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent("API key rejected.");
  });

  it("keeps the key out of network failure messages", async () => {
    rs.mocked(scanThermoworks).mockRejectedValueOnce(new Error("secret-key"));
    render(<ThermoworksPicker apiKey="secret-key" baseUrl="" onDiscover={rs.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: /test connection/i }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/connect/i);
    expect(alert).not.toHaveTextContent("secret-key");
  });
});
