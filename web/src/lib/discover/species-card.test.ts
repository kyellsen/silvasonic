import { render } from "svelte/server";
import { describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";

vi.mock("$app/state", () => ({
  page: { url: new URL("http://localhost/discover/species?range=season") },
}));

import SpeciesCard from "./SpeciesCard.svelte";

function speciesOf(
  overrides: Pick<Schemas["Species"], "id" | "common_name" | "scientific_name" | "category">,
): Schemas["Species"] {
  return {
    common_names: {},
    analyzers: ["birdnet"],
    description: null,
    descriptions: {},
    description_attribution: null,
    image_url: null,
    image_attribution: null,
    reference_url: null,
    conservation_status: null,
    watched: false,
    stats: {
      detection_count: 4,
      first_detected_at: "2026-05-06T08:45:18Z",
      last_detected_at: "2026-05-06T09:20:49Z",
      max_confidence: 0.9,
      first_ever_detected_at: "2026-05-06T08:45:18Z",
    },
    ...overrides,
  };
}

function placeholderSvgClass(body: string): string {
  const placeholder =
    /data-testid="species-picture-placeholder"[\s\S]*?<svg\b[^>]*\bclass="([^"]+)"/.exec(body);
  expect(placeholder).not.toBeNull();
  return placeholder?.[1] ?? "";
}

describe("SpeciesCard", () => {
  it("renders different placeholder icons on a bird card and an amphibian card", () => {
    const bird = render(SpeciesCard, {
      props: {
        href: "/discover/species/turdus-merula?range=season",
        species: speciesOf({
          id: "turdus-merula",
          common_name: "Eurasian Blackbird",
          scientific_name: "Turdus merula",
          category: "bird",
        }),
      },
    }).body;
    const amphibian = render(SpeciesCard, {
      props: {
        href: "/discover/species/hyla-arborea?range=season",
        species: speciesOf({
          id: "hyla-arborea",
          common_name: "European Tree Frog",
          scientific_name: "Hyla arborea",
          category: "amphibian",
        }),
      },
    }).body;

    expect(placeholderSvgClass(bird)).not.toBe(placeholderSvgClass(amphibian));
  });

  it("sets a species' scientific name in italics on its card and keeps sound classes upright", () => {
    const gryllus = render(SpeciesCard, {
      props: {
        href: "/discover/species/gryllus-campestris?range=season",
        species: speciesOf({
          id: "gryllus-campestris",
          common_name: "Gryllus campestris",
          scientific_name: "Gryllus campestris",
          category: "insect",
        }),
      },
    }).body;
    expect(gryllus).toMatch(
      /<a\b[^>]*\bclass="[^"]*\bitalic\b[^"]*"[^>]*>[\s\S]*?Gryllus campestris[\s\S]*?<\/a>/,
    );
    expect(gryllus.split("Gryllus campestris")).toHaveLength(2);

    const blackbird = render(SpeciesCard, {
      props: {
        href: "/discover/species/turdus-merula?range=season",
        species: speciesOf({
          id: "turdus-merula",
          common_name: "Eurasian Blackbird",
          scientific_name: "Turdus merula",
          category: "bird",
        }),
      },
    }).body;
    expect(blackbird).not.toMatch(
      /<a\b[^>]*\bclass="[^"]*\bitalic\b[^"]*"[^>]*>[\s\S]*?Eurasian Blackbird/,
    );
    expect(blackbird).toMatch(/<p\b[^>]*\bclass="[^"]*\bitalic\b[^"]*"[^>]*>Turdus merula<\/p>/);

    const engine = render(SpeciesCard, {
      props: {
        href: "/discover/species/engine?range=season",
        species: speciesOf({
          id: "engine",
          common_name: "Engine",
          scientific_name: "Engine",
          category: "environment",
        }),
      },
    }).body;
    expect(engine).not.toMatch(/<a\b[^>]*\bclass="[^"]*\bitalic\b[^"]*"[^>]*>[\s\S]*?Engine/);
    expect(engine.split("Engine")).toHaveLength(2);

    const translatedSound = render(SpeciesCard, {
      props: {
        href: "/discover/species/fire?range=season",
        species: speciesOf({
          id: "fire",
          common_name: "Feuer",
          scientific_name: "Fire",
          category: "environment",
        }),
      },
    }).body;
    expect(translatedSound).toContain("Feuer");
    expect(translatedSound).not.toContain("Fire");
    expect(translatedSound).not.toMatch(/\bitalic\b/);
  });

  it("marks a species that is new in the chosen period with a text label outside the link", () => {
    const marked = render(SpeciesCard, {
      props: {
        href: "/discover/species/turdus-merula?range=season",
        species: speciesOf({
          id: "turdus-merula",
          common_name: "Eurasian Blackbird",
          scientific_name: "Turdus merula",
          category: "bird",
        }),
        isNew: true,
      },
    }).body;
    expect(marked).toMatch(/data-testid="species-new-badge"[^>]*>\s*New\s*<\/span>/);
    expect(marked).toMatch(/<a\b[^>]*>\s*Eurasian Blackbird\s*<\/a>/);

    const returning = render(SpeciesCard, {
      props: {
        href: "/discover/species/turdus-merula?range=season",
        species: speciesOf({
          id: "turdus-merula",
          common_name: "Eurasian Blackbird",
          scientific_name: "Turdus merula",
          category: "bird",
        }),
        isNew: false,
      },
    }).body;
    expect(returning).not.toContain('data-testid="species-new-badge"');
  });
});
