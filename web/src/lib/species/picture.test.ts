import { render } from "svelte/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import SpeciesPicture from "#lib/components/SpeciesPicture.svelte";
import { CONTRACT_CATEGORIES } from "#lib/labels.ts";
import {
  FAILURE_MS,
  forgetFailedPictures,
  pictureFailed,
  pictureLoaded,
  pictureToShow,
  speciesPictureUrl,
} from "./picture.svelte.ts";

afterEach(() => {
  forgetFailedPictures();
  vi.useRealTimers();
});

describe("speciesPictureUrl", () => {
  it("is the station's picture route of the species", () => {
    expect(speciesPictureUrl("turdus-merula")).toBe("/api/v1/species/turdus-merula/image");
  });

  it("keeps an odd identifier inside its path segment", () => {
    expect(speciesPictureUrl("a/b c")).toBe("/api/v1/species/a%2Fb%20c/image");
  });
});

describe("pictureToShow", () => {
  it("shows a picture the station names", () => {
    expect(pictureToShow("/api/v1/species/x/image")).toBe("/api/v1/species/x/image");
  });

  it("shows the placeholder where there is no picture", () => {
    expect(pictureToShow(null)).toBeNull();
    expect(pictureToShow(undefined)).toBeNull();
    expect(pictureToShow("")).toBeNull();
  });

  it("shows the placeholder for a picture that failed, and only for that one", () => {
    pictureFailed("/api/v1/species/x/image");
    expect(pictureToShow("/api/v1/species/x/image")).toBeNull();
    expect(pictureToShow("/api/v1/species/y/image")).toBe("/api/v1/species/y/image");
  });

  it("asks for a failed picture again after a few minutes", () => {
    vi.useFakeTimers();
    const url = "/api/v1/species/x/image";
    pictureFailed(url, "guessed");
    pictureFailed(url, "named");
    vi.advanceTimersByTime(FAILURE_MS - 1);
    expect(pictureToShow(url)).toBeNull();
    expect(pictureToShow(url, "guessed")).toBeNull();
    vi.advanceTimersByTime(1);
    expect(pictureToShow(url)).toBe(url);
    expect(pictureToShow(url, "guessed")).toBe(url);
  });

  it("counts the minutes from the latest failure", () => {
    vi.useFakeTimers();
    const url = "/api/v1/species/x/image";
    pictureFailed(url);
    vi.advanceTimersByTime(FAILURE_MS - 1_000);
    pictureFailed(url);
    vi.advanceTimersByTime(2_000);
    expect(pictureToShow(url)).toBeNull();
  });

  it("never hides a picture the contract names for a guess that failed", () => {
    const url = "/api/v1/species/x/image";
    // A detection row asked too early: the station had no picture yet.
    pictureFailed(url, "guessed");
    expect(pictureToShow(url, "guessed")).toBeNull();
    // /species names it now: the card shows it.
    expect(pictureToShow(url, "named")).toBe(url);
  });

  it("lets a named picture that failed stand for its guess too", () => {
    const url = "/api/v1/species/x/image";
    pictureFailed(url, "named");
    expect(pictureToShow(url, "guessed")).toBeNull();
  });

  it("shows a picture everywhere again once it loaded", () => {
    const url = "/api/v1/species/x/image";
    pictureFailed(url, "guessed");
    pictureLoaded(url);
    expect(pictureToShow(url, "guessed")).toBe(url);
  });
});

function html(props: Record<string, unknown>): string {
  return render(SpeciesPicture, {
    props: { name: "Amsel", width: 44, height: 44, ...props } as never,
  }).body;
}

describe("SpeciesPicture", () => {
  it("shows the picture, lazily and in a fixed frame", () => {
    const body = html({ url: "/api/v1/species/turdus-merula/image", class: "size-11" });
    expect(body).toContain('src="/api/v1/species/turdus-merula/image"');
    expect(body).toContain('loading="lazy"');
    expect(body).toContain('width="44"');
    expect(body).toContain("size-11");
    expect(body).not.toContain("species-picture-placeholder");
  });

  it("takes the initial by code point", () => {
    const body = html({ url: null, name: "\u{1D49C}lpha" });
    expect(body).toContain(">\u{1D49C}</span>");
  });

  it("shows the placeholder of a guessed picture that failed, the named one not", () => {
    const url = "/api/v1/species/turdus-merula/image";
    pictureFailed(url, "guessed");
    expect(html({ url, source: "guessed" })).not.toContain("<img");
    expect(html({ url })).toContain(`src="${url}"`);
  });

  it("shows the initial of the name without a picture or a category", () => {
    const body = html({ url: null });
    expect(body).not.toContain("<img");
    expect(body).toContain("species-picture-placeholder");
    expect(body).toContain(">A</span>");
  });

  it("shows the sign of the group without a picture when the category is known", () => {
    const body = html({ url: null, category: "bird" });
    expect(body).toContain("species-picture-placeholder");
    expect(body).toContain("<svg");
    expect(body).not.toContain(">A</span>");
  });

  it("renders a distinct placeholder icon for a bird versus an amphibian, and for every contract category", () => {
    const svgClass = (category: string): string => {
      const body = html({ url: null, category });
      const match = /<svg\b[^>]*\bclass="([^"]+)"/.exec(body);
      expect(match, `expected svg class for ${category}`).not.toBeNull();
      return match?.[1] ?? "";
    };
    const bird = svgClass("bird");
    const amphibian = svgClass("amphibian");
    expect(bird).not.toBe(amphibian);
    const all = CONTRACT_CATEGORIES.map(svgClass);
    expect(new Set(all).size).toBe(CONTRACT_CATEGORIES.length);
  });

  it("shows the placeholder, not a broken image, once the picture failed", () => {
    pictureFailed("/api/v1/species/turdus-merula/image");
    const body = html({ url: "/api/v1/species/turdus-merula/image" });
    expect(body).not.toContain("<img");
    expect(body).toContain("species-picture-placeholder");
  });
});
