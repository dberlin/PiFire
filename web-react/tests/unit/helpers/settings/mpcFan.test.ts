import type { SettingsSchema } from "@pifire/core/settings/settingsTypes";
import { describe, expect, it } from "@rstest/core";

import { mpcFanConflict, pendingFanController } from "../../../../src/helpers/settings/mpcFan";

const dcFan = (pwmControl: boolean, fanInput: boolean): SettingsSchema =>
  ({
    platform: { dc_fan: true },
    pwm: { pwm_control: pwmControl },
    controller: { selected: "mpc", config: { mpc: { enable_fan_input: fanInput } } },
  }) as unknown as SettingsSchema;

describe("mpcFanConflict", () => {
  it("fires when MPC owns the fan but PWM control is off", () => {
    expect(
      mpcFanConflict({ selected: "mpc", enableFanInput: true, settings: dcFan(false, true) }),
    ).toBe(true);
  });

  it("does not fire when PWM control is on", () => {
    expect(
      mpcFanConflict({ selected: "mpc", enableFanInput: true, settings: dcFan(true, true) }),
    ).toBe(false);
  });

  it("does not fire when MPC is not commanding the fan", () => {
    expect(
      mpcFanConflict({ selected: "mpc", enableFanInput: false, settings: dcFan(false, false) }),
    ).toBe(false);
  });

  it("does not fire for another controller", () => {
    expect(
      mpcFanConflict({ selected: "pid", enableFanInput: true, settings: dcFan(false, true) }),
    ).toBe(false);
  });

  it("uses the saved MPC toggle, not Hybrid's own options, for a DC fan", () => {
    for (const enabled of [true, false]) {
      expect(
        mpcFanConflict({
          selected: "adaptive_hybrid",
          enableFanInput: !enabled,
          settings: dcFan(false, enabled),
        }),
      ).toBe(enabled);
    }
  });

  it("does not fire on an AC-fan build", () => {
    const ac = { ...dcFan(false, true), platform: { dc_fan: false } } as unknown as SettingsSchema;
    expect(mpcFanConflict({ selected: "mpc", enableFanInput: true, settings: ac })).toBe(false);
  });
});

describe("pendingFanController", () => {
  it("reads saved settings when there is no draft", () => {
    expect(pendingFanController(dcFan(true, true), {})).toBe("mpc");
    expect(pendingFanController(dcFan(true, false), {})).toBeNull();
  });

  it("uses the shared switch when switching to Hybrid without copying it into the draft", () => {
    const drafts = {
      controller: { value: { selected: "adaptive_hybrid", values: {} }, saved: false },
    };
    expect(pendingFanController(dcFan(true, true), drafts)).toBe("adaptive_hybrid");
    expect(pendingFanController(dcFan(true, false), drafts)).toBeNull();
  });

  it("prefers an unsaved controller draft over saved settings", () => {
    const drafts = {
      controller: {
        value: { selected: "mpc", values: { enable_fan_input: true } },
        saved: false,
      },
    };
    expect(pendingFanController(dcFan(true, false), drafts)).toBe("mpc");
  });

  it("honours a draft that turns fan control off", () => {
    const drafts = {
      controller: {
        value: { selected: "mpc", values: { enable_fan_input: false } },
        saved: false,
      },
    };
    expect(pendingFanController(dcFan(true, true), drafts)).toBeNull();
  });

  it("is false when the draft selects another controller", () => {
    const drafts = {
      controller: { value: { selected: "pid", values: {} }, saved: false },
    };
    expect(pendingFanController(dcFan(true, true), drafts)).toBeNull();
  });
});
