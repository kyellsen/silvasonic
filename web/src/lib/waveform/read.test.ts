import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ReadError, readFile } from "./read.ts";

const STALL = 30_000;

function aborted(): DOMException {
  return new DOMException("The read was aborted.", "AbortError");
}

/**
 * A station that answers with `status` and sends a part of `bytes` every
 * `every` milliseconds, then ends the file unless it `hangs`. Status 0 never
 * answers at all.
 */
function serve(status: number, parts: readonly number[] = [], every = 0, hangs = false): void {
  vi.stubGlobal("fetch", (_url: string, init: RequestInit) => {
    const signal = init.signal as AbortSignal;
    return new Promise<Response>((resolve, reject) => {
      signal.addEventListener("abort", () => reject(aborted()), { once: true });
      if (status === 0) return;
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          signal.addEventListener("abort", () => controller.error(aborted()), { once: true });
          const later = (at: number, act: () => void) =>
            setTimeout(() => {
              if (!signal.aborted) act();
            }, at);
          parts.forEach((bytes, index) => {
            later(every * (index + 1), () => controller.enqueue(new Uint8Array(bytes)));
          });
          if (!hangs) later(every * (parts.length + 1), () => controller.close());
        },
      });
      resolve(
        new Response(status === 200 ? body : null, {
          status,
          headers: { "Content-Type": "audio/wav" },
        }),
      );
    });
  });
}

async function failure(read: Promise<unknown>): Promise<string> {
  const error = await read.then(
    () => null,
    (caught: unknown) => caught,
  );
  if (!(error instanceof ReadError)) throw new Error(`no ReadError: ${String(error)}`);
  return error.kind;
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("reading the file of a waveform", () => {
  it("finishes on a slow line that keeps delivering, however long it takes", async () => {
    serve(200, [1000, 1000, 1000, 1000, 1000], 20_000);
    const read = readFile("/a.wav", new AbortController().signal, STALL);
    await vi.advanceTimersByTimeAsync(20_000 * 6);
    const blob = await read;
    expect(blob.size).toBe(5000);
    expect(blob.type).toBe("audio/wav");
  });

  it("gives up once nothing more arrives for the wait", async () => {
    serve(200, [1000], 1000, true);
    const read = failure(readFile("/a.wav", new AbortController().signal, STALL));
    await vi.advanceTimersByTimeAsync(1000 + STALL - 1);
    let settled = false;
    void read.then(() => {
      settled = true;
    });
    await vi.advanceTimersByTimeAsync(0);
    expect(settled).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(await read).toBe("stalled");
  });

  it("gives up on a station that never answers", async () => {
    serve(0);
    const read = failure(readFile("/a.wav", new AbortController().signal, STALL));
    await vi.advanceTimersByTimeAsync(STALL);
    expect(await read).toBe("stalled");
  });

  it("tells a recording that is gone from one that failed", async () => {
    serve(410);
    expect(await failure(readFile("/a.wav", new AbortController().signal, STALL))).toBe("gone");
    serve(500);
    expect(await failure(readFile("/a.wav", new AbortController().signal, STALL))).toBe("failed");
  });

  it("ends when the page ends it, without calling that a stall", async () => {
    serve(200, [1000], 1000, true);
    const page = new AbortController();
    const read = failure(readFile("/a.wav", page.signal, STALL));
    await vi.advanceTimersByTimeAsync(1000);
    page.abort();
    expect(await read).toBe("failed");
  });
});
