import { render } from "svelte/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { type ApiResult, api, type Schemas } from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import { DiscoverCategories, discoverCategories } from "./categories.svelte.ts";
import GroupsFallbackNotice from "./GroupsFallbackNotice.svelte";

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

afterEach(() => {
  vi.restoreAllMocks();
});

describe("GroupsFallbackNotice", () => {
  it("omits the retry button on a 422 refusal and keeps it on a 500 failure", async () => {
    vi.spyOn(api, "GET").mockImplementationOnce((async () => ({
      error: {
        type: "https://docs.silvasonic.de/api/problems#invalid_parameter",
        title: "Invalid parameter",
        status: 422,
        code: "invalid_parameter",
      },
      response: new Response(null, {
        status: 422,
        headers: { "content-type": "application/problem+json" },
      }),
    })) as typeof api.GET);
    await discoverCategories.ensure();
    const refused = render(GroupsFallbackNotice).body;
    expect(refused).toContain("discover-groups-fallback");
    expect(refused).not.toContain("discover-groups-retry");

    vi.spyOn(api, "GET").mockImplementationOnce((async () => ({
      error: {
        type: "https://docs.silvasonic.de/api/problems#internal_error",
        title: "Internal Server Error",
        status: 500,
        code: "internal_error",
      },
      response: new Response(null, {
        status: 500,
        headers: { "content-type": "application/problem+json" },
      }),
    })) as typeof api.GET);
    await discoverCategories.ensure();
    const transient = render(GroupsFallbackNotice).body;
    expect(transient).toContain("discover-groups-fallback");
    expect(transient).toContain("discover-groups-retry");
  });
});
