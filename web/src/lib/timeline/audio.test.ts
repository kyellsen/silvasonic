import { describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import {
  audioGone,
  audioOf,
  detectionClipFilename,
  downloadableStreams,
  downloadMedia,
  MEDIA_HEAD_TIMEOUT_MS,
  parseContentDispositionFilename,
  recordingDownloadFilename,
  resolveDownloadFilename,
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

function detection(overrides: Partial<Schemas["Detection"]> = {}): Schemas["Detection"] {
  return {
    id: "01a2474d-2dff-7f46-9f1c-a94fdfad4297",
    recording_id: "01a24749-990a-7177-9f28-40a4b03d1dd4",
    microphone_id: "01a24748-a3ed-7e11-8048-b9c8d01814e4",
    analyzer: "birdnet",
    species_id: "turdus-merula",
    scientific_name: "Turdus merula",
    common_name: "Common Blackbird",
    started_at: "2026-12-05T17:38:47Z",
    ended_at: "2026-12-05T17:38:50Z",
    offset_s: 3,
    confidence: 0.91,
    clip_url: "/api/v1/detections/01a2474d-2dff-7f46-9f1c-a94fdfad4297/clip",
    review: { state: "unreviewed" },
    ...overrides,
  } as Schemas["Detection"];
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

describe("download filenames", () => {
  it("builds timestamped non-id filenames for recordings and detection clips", () => {
    const rec = recording({});
    const rawName = recordingDownloadFilename(rec, "raw", "Meadow North (1)");
    expect(rawName).toBe("2026-12-05T17-38-44Z_meadow-north-1_raw.wav");
    expect(rawName).not.toContain(rec.id);

    const procName = recordingDownloadFilename(rec, "processed", null, ".flac");
    expect(procName).toBe("2026-12-05T17-38-44Z_processed.flac");

    const det = detection();
    const clipName = detectionClipFilename(det, ".flac");
    expect(clipName).toBe("2026-12-05T17-38-47Z_turdus-merula.flac");
    expect(clipName).not.toContain(det.id);
  });

  it("parses Content-Disposition filenames and strips unsafe path segments", () => {
    expect(
      parseContentDispositionFilename(
        'inline; filename="2026-12-05T17-38-44Z_10s_a1b2c3d4_00000001.flac"',
      ),
    ).toBe("2026-12-05T17-38-44Z_10s_a1b2c3d4_00000001.flac");
    expect(
      parseContentDispositionFilename("attachment; filename*=UTF-8''2026-12-05T17-38-44Z_raw.flac"),
    ).toBe("2026-12-05T17-38-44Z_raw.flac");
    expect(parseContentDispositionFilename('inline; filename="../secret/clip.wav"')).toBe(
      "clip.wav",
    );
    expect(parseContentDispositionFilename("inline")).toBeNull();
  });

  it("keeps a server-stored non-id filename, and replaces id-only or missing names while keeping the true extension", () => {
    const id = "01a24749-990a-7177-9f28-40a4b03d1dd4";
    const fallbackName = "2026-12-05T17-38-44Z_meadow-north_raw.wav";

    // Stored filename from Content-Disposition is preserved verbatim.
    expect(
      resolveDownloadFilename(
        new Headers({
          "Content-Type": "audio/flac",
          "Content-Disposition":
            'inline; filename="2026-12-05T17-38-44Z_10s_a1b2c3d4_00000001.flac"',
        }),
        { id, fallbackName },
      ),
    ).toBe("2026-12-05T17-38-44Z_10s_a1b2c3d4_00000001.flac");

    // ID-only Content-Disposition filename yields the non-ID name with the server's .flac extension.
    expect(
      resolveDownloadFilename(
        new Headers({
          "Content-Type": "audio/flac",
          "Content-Disposition": `inline; filename="${id}_raw.flac"`,
        }),
        { id, fallbackName },
      ),
    ).toBe("2026-12-05T17-38-44Z_meadow-north_raw.flac");

    // Absent Content-Disposition infers the extension from Content-Type.
    expect(
      resolveDownloadFilename(new Headers({ "Content-Type": "audio/flac" }), { id, fallbackName }),
    ).toBe("2026-12-05T17-38-44Z_meadow-north_raw.flac");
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
              'inline; filename="2026-12-05T17-38-44Z_10s_a1b2c3d4_00000001.flac"',
          },
        }),
    );
    const trigger = vi.fn<(url: string, filename: string) => void>();
    const url = "/api/v1/recordings/01a24749-990a-7177-9f28-40a4b03d1dd4/audio?stream=raw";

    const outcome = await downloadMedia(url, {
      id: "01a24749-990a-7177-9f28-40a4b03d1dd4",
      fallbackName: "2026-12-05T17-38-44Z_raw.wav",
      locale: "en",
      fetchImpl,
      trigger,
    });

    expect(outcome).toEqual({
      kind: "ok",
      filename: "2026-12-05T17-38-44Z_10s_a1b2c3d4_00000001.flac",
    });
    expect(fetchImpl).toHaveBeenCalledWith(
      url,
      expect.objectContaining({
        method: "HEAD",
        credentials: "same-origin",
        headers: { "Accept-Language": "en" },
      }),
    );
    expect(trigger).toHaveBeenCalledWith(url, "2026-12-05T17-38-44Z_10s_a1b2c3d4_00000001.flac");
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
        id: "123",
        fallbackName: "2026-12-05T17-38-47Z_turdus-merula.wav",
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
      id: "123",
      fallbackName: "clip.wav",
      fetchImpl: async () => new Response(null, { status: 401 }),
      trigger,
      onUnauthenticated,
    });
    expect(trigger).not.toHaveBeenCalled();
    expect(onUnauthenticated).toHaveBeenCalledTimes(1);
    expect(unauth.kind).toBe("problem");

    const unreachable = await downloadMedia("/api/v1/detections/123/clip", {
      id: "123",
      fallbackName: "clip.wav",
      fetchImpl: async () => {
        throw new TypeError("network down");
      },
      trigger,
    });
    expect(unreachable).toEqual({ kind: "unreachable" });

    const controller = new AbortController();
    controller.abort();
    const aborted = await downloadMedia("/api/v1/detections/123/clip", {
      id: "123",
      fallbackName: "clip.wav",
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
        id: "r1",
        fallbackName: "2026-12-05T17-38-44Z_raw.wav",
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
