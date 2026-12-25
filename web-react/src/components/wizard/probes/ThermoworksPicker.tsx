import type { ThermoworksRow, ThermoworksRowsResult } from "@pifire/core/contracts/wizard";
import { useState } from "react";

import { scanThermoworks } from "../../../helpers/wizard/wizardApi";

export interface ThermoworksPickerProps {
  value: string;
  apiKey: string;
  baseUrl: string;
  onPick: (row: ThermoworksRow) => void;
}

export function ThermoworksPicker({ value, apiKey, baseUrl, onPick }: ThermoworksPickerProps) {
  const [loading, setLoading] = useState(false);
  const [scan, setScan] = useState<{ key: string; result: ThermoworksRowsResult }>();
  // Do not offer a different account's results if the key changed during discovery.
  const key = apiKey.trim();
  const result = scan?.key === key ? scan.result : undefined;

  async function handleTest() {
    if (!key) {
      setScan({ key, result: { rows: [], error: "Enter a ThermoWorks Cloud API key first." } });
      return;
    }
    setLoading(true);
    setScan(undefined);
    try {
      setScan({ key, result: await scanThermoworks(baseUrl, key) });
    } catch {
      setScan({ key, result: { rows: [], error: "Could not connect to PiFire. Try again." } });
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="pf-field pf-field-column">
      <label>
        <span className="pf-field-label">Device Serial</span>
        <input className="pf-input" type="text" value={value} readOnly />
      </label>
      <button type="button" onClick={() => void handleTest()} disabled={loading}>
        {loading ? "Connecting…" : "Test Connection"}
      </button>
      {result?.error && <p role="alert">{result.error}</p>}
      {result && result.rows.length > 0 && (
        <small>Select a device, then choose individual probes by name under Ports.</small>
      )}
      {result?.rows.map((row) => {
        const names = Object.values(row.channel_labels);
        return (
          <button type="button" key={row.serial} onClick={() => onPick(row)}>
            {row.label} ({row.serial}) — {names.length} {names.length === 1 ? "probe" : "probes"}
            {names.length > 0 && `: ${names.join(", ")}`}
          </button>
        );
      })}
    </div>
  );
}
