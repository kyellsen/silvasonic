import { describe, expect, it, vi } from "vitest";
import type { DownloadMediaOptions, MediaDownloadOutcome } from "./audio.ts";
import { MediaDownloader } from "./download.svelte.ts";

interface Deferred {
  signal: AbortSignal | undefined;
  resolve: (outcome: MediaDownloadOutcome) => void;
}

function controlledRunner() {
  const calls: Deferred[] = [];
  const runner = vi.fn(
    (_url: string, options: DownloadMediaOptions) =>
      new Promise<MediaDownloadOutcome>((resolve) => {
        calls.push({ signal: options.signal, resolve });
      }),
  );
  return { runner, calls };
}

describe("MediaDownloader", () => {
  it("tracks busy state per key and ignores concurrent clicks while checking", async () => {
    const { runner, calls } = controlledRunner();
    const downloader = new MediaDownloader(runner);

    const pending = downloader.start("raw", "/api/v1/recordings/r1/audio?stream=raw", {
      id: "r1",
      fallbackName: "2026-12-05T17-38-44Z_raw.wav",
    });
    expect(downloader.busy).toBe(true);
    expect(downloader.isBusy("raw")).toBe(true);
    expect(downloader.isBusy("processed")).toBe(false);

    // Concurrent activation on another stream does not start a second request.
    await downloader.start("processed", "/api/v1/recordings/r1/audio?stream=processed", {
      id: "r1",
      fallbackName: "2026-12-05T17-38-44Z_processed.wav",
    });
    expect(runner).toHaveBeenCalledTimes(1);

    calls[0]?.resolve({ kind: "ok", filename: "2026-12-05T17-38-44Z_raw.wav" });
    await pending;
    expect(downloader.busy).toBe(false);
    expect(downloader.error).toBeNull();
  });

  it("surfaces localized problem and unreachable errors and clears them on retry", async () => {
    const { runner, calls } = controlledRunner();
    const downloader = new MediaDownloader(runner);

    const first = downloader.start("clip", "/api/v1/detections/d1/clip", {
      id: "d1",
      fallbackName: "clip.wav",
    });
    calls[0]?.resolve({
      kind: "problem",
      problem: {
        code: "not_found",
        title: "Not Found",
        status: 404,
        detail: null,
        request_id: null,
        extra: {},
      },
    });
    await first;
    expect(downloader.error).toBe("The station does not have this.");

    const second = downloader.start("clip", "/api/v1/detections/d1/clip", {
      id: "d1",
      fallbackName: "clip.wav",
    });
    expect(downloader.error).toBeNull();
    calls[1]?.resolve({ kind: "unreachable" });
    await second;
    expect(downloader.error).toBe("The download could not be started. The station did not answer.");
  });

  it("aborts in-flight checks on reset and ignores late outcomes", async () => {
    const { runner, calls } = controlledRunner();
    const downloader = new MediaDownloader(runner);

    const pending = downloader.start("raw", "/api/v1/recordings/r1/audio?stream=raw", {
      id: "r1",
      fallbackName: "raw.wav",
    });
    downloader.reset();
    expect(calls[0]?.signal?.aborted).toBe(true);
    expect(downloader.busy).toBe(false);
    expect(downloader.error).toBeNull();

    calls[0]?.resolve({ kind: "unreachable" });
    await pending;
    expect(downloader.error).toBeNull();
  });
});
