import type { ProbeMap, ProbeProfile } from "@pifire/core/contracts/wizard";
import { useState } from "react";

import {
  addProbe,
  deleteProbe,
  devicePortOptions,
  editProbe,
} from "../../../helpers/wizard/probeReducer";
import { ConfirmAction } from "../../dashboard/ConfirmAction";
import { PortForm } from "./PortForm";

import "./probes.css";

export interface PortsCardProps {
  probeMap: ProbeMap;
  profiles: ProbeProfile[];
  lockedLabels?: ReadonlySet<string>;
  onChange: (next: ProbeMap) => void;
}

interface FormState {
  mode: "add" | "edit";
  originalLabel: string;
  values: {
    name: string;
    device_port: string;
    type: ProbeMap["probe_info"][number]["type"];
    profile_id: string;
    enabled: string;
  };
}

const EMPTY: FormState["values"] = {
  name: "",
  device_port: "",
  type: "Food",
  profile_id: "",
  enabled: "true",
};

export function PortsCard({ probeMap, profiles, lockedLabels, onChange }: PortsCardProps) {
  const [form, setForm] = useState<FormState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pendingDelete, setPendingDelete] = useState<string | null>(null);
  const options = devicePortOptions(probeMap);

  // A cook can start with an edit or a delete confirmation already open.
  if (form?.mode === "edit" && lockedLabels?.has(form.originalLabel)) {
    setForm(null);
    setError(null);
  }
  if (pendingDelete !== null && lockedLabels?.has(pendingDelete)) setPendingDelete(null);

  function cloudName(value: string) {
    return options.find((option) => option.value === value)?.cloudName;
  }

  function channelName(probe: ProbeMap["probe_info"][number]) {
    const name = cloudName(`${probe.device}:${probe.port}`);
    if (name) return name;
    if (
      !probeMap.probe_devices.some(
        (d) => d.device === probe.device && d.module === "thermoworks_cloud",
      )
    )
      return;
    return /^TWC\d+$/.test(probe.port)
      ? `Channel ${Number(probe.port.slice(3)) + 1}`
      : "Channel unavailable";
  }

  // Keep the current mapping selectable only for its own edit. A rescan
  // can remove a channel without removing the PiFire probe that uses it.
  if (form?.mode === "edit") {
    const original = probeMap.probe_info.find((p) => p.label === form.originalLabel);
    if (original) {
      const value = `${original.device}:${original.port}`;
      const name = channelName(original);
      if (name && !cloudName(value))
        options.push({ value, label: `${original.device} -> ${name}`, cloudName: name });
    }
  }

  function openAdd() {
    setError(null);
    setForm({ mode: "add", originalLabel: "", values: EMPTY });
  }

  function openEdit(p: ProbeMap["probe_info"][number]) {
    setError(null);
    setForm({
      mode: "edit",
      originalLabel: p.label,
      values: {
        name: p.name,
        device_port: `${p.device}:${p.port}`,
        type: p.type,
        profile_id: "id" in p.profile ? p.profile.id : "",
        enabled: p.enabled ? "true" : "false",
      },
    });
  }

  function del(label: string) {
    const r = deleteProbe(probeMap, label);
    if (r.ok) {
      onChange(r.probeMap);
      setError(null);
    } else {
      setError(r.error);
    }
  }

  function submit() {
    if (!form) return;
    // Devices can be rescanned while this form is open.
    if (
      form.values.device_port &&
      !options.some((option) => option.value === form.values.device_port)
    ) {
      setError("This port is no longer available. Select another device and port.");
      return;
    }
    const input = {
      name: form.values.name,
      devicePort: form.values.device_port,
      type: form.values.type,
      profileId: form.values.profile_id,
      enabled: form.values.enabled === "true",
    };
    const r =
      form.mode === "add"
        ? addProbe(probeMap, profiles, input)
        : editProbe(probeMap, profiles, form.originalLabel, input);
    if (r.ok) {
      onChange(r.probeMap);
      setForm(null);
      setError(null);
    } else {
      setError(r.error);
    }
  }

  return (
    <section className="pf-probes-card" aria-label="Probe ports">
      <h3>Ports</h3>
      {/* Delete-guard errors surface here since Delete has no open form to
          host the alert (add/edit errors surface inside PortForm's dialog). */}
      {!form && error && <p role="alert">{error}</p>}
      <table className="pf-probes-table">
        <tbody>
          {probeMap.probe_info.map((p) => {
            const channel = channelName(p);
            const disabled = !!form || lockedLabels?.has(p.label);
            return (
              <tr key={p.label}>
                <td>{p.name}</td>
                <td>{p.enabled ? "✓" : "✗"}</td>
                <td>{p.type}</td>
                <td>{p.device}</td>
                <td>{channel ?? p.port}</td>
                <td>
                  {!channel && p.port.includes("ADC")
                    ? "name" in p.profile
                      ? p.profile.name
                      : ""
                    : "NA"}
                </td>
                <td>
                  <button type="button" disabled={disabled} onClick={() => openEdit(p)}>
                    Edit
                  </button>
                  <button
                    type="button"
                    disabled={disabled}
                    onClick={() => setPendingDelete(p.label)}
                  >
                    Delete
                  </button>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>

      {!form && (
        <button type="button" className="pf-btn" onClick={openAdd}>
          Add Probe
        </button>
      )}
      {form && (
        <PortForm
          mode={form.mode}
          devicePortOptions={options}
          profiles={profiles}
          values={form.values}
          error={error}
          onFieldChange={(field, value) => {
            const values = { ...form.values, [field]: value };
            if (
              field === "device_port" &&
              form.mode === "add" &&
              (!values.name || values.name === cloudName(form.values.device_port))
            ) {
              values.name = cloudName(value) ?? "";
            }
            setForm({ ...form, values });
          }}
          onSubmit={submit}
          onCancel={() => {
            setForm(null);
            setError(null);
          }}
        />
      )}

      {/* Legacy asked before removing a probe too -- _macro_probes_config.html:354-360
          ("Delete Probe?"). `del` still owns the Primary-probe invariant, so a
          confirmed-but-rejected delete closes the dialog and surfaces the guard
          error in the alert slot above. */}
      <ConfirmAction
        open={pendingDelete !== null}
        title="Delete Probe?"
        message="This probe will be removed from the configuration."
        onCancel={() => setPendingDelete(null)}
        onConfirm={() => {
          if (pendingDelete !== null) del(pendingDelete);
          setPendingDelete(null);
        }}
      />
    </section>
  );
}
