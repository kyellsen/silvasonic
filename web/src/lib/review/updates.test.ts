import { render } from "svelte/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api, type Schemas } from "#lib/api/client.ts";

vi.mock("$app/state", () => ({
  page: { url: new URL("http://localhost/?range=season") },
}));

import DetectionRow from "#lib/components/DetectionRow.svelte";
import DetectionDetails from "#lib/inspector/DetectionDetails.svelte";
import {
  cachedSpeciesName,
  forgetSpeciesCache,
  rememberSpecies,
  resolveSpeciesName,
} from "./updates.svelte.ts";

function detectionOf(
  overrides: Pick<Schemas["Detection"], "species_id" | "common_name" | "scientific_name">,
): Schemas["Detection"] {
  return {
    id: "01a2474c-8612-7001-b141-d70eea16cea9",
    recording_id: "01a24749-582f-7f63-b000-e1958140dca4",
    microphone_id: "01a24748-a3ed-7e11-8048-b9c8d01814e4",
    analyzer: "birdnet",
    started_at: "2026-05-06T11:49:30.500000Z",
    ended_at: "2026-05-06T11:49:33.500000Z",
    offset_s: 0,
    confidence: 0.75,
    clock_synced: true,
    clip_url: null,
    model_version: "v3.0",
    details: {},
    review: {
      state: "unreviewed",
      corrected_species_id: null,
      note: null,
      reviewed_at: null,
      reviewed_by: null,
    },
    ...overrides,
  };
}

afterEach(() => {
  forgetSpeciesCache();
  vi.restoreAllMocks();
});

describe("species name resolution and detection display", () => {
  it("renders a sound class detection upright in row and details even when the name cache is empty", () => {
    const detection = detectionOf({
      species_id: "engine-uncached",
      common_name: "Engine",
      scientific_name: "Engine",
    });
    const row = render(DetectionRow, { props: { detection } }).body;
    expect(row).toContain(">Engine</span>");
    expect(row).not.toContain('class="italic">Engine</span>');

    const details = render(DetectionDetails, { props: { detection } }).body;
    expect(details).toContain(">Engine</h3>");
    expect(details).not.toMatch(/<h3[^>]*\bitalic\b[^>]*>Engine<\/h3>/);
  });

  it("renders a scientific-only biological species in italics once its category is cached, while sound classes stay upright", () => {
    rememberSpecies(
      [
        {
          id: "gryllus-cached",
          common_name: "Gryllus campestris",
          scientific_name: "Gryllus campestris",
          category: "insect",
        },
        {
          id: "engine-cached",
          common_name: "Engine",
          scientific_name: "Engine",
          category: "environment",
        },
      ],
      "en",
    );

    const insect = detectionOf({
      species_id: "gryllus-cached",
      common_name: "Gryllus campestris",
      scientific_name: "Gryllus campestris",
    });
    expect(render(DetectionRow, { props: { detection: insect } }).body).toContain(
      'class="italic">Gryllus campestris</span>',
    );
    expect(render(DetectionDetails, { props: { detection: insect } }).body).toMatch(
      /<h3[^>]*\bitalic\b[^>]*>Gryllus campestris<\/h3>/,
    );

    const sound = detectionOf({
      species_id: "engine-cached",
      common_name: "Engine",
      scientific_name: "Engine",
    });
    expect(render(DetectionRow, { props: { detection: sound } }).body).not.toContain(
      'class="italic">Engine</span>',
    );
    expect(render(DetectionDetails, { props: { detection: sound } }).body).not.toMatch(
      /<h3[^>]*\bitalic\b[^>]*>Engine<\/h3>/,
    );
  });

  it("never italicizes the English label of a translated sound class in rows or details", () => {
    const fire = detectionOf({
      species_id: "fire",
      common_name: "Feuer",
      scientific_name: "Fire",
    });

    // Empty cache (before /species/fire answers): no italic "Fire" in details or scientific row.
    const uncachedDetails = render(DetectionDetails, { props: { detection: fire } }).body;
    expect(uncachedDetails).toContain(">Feuer</h3>");
    expect(uncachedDetails).not.toContain("Fire");
    expect(uncachedDetails).not.toMatch(/\bitalic\b/);

    // Explicit soundClass hint (Discover sound-class list with scientific=true): no italic "Fire".
    const hintedRow = render(DetectionRow, {
      props: { detection: fire, scientific: true, soundClass: true },
    }).body;
    expect(hintedRow).toContain(">Feuer</span>");
    expect(hintedRow).not.toContain("Fire");
    expect(hintedRow).not.toMatch(/\bitalic\b/);

    // After /species/fire caches category="environment": still upright and without "Fire".
    rememberSpecies(
      [{ id: "fire", common_name: "Feuer", scientific_name: "Fire", category: "environment" }],
      "en",
    );
    const cachedDetails = render(DetectionDetails, { props: { detection: fire } }).body;
    expect(cachedDetails).toContain(">Feuer</h3>");
    expect(cachedDetails).not.toContain("Fire");
    expect(cachedDetails).not.toMatch(/\bitalic\b/);

    const cachedRow = render(DetectionRow, {
      props: { detection: fire, scientific: true },
    }).body;
    expect(cachedRow).toContain(">Feuer</span>");
    expect(cachedRow).not.toContain("Fire");
    expect(cachedRow).not.toMatch(/\bitalic\b/);

    // Positive control: a biological bird with distinct names shows italic Latin once cached
    // or when the caller's list is already known to be animal species (`soundClass: false`).
    const blackbird = detectionOf({
      species_id: "turdus-merula",
      common_name: "Amsel",
      scientific_name: "Turdus merula",
    });
    const animalListRow = render(DetectionRow, {
      props: { detection: blackbird, scientific: true, soundClass: false },
    }).body;
    expect(animalListRow).toContain("Amsel");
    expect(animalListRow).toContain("Turdus merula");

    rememberSpecies(
      [
        {
          id: "turdus-merula",
          common_name: "Amsel",
          scientific_name: "Turdus merula",
          category: "bird",
        },
      ],
      "en",
    );
    const birdDetails = render(DetectionDetails, { props: { detection: blackbird } }).body;
    expect(birdDetails).toContain(">Amsel</h3>");
    expect(birdDetails).toMatch(/<p[^>]*\bitalic\b[^>]*>Turdus merula<\/p>/);
  });

  it("deduplicates concurrent resolveSpeciesName calls and keeps the request alive if one waiter aborts", async () => {
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    let fetchAborted = false;
    const spy = vi.spyOn(api, "GET").mockImplementation((async (
      _path: unknown,
      init?: { signal?: AbortSignal },
    ) => {
      const signal = init?.signal;
      let thisAborted = false;
      signal?.addEventListener("abort", () => {
        thisAborted = true;
        fetchAborted = true;
      });
      await gate;
      if (thisAborted) throw new DOMException("Aborted", "AbortError");
      return {
        data: {
          id: "dedupe-engine",
          common_name: "Engine",
          scientific_name: "Engine",
          category: "environment",
        } as Schemas["Species"],
        response: new Response(null, { status: 200 }),
      };
    }) as typeof api.GET);

    const firstController = new AbortController();
    const secondController = new AbortController();
    const first = resolveSpeciesName("dedupe-engine", "en", firstController.signal);
    const second = resolveSpeciesName("dedupe-engine", "en", secondController.signal);

    firstController.abort();
    release();

    expect(await first).toBeNull();
    expect(await second).toEqual({
      id: "dedupe-engine",
      common_name: "Engine",
      scientific_name: "Engine",
      category: "environment",
    });
    expect(spy).toHaveBeenCalledTimes(1);
    expect(fetchAborted).toBe(false);
    expect(cachedSpeciesName("dedupe-engine", "en")?.category).toBe("environment");
  });

  it("aborts the underlying request only when every waiter aborts, and retries cleanly after", async () => {
    let calls = 0;
    let firstAborted = false;
    const spy = vi.spyOn(api, "GET").mockImplementation(((
      _path: unknown,
      init?: { signal?: AbortSignal },
    ) => {
      calls += 1;
      const attempt = calls;
      const signal = init?.signal;
      if (attempt === 1) {
        return new Promise((_resolve, reject) => {
          signal?.addEventListener(
            "abort",
            () => {
              firstAborted = true;
              reject(new DOMException("Aborted", "AbortError"));
            },
            { once: true },
          );
        });
      }
      return Promise.resolve({
        data: {
          id: "gryllus-campestris",
          common_name: "Gryllus campestris",
          scientific_name: "Gryllus campestris",
          category: "insect",
        } as Schemas["Species"],
        response: new Response(null, { status: 200 }),
      });
    }) as typeof api.GET);

    const a = new AbortController();
    const b = new AbortController();
    const first = resolveSpeciesName("gryllus-campestris", "en", a.signal);
    const second = resolveSpeciesName("gryllus-campestris", "en", b.signal);
    a.abort();
    expect(await first).toBeNull();
    expect(firstAborted).toBe(false);
    b.abort();
    expect(await second).toBeNull();
    expect(firstAborted).toBe(true);

    // A later caller starts a fresh request and populates the cache.
    const third = await resolveSpeciesName("gryllus-campestris", "en");
    expect(third?.category).toBe("insect");
    expect(spy).toHaveBeenCalledTimes(2);
    // Subsequent lookup reads from cache without calling the API.
    expect((await resolveSpeciesName("gryllus-campestris", "en"))?.category).toBe("insect");
    expect(spy).toHaveBeenCalledTimes(2);
  });
});
