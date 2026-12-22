// Reactive Web Audio controller for 10x time-expanded ultrasonic playback.
// Plays decoded samples from an AudioBuffer at one tenth of the file's sample
// rate, coordinates single-sound playback with the app's normal Player without
// touching the shell, and frees its AudioContext and AudioBuffer on stop.
import { player } from "#lib/shell/player.svelte.ts";
import {
  buildExpandedAudioBuffer,
  fetchAndDecodeWindow,
  type TimeExpansionWindow,
} from "./time-expansion.ts";

export type TimeExpansionPhase = "idle" | "loading" | "playing" | "paused" | "error";

/** Ensures at most one time-expansion instance sounds across the app at once. */
let activeController: TimeExpansionController | null = null;

function createAudioContext(): AudioContext {
  const ctor = globalThis.AudioContext;
  if (typeof ctor !== "function") {
    throw new Error("Web Audio is not available in this browser.");
  }
  return new ctor();
}

export class TimeExpansionController {
  phase = $state<TimeExpansionPhase>("idle");
  /** 0 to 1 within the current expanded playback window. */
  progress = $state(0);
  /** Elapsed position in expanded seconds. */
  currentExpandedS = $state(0);
  /** Decoded window currently loaded or playing. */
  window = $state<TimeExpansionWindow | null>(null);
  error = $state<string | null>(null);

  #ctx: AudioContext | null = null;
  #buffer: AudioBuffer | null = null;
  #source: AudioBufferSourceNode | null = null;
  #abort: AbortController | null = null;
  #rafId: number | null = null;
  #cacheKey: string | null = null;
  #offsetS = 0;
  #startedAtCtxTime = 0;
  #generation = 0;

  async play(
    url: string,
    options: { focusS?: number | null; knownDurationS?: number } = {},
  ): Promise<void> {
    // Enforce one sound at a time across the app.
    if (activeController && activeController !== this) {
      activeController.stop();
    }
    player.stop();
    activeController = this;

    const focusKey =
      typeof options.focusS === "number" && Number.isFinite(options.focusS)
        ? Math.round(options.focusS * 100)
        : "none";
    const cacheKey = `${url}|${focusKey}`;

    // Resume an already-decoded window without re-fetching.
    if (
      this.#buffer !== null &&
      this.#ctx !== null &&
      this.#cacheKey === cacheKey &&
      (this.phase === "paused" || this.phase === "idle")
    ) {
      const startAt = this.#offsetS >= this.#buffer.duration ? 0 : this.#offsetS;
      this.#generation += 1;
      this.#startSource(this.#ctx, this.#buffer, startAt, this.#generation);
      return;
    }

    this.#generation += 1;
    const gen = this.#generation;
    this.#abort?.abort();
    const abort = new AbortController();
    this.#abort = abort;
    this.#stopSource();
    this.#cancelTick();
    this.error = null;
    this.phase = "loading";

    // Create/reuse the AudioContext synchronously inside the user click gesture.
    let ctx: AudioContext;
    try {
      ctx = this.#ctx ?? createAudioContext();
      this.#ctx = ctx;
      void ctx.resume().catch(() => {});
    } catch (err) {
      this.phase = "error";
      this.error = err instanceof Error ? err.message : String(err);
      return;
    }

    try {
      const decoded = await fetchAndDecodeWindow(url, {
        focusS: options.focusS,
        knownDurationS: options.knownDurationS,
        signal: abort.signal,
      });
      if (gen !== this.#generation || abort.signal.aborted) return;
      const buffer = buildExpandedAudioBuffer(ctx, decoded);
      if (gen !== this.#generation || abort.signal.aborted) return;
      this.#buffer = buffer;
      this.#cacheKey = cacheKey;
      this.window = decoded.window;
      this.#offsetS = 0;
      this.#startSource(ctx, buffer, 0, gen);
    } catch (err) {
      if (gen !== this.#generation || abort.signal.aborted) return;
      this.phase = "error";
      this.error = err instanceof Error ? err.message : String(err);
    }
  }

  pause(): void {
    if (this.phase !== "playing") return;
    const duration = this.#buffer?.duration ?? 0;
    const elapsed = this.#ctx ? Math.max(0, this.#ctx.currentTime - this.#startedAtCtxTime) : 0;
    this.#offsetS = duration > 0 ? Math.min(duration, this.#offsetS + elapsed) : 0;
    this.currentExpandedS = this.#offsetS;
    this.progress = duration > 0 ? this.#offsetS / duration : 0;
    this.#stopSource();
    this.#cancelTick();
    this.phase = "paused";
  }

  toggle(url: string, options: { focusS?: number | null; knownDurationS?: number } = {}): void {
    if (this.phase === "playing") {
      this.pause();
    } else if (this.phase !== "loading") {
      void this.play(url, options);
    }
  }

  seek(share: number): void {
    if (!Number.isFinite(share)) return;
    const clamped = Math.max(0, Math.min(1, share));
    const duration = this.#buffer?.duration ?? this.window?.expandedDurationS ?? 0;
    if (!(duration > 0)) return;
    const nextOffset = clamped * duration;
    this.#offsetS = nextOffset;
    this.currentExpandedS = nextOffset;
    this.progress = clamped;
    if (this.phase === "playing" && this.#ctx && this.#buffer) {
      this.#generation += 1;
      this.#startSource(this.#ctx, this.#buffer, nextOffset, this.#generation);
    }
  }

  stop(): void {
    this.#generation += 1;
    this.#abort?.abort();
    this.#abort = null;
    this.#stopSource();
    this.#cancelTick();
    const ctx = this.#ctx;
    this.#ctx = null;
    if (ctx) {
      void ctx.close().catch(() => {});
    }
    this.#buffer = null;
    this.#cacheKey = null;
    this.#offsetS = 0;
    this.#startedAtCtxTime = 0;
    this.window = null;
    this.progress = 0;
    this.currentExpandedS = 0;
    this.error = null;
    this.phase = "idle";
    if (activeController === this) {
      activeController = null;
    }
  }

  invalidateWindow(): void {
    this.stop();
  }

  #startSource(ctx: AudioContext, buffer: AudioBuffer, offsetS: number, gen: number): void {
    this.#stopSource();
    this.#cancelTick();
    void ctx.resume().catch(() => {});
    const source = ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(ctx.destination);
    const clampedOffset = Math.max(0, Math.min(buffer.duration, offsetS));
    this.#source = source;
    this.#offsetS = clampedOffset;
    this.#startedAtCtxTime = ctx.currentTime;
    this.currentExpandedS = clampedOffset;
    this.progress = buffer.duration > 0 ? clampedOffset / buffer.duration : 0;
    this.phase = "playing";
    source.onended = () => {
      if (this.#generation !== gen || this.#source !== source) return;
      this.#source = null;
      this.#cancelTick();
      this.#offsetS = 0;
      this.currentExpandedS = buffer.duration;
      this.progress = 1;
      this.phase = "idle";
    };
    source.start(0, clampedOffset);
    this.#scheduleTick(gen);
  }

  #stopSource(): void {
    const source = this.#source;
    this.#source = null;
    if (!source) return;
    source.onended = null;
    try {
      source.stop();
    } catch {
      // Source may have already stopped.
    }
    source.disconnect();
  }

  #scheduleTick(gen: number): void {
    if (typeof globalThis.requestAnimationFrame !== "function") return;
    const step = () => {
      if (this.#generation !== gen || this.phase !== "playing" || !this.#ctx || !this.#buffer) {
        return;
      }
      const duration = this.#buffer.duration;
      const elapsed = Math.max(0, this.#ctx.currentTime - this.#startedAtCtxTime);
      const pos = Math.min(duration, this.#offsetS + elapsed);
      this.currentExpandedS = pos;
      this.progress = duration > 0 ? pos / duration : 0;
      this.#rafId = globalThis.requestAnimationFrame(step);
    };
    this.#rafId = globalThis.requestAnimationFrame(step);
  }

  #cancelTick(): void {
    if (this.#rafId !== null && typeof globalThis.cancelAnimationFrame === "function") {
      globalThis.cancelAnimationFrame(this.#rafId);
    }
    this.#rafId = null;
  }
}
