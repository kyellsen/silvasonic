import { describe, expect, it } from "vitest";
import { componentName, componentTone } from "./components.ts";

const names = (id: string): string | null => (id === "mic-1" ? "Garden" : null);

describe("componentName", () => {
  it("names a capture service by its microphone", () => {
    expect(
      componentName({ id: "capture:mic-1", kind: "capture", microphone_id: "mic-1" }, names),
    ).toBe("Capture · Garden");
  });

  it("falls back to the id of a microphone the station no longer lists", () => {
    expect(
      componentName({ id: "capture:mic-2", kind: "capture", microphone_id: "mic-2" }, names),
    ).toBe("Capture · mic-2");
  });

  it("names an analyzer as its makers do", () => {
    expect(componentName({ id: "birdnet", kind: "analysis", microphone_id: null }, names)).toBe(
      "BirdNET",
    );
  });

  it("names everything else by its kind, and an unknown kind by itself", () => {
    expect(componentName({ id: "indexing", kind: "indexing", microphone_id: null }, names)).toBe(
      "Indexing",
    );
    expect(componentName({ id: "gps", kind: "positioning", microphone_id: null }, names)).toBe(
      "positioning",
    );
  });
});

describe("componentTone", () => {
  it("colours a fault, not a choice", () => {
    expect(componentTone("failed")).toBe("danger");
    expect(componentTone("stopped")).toBe("neutral");
    expect(componentTone("stopped", "microphone_missing")).toBe("warning");
    expect(componentTone("stopped", "microphone_not_connected")).toBe("warning");
    expect(componentTone("running")).toBe("success");
    expect(componentTone("asleep")).toBe("unknown");
  });
});
