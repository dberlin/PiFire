import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { ThermoworksPicker } from "../../../../../src/components/wizard/probes/ThermoworksPicker";
import { scanThermoworks } from "../../../../../src/helpers/wizard/wizardApi";

rs.mock("../../../../../src/helpers/wizard/wizardApi", () => ({
  scanThermoworks: rs.fn(),
}));

afterEach(cleanup);

describe("ThermoworksPicker", () => {
  it("renders the current value as read-only", () => {
    render(<ThermoworksPicker value="SN123" apiKey="x" baseUrl="" onPick={rs.fn()} />);
    expect(screen.getByRole("textbox")).toHaveValue("SN123");
    expect(screen.getByRole("textbox")).toHaveAttribute("readonly");
  });

  it("lists just the discovered probes by name and returns the selected device", async () => {
    const device = {
      label: "Signals",
      type: "signals",
      serial: "SN123",
      num_channels: 3,
      channel_labels: { TWC0: "Pink", TWC2: "Purple" },
    };
    rs.mocked(scanThermoworks).mockResolvedValueOnce({
      rows: [device],
      error: null,
    });
    const onPick = rs.fn();
    render(<ThermoworksPicker value="" apiKey="secret" baseUrl="" onPick={onPick} />);

    fireEvent.click(screen.getByRole("button", { name: /test connection/i }));
    const row = await screen.findByRole("button", {
      name: /Signals \(SN123\).*2 probes.*Pink.*Purple/,
    });
    expect(scanThermoworks).toHaveBeenCalledWith("", "secret");
    fireEvent.click(row);
    expect(onPick).toHaveBeenCalledWith(device);
  });

  it("renders the connection error", async () => {
    rs.mocked(scanThermoworks).mockResolvedValueOnce({
      rows: [],
      error: "API key rejected.",
    });
    render(<ThermoworksPicker value="" apiKey="x" baseUrl="" onPick={rs.fn()} />);

    fireEvent.click(screen.getByRole("button", { name: /test connection/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent("API key rejected.");
  });

  it("keeps the key out of network failure messages", async () => {
    rs.mocked(scanThermoworks).mockRejectedValueOnce(new Error("secret-key"));
    render(<ThermoworksPicker value="" apiKey="secret-key" baseUrl="" onPick={rs.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: /test connection/i }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/connect/i);
    expect(alert).not.toHaveTextContent("secret-key");
  });
});
