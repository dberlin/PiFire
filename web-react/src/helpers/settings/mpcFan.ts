import type { SettingsSchema } from "@pifire/core/settings/settingsTypes";

import { hasDcFan } from "./platform";
import type { SettingsDrafts } from "./settingsDrafts";

export const MPC_FAN_CONFLICT_MESSAGE =
  "MPC Controls Fan is on, but PWM Control is off. Enable PWM Control and save the PWM Fan " +
  "tab first, or turn off MPC Controls Fan in the MPC settings.";

export const MPC_FAN_PWM_NOTE =
  "The MPC controller is set to command the fan, but PWM Control is off — its fan commands will " +
  "not be applied. Turn PWM Control on to give the controller the fan.";

export const MPC_FAN_DISABLED_NOTE =
  "With these settings, the MPC controller commands the fan directly, so the temperature profile " +
  "below is never used. Turn off MPC Controls Fan on the Controller tab to edit it again.";

type ControllerDraft = { selected?: unknown; values?: Record<string, unknown> };

// Only an MPC draft owns the switch. Hybrid's draft contains its own options,
// so it always reads the shared fan settings from the saved MPC configuration.
function fanRequest(
  settings: SettingsSchema,
  selected: unknown,
  mpcEnabled: boolean,
): "mpc" | "adaptive_hybrid" | null {
  if (!hasDcFan(settings)) return null;
  if (selected === "mpc" && mpcEnabled) return selected;
  if (selected === "adaptive_hybrid" && settings.controller?.config?.mpc?.enable_fan_input) {
    return selected;
  }
  return null;
}

/** The PWM tab previews the selected controller, not necessarily the running one. */
export function pendingFanController(settings: SettingsSchema, drafts: SettingsDrafts) {
  const draft = drafts.controller?.value as ControllerDraft | undefined;
  if (draft && typeof draft.selected === "string") {
    return fanRequest(settings, draft.selected, !!draft.values?.enable_fan_input);
  }
  const controller = settings.controller;
  return fanRequest(settings, controller?.selected, !!controller?.config?.mpc?.enable_fan_input);
}

/** Controller saves cannot rely on unsaved changes on the PWM tab. */
export function mpcFanConflict({
  selected,
  enableFanInput,
  settings,
}: {
  selected: string;
  enableFanInput: boolean;
  settings: SettingsSchema;
}): boolean {
  return !settings.pwm?.pwm_control && fanRequest(settings, selected, enableFanInput) !== null;
}
