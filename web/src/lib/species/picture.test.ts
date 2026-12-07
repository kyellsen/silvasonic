import { render } from "svelte/server";
import { afterEach, describe, expect, it } from "vitest";
import SpeciesPicture from "#lib/components/SpeciesPicture.svelte";
import {
  forgetFailedPictures,
  pictureFailed,
  pictureToShow,
  speciesPictureUrl,
} from "./picture.svelte.ts";

afterEach(() => forgetFailedPictures());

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

  it("shows the placeholder, not a broken image, once the picture failed", () => {
    pictureFailed("/api/v1/species/turdus-merula/image");
    const body = html({ url: "/api/v1/species/turdus-merula/image" });
    expect(body).not.toContain("<img");
    expect(body).toContain("species-picture-placeholder");
  });
});
