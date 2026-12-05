import { describe, expect, it } from "vitest";
import { parseChoice, shownScheme, toggledChoice } from "./theme.ts";

describe("theme choice (web_interface_shell.md §6)", () => {
  it("automatic shows what the device asks for", () => {
    expect(shownScheme("auto", "dark")).toBe("dark");
    expect(shownScheme("light", "dark")).toBe("light");
  });

  it("one click switches to the other scheme and fixes it", () => {
    expect(toggledChoice("auto", "light")).toBe("dark");
    expect(toggledChoice("auto", "dark")).toBe("light");
  });

  it("a click back to the device's scheme is automatic again", () => {
    expect(toggledChoice("dark", "light")).toBe("auto");
    expect(toggledChoice("light", "dark")).toBe("auto");
  });

  it("a fixed scheme that equals the device's switches to the other", () => {
    expect(toggledChoice("dark", "dark")).toBe("light");
  });

  it("reads anything unknown as automatic", () => {
    expect(parseChoice("dark")).toBe("dark");
    expect(parseChoice("sepia")).toBe("auto");
    expect(parseChoice(null)).toBe("auto");
  });
});
