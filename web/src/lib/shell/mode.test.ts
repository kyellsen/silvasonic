import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { modeOf } from "./mode.svelte.ts";

function info(capabilities: string[]): Schemas["Info"] {
  return {
    api_version: "1.0.0-draft.1",
    software_version: "0.8.0",
    setup_required: false,
    auth_methods: [],
    capabilities,
    writes_enabled: false,
  };
}

describe("modeOf", () => {
  it("knows a fleet server by its capability", () => {
    expect(modeOf(info(["fleet"]))).toBe("fleet");
  });

  it("takes everything else for a station, an unanswered read included", () => {
    expect(modeOf(info(["birdnet", "cloud_sync"]))).toBe("station");
    expect(modeOf(info([]))).toBe("station");
    expect(modeOf(null)).toBe("station");
  });
});
