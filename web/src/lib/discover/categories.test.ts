import { describe, expect, it, vi } from "vitest";
import type { ApiResult, Schemas } from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import { DiscoverCategories } from "./categories.svelte.ts";

const SAMPLE: Schemas["CategoryStatsList"] = {
  items: [
    {
      category: "bird",
      record_type: "species",
      detection_count: 100,
      species_count: 10,
      validation: "benchmarked",
    },
    {
      category: "amphibian",
      record_type: "species",
      detection_count: 4,
      species_count: 1,
      validation: "unvalidated",
    },
  ],
};

function ok(data: Schemas["CategoryStatsList"]): ApiResult<Schemas["CategoryStatsList"]> {
  return { kind: "ok", data, response: new Response(null, { status: 200 }) };
}

function problem(status: number, code: string): ApiResult<Schemas["CategoryStatsList"]> {
  const body: Problem = { code, title: code, status, detail: null, request_id: null, extra: {} };
  return { kind: "problem", problem: body, response: new Response(null, { status }) };
}

describe("DiscoverCategories", () => {
  it("flags failed on 422 mixed models and keeps items empty so fallback groups activate", async () => {
    const loader = vi.fn(async () => problem(422, "invalid_parameter"));
    const store = new DiscoverCategories(loader);
    expect(store.failed).toBe(false);

    await store.ensure();
    expect(store.failed).toBe(true);
    expect(store.items).toEqual([]);
  });

  it("does not flag failed on a 200 empty answer from a fresh station", async () => {
    const loader = vi.fn(async () => ok({ items: [] }));
    const store = new DiscoverCategories(loader);

    await store.ensure();
    expect(store.failed).toBe(false);
    expect(store.items).toEqual([]);
  });

  it("recovers from a 500 or unreachable error when a later ensure() answers 200", async () => {
    const answers: ApiResult<Schemas["CategoryStatsList"]>[] = [
      problem(500, "internal_error"),
      ok(SAMPLE),
    ];
    const loader = vi.fn(async () => answers.shift() ?? ok(SAMPLE));
    const store = new DiscoverCategories(loader);

    await store.ensure();
    expect(store.failed).toBe(true);
    expect(store.items).toEqual([]);

    await store.ensure();
    expect(loader).toHaveBeenCalledTimes(2);
    expect(store.failed).toBe(false);
    expect(store.items).toEqual(SAMPLE.items);
  });

  it("keeps prior categories on transient 500 refresh, but activates fallback on later 422", async () => {
    const answers: ApiResult<Schemas["CategoryStatsList"]>[] = [
      ok(SAMPLE),
      problem(500, "internal_error"),
      problem(422, "invalid_parameter"),
    ];
    const loader = vi.fn(async () => answers.shift() ?? ok(SAMPLE));
    const store = new DiscoverCategories(loader);

    await store.ensure();
    expect(store.failed).toBe(false);
    expect(store.items).toEqual(SAMPLE.items);

    await store.ensure();
    expect(store.failed).toBe(false);
    expect(store.items).toEqual(SAMPLE.items);

    await store.ensure();
    expect(store.failed).toBe(true);
    expect(store.items).toEqual([]);
  });
});
