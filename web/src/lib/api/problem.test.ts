import { describe, expect, it } from "vitest";
import { problemErrors, toProblem } from "./problem.ts";

function answer(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 422,
    headers: { "content-type": "application/problem+json" },
  });
}

describe("problemErrors", () => {
  it("takes each invalid field's pointer, code and detail as the contract names them", () => {
    const body = {
      title: "Unprocessable Content",
      status: 422,
      code: "validation_failed",
      errors: [
        { pointer: "/timezone", code: "unknown_timezone", detail: "Not a time zone" },
        { pointer: "/name", code: "too_short" },
        { pointer: 3, code: "skipped" },
      ],
    };
    expect(problemErrors(toProblem(answer(body), body))).toEqual([
      { pointer: "/timezone", code: "unknown_timezone", detail: "Not a time zone" },
      { pointer: "/name", code: "too_short" },
    ]);
  });

  it("is empty for a problem without errors", () => {
    const body = { title: "Conflict", status: 409, code: "conflict" };
    expect(problemErrors(toProblem(answer(body), body))).toEqual([]);
  });
});
