// The audio of a recording, stream by stream (`RecordingFile.available`):
// each stream is available on its own, and `audio_url` is null for one that
// is not. A recording plays the standard (processed) stream where it can,
// else the raw one; with neither it says why: deleted, or found missing.
//
// Downloads check the media endpoint with `HEAD` first (transferring zero
// audio bytes) so 404/410/5xx answers appear inline instead of starting a
// broken file, then hand the URL off to the browser's native download so large
// files (384 kHz segments) stream straight to disk.
import type { Schemas } from "#lib/api/client.ts";
import { isProblemResponse, type Problem, toProblem } from "#lib/api/problem.ts";

/** Stream kinds served by `GET /recordings/{recording_id}/audio`. */
export type AudioStreamKind = "raw" | "processed";

/** One stream of a recording that is currently available to download. */
export interface DownloadableStream {
  kind: AudioStreamKind;
  url: string;
  sizeBytes: number;
  sampleRateHz: number;
}

/** The file to listen to: the processed stream where it is available, else the raw one, else null. */
export function audioOf(recording: Schemas["Recording"]): string | null {
  const processed = recording.processed?.available ? (recording.processed.audio_url ?? null) : null;
  return processed ?? (recording.raw.available ? (recording.raw.audio_url ?? null) : null);
}

/**
 * Why a recording has no audio to play: `missing` when the station found its
 * file gone or empty (`deletion_reason: missing`, or no stream available
 * though it was never deleted), `deleted` when retention or a person deleted
 * it, and null while a stream can be played.
 */
export function audioGone(recording: Schemas["Recording"]): "deleted" | "missing" | null {
  if (audioOf(recording) !== null) return null;
  if (recording.deletion_reason === "missing" || !recording.deleted_at) return "missing";
  return "deleted";
}

/**
 * Every stored stream the API currently offers for `recording`, in contract
 * order (`raw`, then `processed`). Streams never recorded or no longer on disk
 * are omitted so views render no dead download controls.
 */
export function downloadableStreams(recording: Schemas["Recording"]): DownloadableStream[] {
  const streams: DownloadableStream[] = [];
  if (recording.raw.available && recording.raw.audio_url) {
    streams.push({
      kind: "raw",
      url: recording.raw.audio_url,
      sizeBytes: recording.raw.size_bytes,
      sampleRateHz: recording.raw.sample_rate_hz,
    });
  }
  if (recording.processed?.available && recording.processed.audio_url) {
    streams.push({
      kind: "processed",
      url: recording.processed.audio_url,
      sizeBytes: recording.processed.size_bytes,
      sampleRateHz: recording.processed.sample_rate_hz,
    });
  }
  return streams;
}

/**
 * Starts the browser's native file download of `url` without buffering bytes
 * in JS memory. Uses an empty `download` attribute so the browser names the
 * file from the Station API's `Content-Disposition` header rather than a
 * client-guessed extension.
 */
export function triggerBrowserDownload(url: string): void {
  const link = document.createElement("a");
  link.href = url;
  link.download = "";
  link.style.display = "none";
  document.body.append(link);
  try {
    link.click();
  } finally {
    link.remove();
  }
}

function mediaHeadProblem(response: Response): Problem {
  const base = toProblem(response, undefined);
  switch (response.status) {
    case 401:
      return { ...base, code: "unauthenticated" };
    case 403:
      return { ...base, code: "forbidden" };
    case 404:
      return { ...base, code: "not_found" };
    case 410:
      return { ...base, code: "media_unavailable" };
    case 429:
      return { ...base, code: "rate_limited" };
    case 503:
      return { ...base, code: isProblemResponse(response) ? "busy" : "internal_error" };
    default:
      if (response.status >= 500) {
        return { ...base, code: "internal_error" };
      }
      return base;
  }
}

export type MediaDownloadOutcome =
  | { kind: "ok" }
  | { kind: "aborted" }
  | { kind: "unreachable" }
  | { kind: "problem"; problem: Problem };

/**
 * Maximum wait for the media `HEAD` check before giving up: stays inside
 * Chromium's ~5 s transient user-activation window so a slow station neither
 * hangs the UI nor fires a late programmatic download that counts as automatic.
 */
export const MEDIA_HEAD_TIMEOUT_MS = 4_000;

export interface DownloadMediaOptions {
  signal?: AbortSignal;
  timeoutMs?: number;
  locale?: string;
  fetchImpl?: typeof fetch;
  trigger?: (url: string) => void;
  onUnauthenticated?: () => void;
}

/**
 * Verifies media availability via `HEAD` (same-origin cookie auth, zero body
 * bytes) within `MEDIA_HEAD_TIMEOUT_MS` and only then triggers the browser's
 * own download.
 */
export async function downloadMedia(
  url: string,
  options: DownloadMediaOptions = {},
): Promise<MediaDownloadOutcome> {
  const fetchFn = options.fetchImpl ?? fetch;
  const trigger = options.trigger ?? triggerBrowserDownload;
  const timeoutMs = options.timeoutMs ?? MEDIA_HEAD_TIMEOUT_MS;
  const probe = new AbortController();
  const abortProbe = () => probe.abort();
  if (options.signal?.aborted) {
    return { kind: "aborted" };
  }
  options.signal?.addEventListener("abort", abortProbe, { once: true });
  let timedOut = false;
  const timer =
    timeoutMs > 0
      ? setTimeout(() => {
          timedOut = true;
          probe.abort();
        }, timeoutMs)
      : undefined;
  let response: Response;
  try {
    response = await fetchFn(url, {
      method: "HEAD",
      credentials: "same-origin",
      headers: options.locale ? { "Accept-Language": options.locale } : undefined,
      signal: probe.signal,
    });
  } catch {
    if (options.signal?.aborted && !timedOut) return { kind: "aborted" };
    return { kind: "unreachable" };
  } finally {
    if (timer !== undefined) clearTimeout(timer);
    options.signal?.removeEventListener("abort", abortProbe);
  }
  if (options.signal?.aborted) return { kind: "aborted" };
  if (timedOut) return { kind: "unreachable" };
  if (response.ok) {
    trigger(url);
    return { kind: "ok" };
  }
  const problem = mediaHeadProblem(response);
  if (problem.status === 401) {
    options.onUnauthenticated?.();
  }
  return { kind: "problem", problem };
}
