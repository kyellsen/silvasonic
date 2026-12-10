import { describe, expect, it } from "vitest";
import type { ApiResult } from "./client.ts";
import { type Ask, Listing } from "./listing.svelte.ts";

type Page = { items: number[]; next_cursor: string | null };

function page(items: number[], next_cursor: string | null = null): ApiResult<Page> {
  return { kind: "ok", data: { items, next_cursor }, response: new Response(null) };
}

/** A request the test answers by hand, and the signal it was called with. */
interface Pending {
  cursor: string | undefined;
  signal: AbortSignal;
  answer: (result: ApiResult<Page>) => void;
}

/** An `Ask` whose requests wait until the test answers them. */
function held(): { ask: Ask<number>; calls: Pending[] } {
  const calls: Pending[] = [];
  const ask: Ask<number> = (cursor, signal) =>
    new Promise((resolve) => {
      calls.push({ cursor, signal, answer: resolve });
    });
  return { ask, calls };
}

describe("a list read page by page", () => {
  it("calls off the request of an older read when a new one starts", async () => {
    const listing = new Listing<number>();
    const first = held();
    const second = held();
    void listing.load(first.ask);
    const newer = listing.load(second.ask);
    expect(first.calls[0]?.signal.aborted).toBe(true);
    expect(second.calls[0]?.signal.aborted).toBe(false);
    second.calls[0]?.answer(page([2]));
    first.calls[0]?.answer(page([1]));
    await newer;
    expect(listing.state).toEqual({ kind: "ok", data: { items: [2], next: null } });
  });

  it("calls off what runs when the page is left, and shows no late answer", async () => {
    const listing = new Listing<number>();
    const { ask, calls } = held();
    const read = listing.load(ask);
    listing.abort();
    expect(calls[0]?.signal.aborted).toBe(true);
    expect(listing.busy).toBe(false);
    calls[0]?.answer(page([1]));
    await read;
    expect(listing.state).toEqual({ kind: "loading" });
  });

  it("asks for the next page with the cursor and a signal of its own", async () => {
    const listing = new Listing<number>();
    const { ask, calls } = held();
    const read = listing.load(ask);
    calls[0]?.answer(page([1, 2], "c2"));
    await read;
    const more = listing.more();
    expect(calls[1]?.cursor).toBe("c2");
    expect(calls[1]?.signal).not.toBe(calls[0]?.signal);
    // A second press while the page is on its way asks nothing more.
    void listing.more();
    expect(calls).toHaveLength(2);
    calls[1]?.answer(page([3]));
    await more;
    expect(listing.state).toEqual({ kind: "ok", data: { items: [1, 2, 3], next: null } });
  });

  it("calls off a page still being added when the list is read anew", async () => {
    const listing = new Listing<number>();
    const { ask, calls } = held();
    const read = listing.load(ask);
    calls[0]?.answer(page([1], "c2"));
    await read;
    const more = listing.more();
    const again = listing.load(ask);
    expect(calls[1]?.signal.aborted).toBe(true);
    calls[1]?.answer(page([9]));
    await more;
    calls[2]?.answer(page([5]));
    await again;
    expect(listing.state).toEqual({ kind: "ok", data: { items: [5], next: null } });
    expect(listing.adding).toBe("idle");
  });

  it("replaces a loaded item in place and reports whether anything matched", async () => {
    const listing = new Listing<number>();
    expect(listing.replace((value) => value === 2, 20)).toBe(false);
    const { ask, calls } = held();
    const read = listing.load(ask);
    calls[0]?.answer(page([1, 2, 3], "c2"));
    await read;
    expect(listing.replace((value) => value === 2, 20)).toBe(true);
    expect(listing.state).toEqual({ kind: "ok", data: { items: [1, 20, 3], next: "c2" } });
    expect(listing.replace((value) => value === 99, 100)).toBe(false);
  });
});
