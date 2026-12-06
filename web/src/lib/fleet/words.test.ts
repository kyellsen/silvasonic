import { describe, expect, it } from "vitest";
import { fleetProblemText } from "./words.ts";

describe("fleetProblemText", () => {
  it("words the admin listener's refusals as the fleet server's", () => {
    expect(fleetProblemText({ code: "csrf_rejected", title: "Forbidden" })).toBe(
      "The fleet server refused the request; reloading the page helps.",
    );
    expect(fleetProblemText({ code: "invalid_host", title: "Bad Request" })).toBe(
      "The fleet server does not answer to this address; open the Console under a name its operator lists.",
    );
  });

  it("falls back to the server's title for a code it has no words for", () => {
    expect(fleetProblemText({ code: "something_new", title: "Teapot" })).toBe("Teapot");
  });
});
