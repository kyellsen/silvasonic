// The file a waveform is drawn from, read whole by the page itself rather
// than by Wavesurfer: every part that arrives restarts the wait, whether or
// not the answer names its length, so the limit measures a stall and not the
// time a slow line needs. A recording deleted, or missing on disk, is `410`.
import { WAVEFORM_STALL_MS } from "./plan.ts";

/** Why a file was not read: deleted or missing (`410`), nothing arrived for a while, or else. */
export type ReadFailure = "gone" | "stalled" | "failed";

export class ReadError extends Error {
  constructor(
    readonly kind: ReadFailure,
    message: string,
  ) {
    super(message);
    this.name = "ReadError";
  }
}

/**
 * Reads a file whole. It fails with `stalled` once nothing arrived for
 * `stall` milliseconds, and with `failed` when `signal` ends the read.
 */
export async function readFile(
  url: string,
  signal: AbortSignal,
  stall: number = WAVEFORM_STALL_MS,
): Promise<Blob> {
  const reading = new AbortController();
  const end = () => reading.abort();
  if (signal.aborted) end();
  else signal.addEventListener("abort", end, { once: true });
  let stalled = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const wait = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      stalled = true;
      reading.abort();
    }, stall);
  };
  wait();
  try {
    const response = await fetch(url, { signal: reading.signal });
    if (response.status === 410) throw new ReadError("gone", `${url}: 410`);
    if (!response.ok || !response.body) {
      throw new ReadError("failed", `${url}: ${response.status}`);
    }
    wait();
    const reader = response.body.getReader();
    const parts: BlobPart[] = [];
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      parts.push(value);
      wait();
    }
    return new Blob(parts, { type: response.headers.get("Content-Type") ?? "" });
  } catch (error) {
    if (error instanceof ReadError) throw error;
    if (stalled) throw new ReadError("stalled", `${url}: nothing arrived for ${stall} ms`);
    throw new ReadError("failed", `${url}: ${String(error)}`);
  } finally {
    clearTimeout(timer);
    signal.removeEventListener("abort", end);
  }
}
