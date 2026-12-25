import type { ThermoworksRow, ThermoworksRowsResult } from "@pifire/core/contracts/wizard";
import { useLayoutEffect, useRef, useState } from "react";

import { scanThermoworks } from "../../../helpers/wizard/wizardApi";

export interface ThermoworksPickerProps {
  apiKey: string;
  baseUrl: string;
  onStart?: () => void;
  onDiscover: (rows: ThermoworksRow[]) => void;
}

export function ThermoworksPicker({
  apiKey,
  baseUrl,
  onStart,
  onDiscover,
}: ThermoworksPickerProps) {
  const key = apiKey.trim();
  const request = useRef<AbortController | null>(null);
  // undefined = idle, null = waiting for the account response.
  const [result, setResult] = useState<ThermoworksRowsResult | null>();
  const [account, setAccount] = useState({ key, baseUrl });
  if (account.key !== key || account.baseUrl !== baseUrl) {
    setAccount({ key, baseUrl });
    setResult(undefined);
  }
  const loading = result === null;

  useLayoutEffect(() => {
    // Invalidate even if the user changes the key back or reopens the form.
    const controller = new AbortController();
    request.current = controller;
    return () => controller.abort();
  }, [key, baseUrl]);

  async function handleTest() {
    if (!key) {
      setResult({ rows: [], error: "Enter a ThermoWorks Cloud API key first." });
      return;
    }
    const signal = request.current?.signal;
    onStart?.();
    setResult(null);
    let response: ThermoworksRowsResult;
    try {
      response = await scanThermoworks(baseUrl, key);
    } catch {
      response = { rows: [], error: "Could not connect to PiFire. Try again." };
    }
    if (signal?.aborted) return;
    if (!response.error && !response.rows.some((row) => Object.keys(row.channel_labels).length)) {
      setResult({
        rows: [],
        error: "No probe channels found. Check your devices in ThermoWorks Cloud and try again.",
      });
      return;
    }
    setResult(response);
    if (!response.error) onDiscover(response.rows);
  }

  return (
    <div className="pf-field pf-field-column">
      <button type="button" onClick={() => void handleTest()} disabled={loading}>
        {loading ? "Connecting…" : "Test Connection"}
      </button>
      {result?.error && <p role="alert">{result.error}</p>}
      {result && !result.error && (
        <>
          <small>Save this account, then add individual probes by name under Ports.</small>
          {result.rows.map((row) => (
            <div key={row.serial} role="group" aria-label={row.label}>
              <strong>{row.label}</strong>
              <ul>
                {Object.entries(row.channel_labels).map(([port, name]) => (
                  <li key={port}>{name}</li>
                ))}
              </ul>
            </div>
          ))}
        </>
      )}
    </div>
  );
}
