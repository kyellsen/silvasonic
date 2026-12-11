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

const CONTROL_CHARS_RE = /\p{Cc}/gu;
const COMBINING_MARKS_RE = /\p{Mn}/gu;
const SAFE_EXT_RE = /(\.[a-z0-9]{1,8})$/i;

function sanitizeBasename(raw: string): string | null {
  const stripped = raw.replace(CONTROL_CHARS_RE, "").trim();
  const base = stripped.split(/[/\\]/).pop()?.trim() ?? "";
  if (base === "" || base === "." || base === "..") return null;
  return base;
}

/**
 * Extracts a safe basename from a `Content-Disposition` header (`filename*`
 * per RFC 5987, then `filename`), returning null when absent or unusable.
 */
export function parseContentDispositionFilename(header: string | null): string | null {
  if (!header) return null;
  const extended = /filename\*\s*=\s*(?:[A-Za-z0-9_-]+'[A-Za-z0-9_-]*')?([^;\r\n]+)/i.exec(header);
  if (extended?.[1]) {
    const raw = extended[1].trim().replace(/^"(.*)"$/, "$1");
    try {
      const decoded = decodeURIComponent(raw);
      const safe = sanitizeBasename(decoded);
      if (safe) return safe;
    } catch {
      const safe = sanitizeBasename(raw);
      if (safe) return safe;
    }
  }
  const quoted = /filename\s*=\s*"((?:\\.|[^"\\])*)"/i.exec(header);
  if (quoted?.[1] !== undefined) {
    return sanitizeBasename(quoted[1].replace(/\\(.)/g, "$1"));
  }
  const plain = /filename\s*=\s*([^;\s]+)/i.exec(header);
  if (plain?.[1]) {
    return sanitizeBasename(plain[1]);
  }
  return null;
}

function extensionFromFilename(filename: string | null): string | null {
  if (!filename) return null;
  const match = SAFE_EXT_RE.exec(filename);
  return match?.[1] ? match[1].toLowerCase() : null;
}

function extensionFromMediaType(contentType: string | null): string | null {
  if (!contentType) return null;
  const mime = contentType.split(";", 1)[0]?.trim().toLowerCase() ?? "";
  if (mime === "audio/flac" || mime === "audio/x-flac") return ".flac";
  if (
    mime === "audio/wav" ||
    mime === "audio/x-wav" ||
    mime === "audio/wave" ||
    mime === "audio/vnd.wave"
  ) {
    return ".wav";
  }
  return null;
}

function replaceExtension(filename: string, ext: string): string {
  return SAFE_EXT_RE.test(filename) ? filename.replace(SAFE_EXT_RE, ext) : `${filename}${ext}`;
}

function isIdFilename(filename: string, id: string): boolean {
  const stem = filename.replace(SAFE_EXT_RE, "").toLowerCase();
  const target = id.toLowerCase();
  if (!target) return false;
  return stem === target || stem.startsWith(`${target}_`) || stem.startsWith(`${target}-`);
}

function utcFilenameStamp(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "recording";
  return date
    .toISOString()
    .replace(/\.\d{3}Z$/, "Z")
    .replaceAll(":", "-");
}

function filenameSlug(text: string | null | undefined): string {
  if (!text) return "";
  return text
    .normalize("NFKD")
    .replace(COMBINING_MARKS_RE, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 48);
}

/**
 * Fallback non-ID file name for a recording stream, using ADR-0011 UTC
 * timestamp format and optional microphone slug.
 */
export function recordingDownloadFilename(
  recording: Schemas["Recording"],
  stream: AudioStreamKind,
  microphoneName?: string | null,
  ext = ".wav",
): string {
  const stamp = utcFilenameStamp(recording.started_at);
  const mic = filenameSlug(microphoneName);
  const parts = [stamp, mic, stream].filter(Boolean);
  return `${parts.join("_")}${ext}`;
}

/**
 * Fallback non-ID file name for a detection clip, using UTC timestamp and the
 * species slug.
 */
export function detectionClipFilename(detection: Schemas["Detection"], ext = ".wav"): string {
  const stamp = utcFilenameStamp(detection.started_at);
  const species = filenameSlug(detection.species_id) || "clip";
  return `${stamp}_${species}${ext}`;
}

/**
 * Picks the proposed download file name from the server's `HEAD` response
 * headers: keeps a stored non-ID filename from `Content-Disposition` verbatim,
 * and otherwise applies the server's actual extension (`.flac` or `.wav`) to
 * the descriptive non-ID fallback name.
 */
export function resolveDownloadFilename(
  headers: Headers,
  options: { id: string; fallbackName: string },
): string {
  const fromHeader = parseContentDispositionFilename(headers.get("content-disposition"));
  if (fromHeader && !isIdFilename(fromHeader, options.id)) {
    return fromHeader;
  }
  const ext =
    extensionFromFilename(fromHeader) ??
    extensionFromMediaType(headers.get("content-type")) ??
    extensionFromFilename(options.fallbackName) ??
    ".wav";
  return replaceExtension(options.fallbackName, ext);
}

/** Starts the browser's native file download of `url` without buffering bytes in JS memory. */
export function triggerBrowserDownload(url: string, filename: string): void {
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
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
  | { kind: "ok"; filename: string }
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
  id: string;
  fallbackName: string;
  signal?: AbortSignal;
  timeoutMs?: number;
  locale?: string;
  fetchImpl?: typeof fetch;
  trigger?: (url: string, filename: string) => void;
  onUnauthenticated?: () => void;
}

/**
 * Verifies media availability via `HEAD` (same-origin cookie auth, zero body
 * bytes) within `MEDIA_HEAD_TIMEOUT_MS` and only then triggers the browser's
 * own download.
 */
export async function downloadMedia(
  url: string,
  options: DownloadMediaOptions,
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
    const filename = resolveDownloadFilename(response.headers, {
      id: options.id,
      fallbackName: options.fallbackName,
    });
    trigger(url, filename);
    return { kind: "ok", filename };
  }
  const problem = mediaHeadProblem(response);
  if (problem.status === 401) {
    options.onUnauthenticated?.();
  }
  return { kind: "problem", problem };
}
