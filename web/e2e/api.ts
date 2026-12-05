// The Station API as the browser tests see it: the recorded answers of a real
// station (e2e/recorded/, written by e2e/record.mjs), played back by path.
// The clock is fixed at the moment the recording stands for, so "today" and
// "season" are the ranges the answers were recorded for. What the recording
// does not hold is answered as the API answers it today: 404 with a problem
// document. A test passes `also` to add or replace an answer, for the
// endpoints the API does not serve yet (e2e/reported.ts).
import { readFileSync } from "node:fs";
import type { Page, Route } from "@playwright/test";
import type { components } from "../src/lib/api/schema.d.ts";

export type Schemas = components["schemas"];

function read<T>(name: string): T {
  return JSON.parse(readFileSync(new URL(`./${name}.json`, import.meta.url), "utf8")) as T;
}

type RangeName = "today" | "season";

export const clock = read<{
  now: string;
  timezone: string;
  ranges: Record<RangeName, { from: string; to: string; bucket: string }>;
}>("clock");

function ranged<T>(name: string): Record<RangeName, T> {
  return {
    today: read<T>(`recorded/${name}.today`),
    season: read<T>(`recorded/${name}.season`),
  };
}

/** The recorded answers, for a test to read its expectations from. */
export const recorded = {
  info: read<Schemas["Info"]>("recorded/info"),
  station: read<Schemas["Station"]>("recorded/station"),
  microphones: read<Schemas["MicrophonePage"]>("recorded/microphones"),
  storage: read<Schemas["Storage"]>("recorded/storage"),
  summary: ranged<Schemas["StatsSummary"]>("summary"),
  detections: ranged<Schemas["DetectionPage"]>("detections"),
  species: ranged<Schemas["SpeciesPage"]>("species"),
  timeline: ranged<Schemas["DetectionTimeline"]>("timeline"),
  heatmap: ranged<Schemas["DetectionHeatmap"]>("heatmap"),
};

const FIXED: Record<string, unknown> = {
  "/info": recorded.info,
  "/station": recorded.station,
  "/microphones": recorded.microphones,
  "/storage": recorded.storage,
};

const RANGED: Record<string, Record<RangeName, unknown>> = {
  "/stats/summary": recorded.summary,
  "/detections": recorded.detections,
  "/species": recorded.species,
  "/stats/detections/timeline": recorded.timeline,
  "/stats/detections/heatmap": recorded.heatmap,
};

/** What the API answers for a range with nothing in it. */
function empty(path: string, url: URL): unknown {
  const from = url.searchParams.get("from");
  const to = url.searchParams.get("to");
  const timezone = url.searchParams.get("timezone") ?? "UTC";
  switch (path) {
    case "/stats/summary":
      return {
        from,
        to,
        recording_count: 0,
        recorded_duration_s: 0,
        detection_count: 0,
        species_count: 0,
        new_species_count: 0,
      };
    case "/stats/detections/timeline":
      return { bucket: url.searchParams.get("bucket"), timezone, items: [] };
    case "/stats/detections/heatmap":
      return { timezone, items: [] };
    default:
      return { items: [], next_cursor: null };
  }
}

function rangeOf(url: URL): RangeName | null {
  const from = url.searchParams.get("from");
  const to = url.searchParams.get("to");
  for (const name of ["today", "season"] as const) {
    if (clock.ranges[name].from === from && clock.ranges[name].to === to) return name;
  }
  return null;
}

async function answer(route: Route, also: Record<string, unknown>): Promise<void> {
  const url = new URL(route.request().url());
  const path = url.pathname.replace(/^\/api\/v1/, "");
  let body: unknown;
  if (path in also) {
    body = also[path];
  } else if (path in FIXED) {
    body = FIXED[path];
  } else if (path in RANGED) {
    const name = rangeOf(url);
    body = name ? RANGED[path]?.[name] : empty(path, url);
  }
  if (body === undefined) {
    await route.fulfill({
      status: 404,
      contentType: "application/problem+json",
      body: JSON.stringify({
        type: "https://docs.silvasonic.de/api/problems#not_found",
        title: "Not Found",
        status: 404,
        code: "not_found",
        detail: "Not Found",
        instance: url.pathname,
      }),
    });
    return;
  }
  await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
}

/** Fixes the clock and plays the recorded answers back to a page. */
export async function playBack(page: Page, also: Record<string, unknown> = {}): Promise<void> {
  await page.clock.setFixedTime(new Date(clock.now));
  await page.route("**/api/v1/**", (route) => answer(route, also));
}

/** Whether a test runs in the phone shell. */
export function onPhone(projectName: string): boolean {
  return projectName === "phone";
}
