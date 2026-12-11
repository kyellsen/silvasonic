// Reactive download state for media links (recording streams and detection
// clips): tracks the in-flight HEAD check, surfaces inline error messages, and
// cancels stale checks when the viewed item changes or unmounts.
import { auth } from "#lib/auth/session.svelte.ts";
import { i18n, problemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { type DownloadMediaOptions, downloadMedia, type MediaDownloadOutcome } from "./audio.ts";

export type DownloadRunner = (
  url: string,
  options: DownloadMediaOptions,
) => Promise<MediaDownloadOutcome>;

export class MediaDownloader {
  busyKey = $state<string | null>(null);
  error = $state<string | null>(null);
  #controller: AbortController | null = null;
  #runner: DownloadRunner;

  constructor(runner: DownloadRunner = downloadMedia) {
    this.#runner = runner;
  }

  get busy(): boolean {
    return this.busyKey !== null;
  }

  isBusy(key: string): boolean {
    return this.busyKey === key;
  }

  reset(): void {
    this.#controller?.abort();
    this.#controller = null;
    this.busyKey = null;
    this.error = null;
  }

  async start(
    key: string,
    url: string,
    options: { id: string; fallbackName: string },
  ): Promise<void> {
    if (this.busyKey !== null) return;
    this.#controller?.abort();
    const controller = new AbortController();
    this.#controller = controller;
    this.busyKey = key;
    this.error = null;
    try {
      const outcome = await this.#runner(url, {
        id: options.id,
        fallbackName: options.fallbackName,
        locale: i18n.locale,
        signal: controller.signal,
        onUnauthenticated: () => auth.handleUnauthenticated(false),
      });
      if (this.#controller !== controller || outcome.kind === "aborted") return;
      if (outcome.kind === "unreachable") {
        this.error = m.media_download_failed();
      } else if (outcome.kind === "problem") {
        this.error = problemText(outcome.problem);
      }
    } finally {
      if (this.#controller === controller) {
        this.#controller = null;
        this.busyKey = null;
      }
    }
  }
}
