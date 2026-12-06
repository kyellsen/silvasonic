import { describe, expect, it } from "vitest";
import {
  NO_CHOICE,
  ORDER_PARAM,
  ORDERS,
  oncePerSpecies,
  parseGrid,
  SEARCH_MAX,
  withGrid,
} from "./grid.ts";

describe("the species grid in the address", () => {
  it("reads the default from an address without a choice", () => {
    expect(parseGrid(new URLSearchParams("range=7d&group=birds"))).toEqual(NO_CHOICE);
  });

  it("reads the order and the search", () => {
    expect(parseGrid(new URLSearchParams("order=name&q=%20Amsel%20"))).toEqual({
      order: "name",
      search: "Amsel",
    });
  });

  it("takes an unknown order as the default and cuts a long search", () => {
    const long = "a".repeat(SEARCH_MAX + 20);
    const choice = parseGrid(new URLSearchParams(`order=size&q=${long}`));
    expect(choice.order).toBe(NO_CHOICE.order);
    expect(choice.search).toHaveLength(SEARCH_MAX);
  });

  it("writes only what differs from the default and keeps everything else", () => {
    const params = new URLSearchParams("range=7d&group=bats&order=name&q=x");
    expect(withGrid(params, NO_CHOICE).toString()).toBe("range=7d&group=bats");
    expect(withGrid(params, { order: "recent", search: " Eule " }).toString()).toBe(
      "range=7d&group=bats&order=recent&q=Eule",
    );
  });

  it("gives back what it was given", () => {
    for (const order of ORDERS) {
      const choice = { order, search: "Turdus" };
      expect(parseGrid(withGrid(new URLSearchParams(), choice))).toEqual(choice);
    }
  });

  it("asks the API in an order it knows", () => {
    expect(ORDER_PARAM).toEqual({
      count: "-detection_count",
      recent: "-last_detected_at",
      name: "name",
    });
  });
});

describe("oncePerSpecies", () => {
  it("keeps the first card of a species that a later page brings again", () => {
    const pages = [
      { id: "a", n: 9 },
      { id: "b", n: 5 },
      { id: "b", n: 4 },
      { id: "c", n: 3 },
    ];
    expect(oncePerSpecies(pages)).toEqual([
      { id: "a", n: 9 },
      { id: "b", n: 5 },
      { id: "c", n: 3 },
    ]);
    expect(oncePerSpecies([])).toEqual([]);
  });
});
