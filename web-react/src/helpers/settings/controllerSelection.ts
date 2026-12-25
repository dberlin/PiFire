import type { ControllerCatalog } from "@pifire/core/settings/controllerTypes";
import type { SettingsSchema } from "@pifire/core/settings/settingsTypes";

import { SETTINGS_DEFAULTS } from "./settingsDefaults.gen";

/**
 * Which controller the grill is configured to run.
 *
 * Read from SAVED settings, never from the Controller tab's draft: the draft
 * store is shared across tabs, and an unsaved selection over there is not what
 * this grill is running, so nothing on another tab should silently follow it.
 *
 * One definition, shared by ControllerTab (which renders the selected
 * controller's options) and WorkModeTab (which offers its recommended u_max),
 * because the two tabs must agree on what "selected" means.
 */
export function readSelected(settings: SettingsSchema, meta: ControllerCatalog | null): string {
  const sel = settings.controller?.selected;
  if (typeof sel === "string" && meta?.metadata[sel]) return sel;
  if (!meta) return "";
  // JSON key sorting can put a newly installed controller ahead of the default.
  const fallback = SETTINGS_DEFAULTS.controller.selected;
  return meta.metadata[fallback] ? fallback : (Object.keys(meta.metadata)[0] ?? "");
}
