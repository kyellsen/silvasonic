import { describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import {
  audioGone,
  audioOf,
  downloadableStreams,
  downloadMedia,
  MEDIA_HEAD_TIMEOUT_MS,
  triggerBrowserDownload,
} from "./audio.ts";

function file(
  available: boolean,
  url: string,
  rate = 48_000,
  size = 1_000,
): Schemas["RecordingFile"] {
  return {
    available,
    size_bytes: size,
    sample_rate_hz: rate,
    audio_url: available ? url : null,
  };
}

function recording(overrides: Partial<Schemas["Recording"]>): Schemas["Recording"] {
  return {
    id: "01a24749-990a-7177-9f28-40a4b03d1dd4",
    microphone_id: "01a24748-a3ed-7e11-8048-b9c8d01814e4",
    started_at: "2026-12-05T17:38:44Z",
    duration_s: 10,
    clock_synced: true,
    sample_rate_hz: 384_000,
    raw: file(
      true,
      "/api/v1/recordings/01a24749-990a-7177-9f28-40a4b03d1dd4/audio?stream=raw",
      384_000,
      7_681_638,
    ),
    processed: file(
      true,
      "/api/v1/recordings/01a24749-990a-7177-9f28-40a4b03d1dd4/audio?stream=processed",
      48_000,
      960_270,
    ),
    analysis: {},
    detection_count: 1,
    ...overrides,
  } as Schemas["Recording"];
}

describe("the audio of a recording", () => {
  it("plays the processed stream where it is available, else the raw one", () => {
    expect(
      audioOf(recording({ raw: file(true, "/raw.wav"), processed: file(true, "/processed.wav") })),
    ).toBe("/processed.wav");
    expect(
      audioOf(recording({ raw: file(true, "/raw.wav"), processed: file(false, "/processed.wav") })),
    ).toBe("/raw.wav");
    expect(audioOf(recording({ raw: file(true, "/raw.wav"), processed: null }))).toBe("/raw.wav");
    expect(
      audioOf(recording({ raw: file(false, "/raw.wav"), processed: file(true, "/processed.wav") })),
    ).toBe("/processed.wav");
  });

  it("says why there is none: found missing, or deleted", () => {
    const none = { raw: file(false, ""), processed: file(false, "") };
    expect(audioGone(recording({}))).toBeNull();
    expect(audioGone(recording({ ...none }))).toBe("missing");
    expect(
      audioGone(
        recording({ ...none, deleted_at: "2026-12-06T08:00:00Z", deletion_reason: "missing" }),
      ),
    ).toBe("missing");
    expect(
      audioGone(
        recording({ ...none, deleted_at: "2026-12-06T08:00:00Z", deletion_reason: "retention" }),
      ),
    ).toBe("deleted");
  });
});

describe("downloadableStreams", () => {
  it("returns raw and processed streams when both are available", () => {
    const rec = recording({});
    expect(downloadableStreams(rec)).toEqual([
      {
        kind: "raw",
        url: rec.raw.audio_url,
        sizeBytes: 7_681_638,
        sampleRateHz: 384_000,
      },
      {
        kind: "processed",
        url: rec.processed?.audio_url,
        sizeBytes: 960_270,
        sampleRateHz: 48_000,
      },
    ]);
  });

  it("omits streams that were never recorded or are no longer available", () => {
    expect(downloadableStreams(recording({ processed: null })).map((s) => s.kind)).toEqual(["raw"]);
    expect(
      downloadableStreams(recording({ processed: file(false, "/processed.wav") })).map(
        (s) => s.kind,
      ),
    ).toEqual(["raw"]);
    expect(
      downloadableStreams(recording({ raw: file(false, "/raw.wav") })).map((s) => s.kind),
    ).toEqual(["processed"]);
    expect(
      downloadableStreams(
        recording({
          raw: file(false, ""),
          processed: file(false, ""),
          deleted_at: "2026-12-06T08:00:00Z",
          deletion_reason: "retention",
        }),
      ),
    ).toEqual([]);
  });
});

describe("triggerBrowserDownload", () => {
  it("triggers a native link download with an empty download attribute so the server header names the file", () => {
    const link = {
      href: "",
      download: "preset.wav",
      style: { display: "" },
      click: vi.fn(),
      remove: vi.fn(),
    };
    const append = vi.fn();
    vi.stubGlobal("document", {
      createElement: vi.fn(() => link),
      body: { append },
    });
    try {
      const url = "/api/v1/recordings/01a24749-990a-7177-9f28-40a4b03d1dd4/audio?stream=raw";
      triggerBrowserDownload(url);
      expect(link.href).toBe(url);
      expect(link.download).toBe("");
      expect(append).toHaveBeenCalledWith(link);
      expect(link.click).toHaveBeenCalledTimes(1);
      expect(link.remove).toHaveBeenCalledTimes(1);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("downloadMedia", () => {
  it("probes with HEAD without reading a body and triggers the browser download on 200", async () => {
    const fetchImpl = vi.fn<typeof fetch>(
      async () =>
        new Response(null, {
          status: 200,
          headers: {
            "Content-Type": "audio/flac",
            "Content-Disposition":
              'inline; filename="01a24749-990a-7177-9f28-40a4b03d1dd4_raw.flac"',
          },
        }),
    );
    const trigger = vi.fn<(url: string) => void>();
    const url = "/api/v1/recordings/01a24749-990a-7177-9f28-40a4b03d1dd4/audio?stream=raw";

    const outcome = await downloadMedia(url, {
      locale: "en",
      fetchImpl,
      trigger,
    });

    expect(outcome).toEqual({ kind: "ok" });
    expect(fetchImpl).toHaveBeenCalledWith(
      url,
      expect.objectContaining({
        method: "HEAD",
        credentials: "same-origin",
        headers: { "Accept-Language": "en" },
      }),
    );
    expect(trigger).toHaveBeenCalledWith(url);
  });

  it("reports 404, 410, 500 and 503 without starting a download", async () => {
    const cases: Array<{ status: number; contentType?: string; expectedCode: string }> = [
      { status: 404, expectedCode: "not_found" },
      { status: 410, expectedCode: "media_unavailable" },
      { status: 500, expectedCode: "internal_error" },
      { status: 503, contentType: "application/problem+json", expectedCode: "busy" },
      { status: 503, expectedCode: "internal_error" },
    ];

    for (const item of cases) {
      const trigger = vi.fn();
      const headers = item.contentType ? { "Content-Type": item.contentType } : undefined;
      const outcome = await downloadMedia("/api/v1/detections/123/clip", {
        fetchImpl: async () => new Response(null, { status: item.status, headers }),
        trigger,
      });
      expect(trigger).not.toHaveBeenCalled();
      expect(outcome.kind).toBe("problem");
      if (outcome.kind === "problem") {
        expect(outcome.problem.status).toBe(item.status);
        expect(outcome.problem.code).toBe(item.expectedCode);
      }
    }
  });

  it("notifies on 401 and returns unreachable or aborted on fetch failure", async () => {
    const onUnauthenticated = vi.fn();
    const trigger = vi.fn();
    const unauth = await downloadMedia("/api/v1/detections/123/clip", {
      fetchImpl: async () => new Response(null, { status: 401 }),
      trigger,
      onUnauthenticated,
    });
    expect(trigger).not.toHaveBeenCalled();
    expect(onUnauthenticated).toHaveBeenCalledTimes(1);
    expect(unauth.kind).toBe("problem");

    const unreachable = await downloadMedia("/api/v1/detections/123/clip", {
      fetchImpl: async () => {
        throw new TypeError("network down");
      },
      trigger,
    });
    expect(unreachable).toEqual({ kind: "unreachable" });

    const controller = new AbortController();
    controller.abort();
    const aborted = await downloadMedia("/api/v1/detections/123/clip", {
      signal: controller.signal,
      fetchImpl: async () => {
        throw new DOMException("Aborted", "AbortError");
      },
      trigger,
    });
    expect(aborted).toEqual({ kind: "aborted" });
    expect(trigger).not.toHaveBeenCalled();
  });

  it("aborts a stalled HEAD within the user-activation window and skips triggering a late download", async () => {
    expect(MEDIA_HEAD_TIMEOUT_MS).toBeGreaterThan(0);
    expect(MEDIA_HEAD_TIMEOUT_MS).toBeLessThan(5_000);

    vi.useFakeTimers();
    try {
      let headSignal: AbortSignal | undefined;
      const fetchImpl = vi.fn<typeof fetch>(
        (_input, init) =>
          new Promise<Response>((_resolve, reject) => {
            headSignal = init?.signal ?? undefined;
            headSignal?.addEventListener("abort", () => {
              reject(new DOMException("Timed out", "AbortError"));
            });
          }),
      );
      const trigger = vi.fn();

      const pending = downloadMedia("/api/v1/recordings/r1/audio?stream=raw", {
        fetchImpl,
        trigger,
      });

      await vi.advanceTimersByTimeAsync(MEDIA_HEAD_TIMEOUT_MS);
      const outcome = await pending;

      expect(headSignal?.aborted).toBe(true);
      expect(outcome).toEqual({ kind: "unreachable" });
      expect(trigger).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });
});
