// The Station API as the browser tests see it: the recorded answers of a real
// station (e2e/recorded/, written by e2e/record.mjs), played back by path.
// The clock is fixed at the moment the recording stands for, so "today" and
// "season" are the ranges the answers were recorded for. What the recording
// does not hold is answered as the API answers it today: 404 with a problem
// document. A test passes `also` to add or replace an answer, for the
// endpoints the API does not serve yet (e2e/reported.ts), or bytes, such as
// a species' picture, which are served as a PNG. The recording
// coverage is recorded but passed the same way until the Overview's tests
// follow an API that answers it.
import { readFileSync } from "node:fs";
import type { Page, Request, Route } from "@playwright/test";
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
  settings: read<Schemas["Settings"]>("recorded/settings"),
  categories: read<Schemas["CategoryStatsList"]>("recorded/categories"),
  summary: ranged<Schemas["StatsSummary"]>("summary"),
  detections: ranged<Schemas["DetectionPage"]>("detections"),
  species: ranged<Schemas["SpeciesPage"]>("species"),
  timeline: ranged<Schemas["DetectionTimeline"]>("timeline"),
  heatmap: ranged<Schemas["DetectionHeatmap"]>("heatmap"),
  /** The species heard most in the season, as its own page reads it. */
  portrait: read<Schemas["Species"]>("recorded/species.portrait"),
  recordings: ranged<Schemas["RecordingPage"]>("recordings"),
  coverage: ranged<Schemas["RecordingCoverage"]>("coverage"),
};

/** The spectrogram of one recording, played back for every one. */
const SPECTROGRAM = readFileSync(new URL("./recorded/spectrogram.png", import.meta.url));

/**
 * A picture for a test to serve as a species' picture: the recording holds
 * none, so the spectrogram's PNG stands in for one.
 */
export const PICTURE: Uint8Array = SPECTROGRAM;

const FIXED: Record<string, unknown> = {
  "/info": recorded.info,
  "/station": recorded.station,
  "/microphones": recorded.microphones,
  "/storage": recorded.storage,
  "/settings": recorded.settings,
  "/stats/categories": recorded.categories,
  [`/species/${recorded.portrait.id}`]: recorded.portrait,
};

const RANGED: Record<string, Record<RangeName, unknown>> = {
  "/stats/summary": recorded.summary,
  "/detections": recorded.detections,
  "/species": recorded.species,
  "/stats/detections/timeline": recorded.timeline,
  "/stats/detections/heatmap": recorded.heatmap,
  "/recordings": recorded.recordings,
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

/** A list parameter of the contract: one value with commas, or a repeated one. */
function listOf(url: URL, name: string): string[] | null {
  const values = url.searchParams
    .getAll(name)
    .flatMap((value) => value.split(","))
    .filter((value) => value !== "");
  return values.length > 0 ? values : null;
}

const EXTRA_CATEGORIES: Record<string, Schemas["SpeciesCategory"]> = {
  "bulweria-bulwerii": "bird",
  "psiloscops-flammeolus": "bird",
  "power-tools": "environment",
};

/**
 * The category of a detected species, from the season's species list and the
 * extra detections recorded outside the top species page.
 */
export function categoryOf(speciesId: string): string | null {
  return (
    recorded.species.season.items.find((item) => item.id === speciesId)?.category ??
    EXTRA_CATEGORIES[speciesId] ??
    null
  );
}

/**
 * Applies the filters of a request to a recorded list, as the API does. A
 * request without one gets the recording as it is. The recording holds one
 * page, so whatever is asked for after it is an empty last page.
 */
function narrowed(path: string, url: URL, body: unknown): unknown {
  if (path === "/alerts") {
    const min = url.searchParams.get("min_severity");
    if (!min) return body;
    const rank: Record<string, number> = { critical: 0, warning: 1, info: 2 };
    const floor = rank[min];
    if (floor === undefined) return body;
    const items = (body as Schemas["AlertPage"]).items.filter(
      (item) => (rank[item.severity] ?? 3) <= floor,
    );
    return { items, next_cursor: null };
  }
  if (path === "/microphones") {
    const connection = url.searchParams.get("connection_state");
    const enrollment = url.searchParams.get("enrollment_state");
    if (!connection && !enrollment) return body;
    const items = (body as Schemas["MicrophonePage"]).items.filter(
      (item) =>
        (!connection || item.connection_state === connection) &&
        (!enrollment || item.enrollment_state === enrollment),
    );
    return { items, next_cursor: null };
  }
  if (path === "/stats/summary") {
    const categories = listOf(url, "category");
    if (!categories) return body;
    const soundClasses = new Set(
      recorded.categories.items
        .filter((item) => item.record_type === "sound_class")
        .map((item) => item.category),
    );
    if (categories.every((category) => soundClasses.has(category as Schemas["SpeciesCategory"]))) {
      // Mirrors stats.py: /stats/summary counts biological species only, never sound classes.
      const detection_count = recorded.categories.items
        .filter((item) => categories.includes(item.category))
        .reduce((sum, item) => sum + item.detection_count, 0);
      return {
        ...(body as Schemas["StatsSummary"]),
        detection_count,
        species_count: 0,
        new_species_count: 0,
      };
    }
    return body;
  }
  if (path === "/species") {
    const categories = listOf(url, "category");
    const analyzers = listOf(url, "analyzer");
    const search = url.searchParams.get("q")?.toLowerCase() ?? null;
    const sort = url.searchParams.get("sort");
    if (!categories && !analyzers && search === null && !sort && !url.searchParams.has("cursor")) {
      return body;
    }
    if (url.searchParams.has("cursor")) return { items: [], next_cursor: null };
    const count = (item: Schemas["Species"]) => item.stats?.detection_count ?? 0;
    const items = (body as Schemas["SpeciesPage"]).items.filter(
      (item) =>
        (!categories || categories.includes(item.category)) &&
        (!analyzers || (item.analyzers ?? []).some((a) => analyzers.includes(a))) &&
        (search === null ||
          item.common_name.toLowerCase().includes(search) ||
          item.scientific_name.toLowerCase().includes(search)),
    );
    if (sort === "name") items.sort((a, b) => a.common_name.localeCompare(b.common_name, "en"));
    if (sort === "detection_count") items.sort((a, b) => count(a) - count(b));
    return { items, next_cursor: null };
  }
  if (path === "/recordings") {
    if (url.searchParams.has("cursor")) return { items: [], next_cursor: null };
    const microphone = url.searchParams.get("microphone_id");
    const found = url.searchParams.get("has_detections") === "true";
    const activity = listOf(url, "activity");
    const items = (body as Schemas["RecordingPage"]).items.filter(
      (item) =>
        (microphone === null || item.microphone_id === microphone) &&
        (!found || item.detection_count > 0) &&
        (!activity || activity.some((analyzer) => item.analysis[analyzer]?.activity === true)),
    );
    if (url.searchParams.get("sort") === "started_at") items.reverse();
    return { items, next_cursor: null };
  }
  if (path !== "/detections") return body;
  if (url.searchParams.has("cursor")) return { items: [], next_cursor: null };
  const species = listOf(url, "species_id");
  const categories = listOf(url, "category");
  const analyzers = listOf(url, "analyzer");
  const microphones = listOf(url, "microphone_id");
  const reviewStates = listOf(url, "review_state");
  const least = url.searchParams.get("min_confidence");
  const sort = url.searchParams.get("sort") ?? "-started_at";
  if (
    !species &&
    !categories &&
    !analyzers &&
    !microphones &&
    !reviewStates &&
    least === null &&
    sort === "-started_at"
  ) {
    return body;
  }
  const items = (body as Schemas["DetectionPage"]).items.filter(
    (item) =>
      (!species || species.includes(item.species_id)) &&
      (!categories || categories.includes(categoryOf(item.species_id) ?? "")) &&
      (!analyzers || analyzers.includes(item.analyzer)) &&
      (!microphones || microphones.includes(item.microphone_id)) &&
      (!reviewStates || reviewStates.includes(item.review.state)) &&
      (least === null || item.confidence >= Number(least)),
  );
  if (sort === "started_at") items.reverse();
  if (sort === "-confidence") items.sort((a, b) => b.confidence - a.confidence);
  return { items, next_cursor: null };
}

async function answer(route: Route, also: Record<string, unknown>): Promise<void> {
  const url = new URL(route.request().url());
  const path = url.pathname.replace(/^\/api\/v1/, "");
  if (/^\/recordings\/[^/]+\/spectrogram$/.test(path) && !(path in also)) {
    await route.fulfill({ status: 200, contentType: "image/png", body: SPECTROGRAM });
    return;
  }
  let body: unknown;
  if (path in also) {
    body = also[path];
    if (body instanceof Uint8Array) {
      await route.fulfill({ status: 200, contentType: "image/png", body: Buffer.from(body) });
      return;
    }
    if (path === "/microphones" || path === "/alerts") {
      body = narrowed(path, url, body);
    }
  } else if (path in FIXED) {
    body = path === "/microphones" ? narrowed(path, url, FIXED[path]) : FIXED[path];
  } else if (path in RANGED) {
    const name = rangeOf(url);
    const hasRange = url.searchParams.has("from") || url.searchParams.has("to");
    const source = name
      ? RANGED[path]?.[name]
      : path === "/species" && !hasRange
        ? recorded.species.season
        : empty(path, url);
    body = narrowed(path, url, source);
  } else if (/^\/species\/[^/]+$/.test(path)) {
    const id = decodeURIComponent(path.slice("/species/".length));
    body = recorded.species.season.items.find((item) => item.id === id);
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

/**
 * Sets the clock and plays the recorded answers back to a page. The clock is
 * fixed; with `ticking` it is installed instead, so a test moves it on with
 * `page.clock.runFor` and the app's timers fire as they would.
 */
export async function playBack(
  page: Page,
  also: Record<string, unknown> = {},
  { ticking = false }: { ticking?: boolean } = {},
): Promise<void> {
  if (ticking) await page.clock.install({ time: new Date(clock.now) });
  else await page.clock.setFixedTime(new Date(clock.now));
  await page.route("**/api/v1/**", (route) => answer(route, also));
}

/** Whether a test runs in the phone shell. */
export function onPhone(projectName: string): boolean {
  return projectName === "phone";
}

/** The next request of a path whose query holds every one of `wanted`. */
export function asked(page: Page, path: string, wanted: Record<string, string>): Promise<Request> {
  return page.waitForRequest((request) => {
    const url = new URL(request.url());
    return (
      url.pathname === `/api/v1${path}` &&
      Object.entries(wanted).every(([name, value]) => url.searchParams.get(name) === value)
    );
  });
}
