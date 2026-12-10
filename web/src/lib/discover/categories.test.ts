import { render } from "svelte/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { type ApiResult, api, type Schemas } from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import {
  CATEGORIES_FRESH_MS,
  DiscoverCategories,
  discoverCategories,
} from "./categories.svelte.ts";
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
  it("flags failed and refused on 422 mixed models and keeps items empty so fallback groups activate", async () => {
    const loader = vi.fn(async () => problem(422, "invalid_parameter"));
    const store = new DiscoverCategories(loader);
    expect(store.failed).toBe(false);
    expect(store.refused).toBe(false);

    await store.ensure();
    expect(store.failed).toBe(true);
    expect(store.refused).toBe(true);
    expect(store.items).toEqual([]);
  });

  it("distinguishes non-retryable 4xx refusals from transient 5xx and unreachable failures", async () => {
    const notFound = new DiscoverCategories(async () => problem(404, "not_found"));
    await notFound.ensure();
    expect(notFound.failed).toBe(true);
    expect(notFound.refused).toBe(true);

    const serverError = new DiscoverCategories(async () => problem(500, "internal_error"));
    await serverError.ensure();
    expect(serverError.failed).toBe(true);
    expect(serverError.refused).toBe(false);

    const unreachable = new DiscoverCategories(async () => ({ kind: "unreachable" }));
    await unreachable.ensure();
    expect(unreachable.failed).toBe(true);
    expect(unreachable.refused).toBe(false);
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
    let now = 1_000;
    const answers: ApiResult<Schemas["CategoryStatsList"]>[] = [
      ok(SAMPLE),
      problem(500, "internal_error"),
      problem(422, "invalid_parameter"),
    ];
    const loader = vi.fn(async () => answers.shift() ?? ok(SAMPLE));
    const store = new DiscoverCategories(loader, () => now);

    await store.ensure();
    expect(store.failed).toBe(false);
    expect(store.items).toEqual(SAMPLE.items);

    now += CATEGORIES_FRESH_MS;
    await store.ensure();
    expect(store.failed).toBe(false);
    expect(store.items).toEqual(SAMPLE.items);

    // After the failed 500 refresh, the next ensure() asks again immediately without waiting.
    await store.ensure();
    expect(loader).toHaveBeenCalledTimes(3);
    expect(store.failed).toBe(true);
    expect(store.refused).toBe(true);
    expect(store.items).toEqual([]);
  });

  it("skips repeated ensure() calls while the last good answer is younger than five minutes, then re-reads at five minutes", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-05T18:50:00Z"));
    const loader = vi.fn(async () => ok(SAMPLE));
    const store = new DiscoverCategories(loader);

    await store.ensure();
    expect(loader).toHaveBeenCalledTimes(1);

    vi.advanceTimersByTime(60_000);
    await store.ensure();
    vi.advanceTimersByTime(4 * 60_000 - 1);
    await store.ensure();
    expect(loader).toHaveBeenCalledTimes(1);

    vi.advanceTimersByTime(1);
    await store.ensure();
    expect(loader).toHaveBeenCalledTimes(2);
  });

  it("asks again immediately after a failure without waiting five minutes", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-05T18:50:00Z"));
    const answers: ApiResult<Schemas["CategoryStatsList"]>[] = [
      problem(500, "internal_error"),
      ok(SAMPLE),
    ];
    const loader = vi.fn(async () => answers.shift() ?? ok(SAMPLE));
    const store = new DiscoverCategories(loader);

    await store.ensure();
    expect(store.failed).toBe(true);
    expect(loader).toHaveBeenCalledTimes(1);

    await store.ensure();
    expect(store.failed).toBe(false);
    expect(loader).toHaveBeenCalledTimes(2);

    vi.advanceTimersByTime(60_000);
    await store.ensure();
    expect(loader).toHaveBeenCalledTimes(2);
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("GroupsFallbackNotice", () => {
  it("omits the retry button and explains the refusal on 422, and keeps the button on 500 or unreachable", async () => {
    const refusedStore = new DiscoverCategories(async () => problem(422, "invalid_parameter"));
    await refusedStore.ensure();
    const refused = render(GroupsFallbackNotice, { props: { categories: refusedStore } }).body;
    expect(refused).toContain("discover-groups-fallback");
    expect(refused).toContain("The station refused the request for its groups");
    expect(refused).not.toContain("discover-groups-retry");

    const serverErrorStore = new DiscoverCategories(async () => problem(500, "internal_error"));
    await serverErrorStore.ensure();
    const transient = render(GroupsFallbackNotice, {
      props: { categories: serverErrorStore },
    }).body;
    expect(transient).toContain("discover-groups-fallback");
    expect(transient).toContain("Could not load the station's groups");
    expect(transient).toContain("discover-groups-retry");

    const offlineStore = new DiscoverCategories(async () => ({ kind: "unreachable" }));
    await offlineStore.ensure();
    const offline = render(GroupsFallbackNotice, { props: { categories: offlineStore } }).body;
    expect(offline).toContain("discover-groups-fallback");
    expect(offline).toContain("discover-groups-retry");
  });

  it("uses the shared discoverCategories store by default", async () => {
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
  });
});
