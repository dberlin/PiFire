import type { ControllerCatalog } from "@pifire/core/settings/controllerTypes";
import type { SettingsSchema } from "@pifire/core/settings/settingsTypes";
import { describe, expect, it } from "@rstest/core";

import { readSelected } from "../../../../src/helpers/settings/controllerSelection";

const definitionFields = {
  attributions: [],
  author: "Test",
  contributors: [],
  image: "test.png",
  link: "",
  module_name: "test",
};

// The API may sort metadata alphabetically, ahead of the shipped default.
const meta: ControllerCatalog = {
  metadata: {
    adaptive_hybrid: {
      ...definitionFields,
      friendly_name: "Adaptive Hybrid",
      description: "",
      config: [],
    },
    pid: { ...definitionFields, friendly_name: "PID Standard", description: "", config: [] },
    mpc: { ...definitionFields, friendly_name: "MPC", description: "", config: [] },
  },
};

describe("readSelected", () => {
  it("returns the saved selection when the catalog declares it", () => {
    expect(readSelected({ controller: { selected: "mpc" } } as SettingsSchema, meta)).toBe("mpc");
  });

  // A settings blob outlives the build that wrote it: an install can be
  // downgraded, or a third-party controller removed, leaving `selected` naming
  // something this build no longer ships.
  it("uses the shipped default when the saved selection is not in the catalog", () => {
    expect(readSelected({ controller: { selected: "nonesuch" } } as SettingsSchema, meta)).toBe(
      "pid",
    );
  });

  it("uses the shipped default when nothing is saved", () => {
    expect(readSelected({ controller: {} } as SettingsSchema, meta)).toBe("pid");
    expect(readSelected({} as SettingsSchema, meta)).toBe("pid");
  });

  // Settings come from SQLite, not from this type system, so `selected` can be
  // any JSON value; anything that is not a string names no controller.
  it("uses the shipped default when the saved selection is not a string", () => {
    expect(readSelected({ controller: { selected: 3 } } as unknown as SettingsSchema, meta)).toBe(
      "pid",
    );
  });

  it("still uses the first available controller if the default is not installed", () => {
    const custom = { metadata: { mpc: meta.metadata.mpc! } };
    expect(readSelected({} as SettingsSchema, custom)).toBe("mpc");
  });

  // getControllerMetadata fails OPEN with null, and an empty catalog has no
  // first entry either -- with no catalog there is no controller to name.
  it("names no controller when there is no catalog", () => {
    expect(readSelected({ controller: { selected: "mpc" } } as SettingsSchema, null)).toBe("");
    expect(
      readSelected({ controller: { selected: "mpc" } } as SettingsSchema, { metadata: {} }),
    ).toBe("");
  });
});
