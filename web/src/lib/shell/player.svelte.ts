// What is sounding (web_interface_shell.md §7): one clip at a time, played by
// one audio element, shown in the player bar while it plays. The media come
// from the URL fields of the API (`clip_url`, `audio_url`). A file the station
// does not deliver (`410 media_unavailable`, no answer) fails that track
// alone, which the bar and the inspector say; the next one is tried as usual.
import type { Schemas } from "#lib/api/client.ts";

export interface Track {
  /** What is playing, such as a species name. */
  title: string;
  /** Where and when, such as a microphone and a time. */
  subtitle: string;
  src: string;
  /** The detection the clip belongs to; selecting the bar opens it in the inspector. */
  detection: Schemas["Detection"] | null;
  /** The recording that plays, where it is one; selecting the bar opens it. */
  recording?: Schemas["Recording"] | null;
}

export class Player {
  track = $state<Track | null>(null);
  playing = $state(false);
  /** 0 to 1. */
  progress = $state(0);
  /** The station did not deliver what plays now. */
  failed = $state(false);
  #audio: HTMLAudioElement | null = null;
  /**
   * Where the file starts once its length is known, in seconds: a position
   * set before that is lost. One at a time; a later start overwrites it.
   */
  #start: number | null = null;

  #element(): HTMLAudioElement {
    if (this.#audio) return this.#audio;
    const audio = new Audio();
    audio.addEventListener("playing", () => {
      this.playing = true;
    });
    audio.addEventListener("pause", () => {
      this.playing = false;
    });
    audio.addEventListener("ended", () => {
      this.playing = false;
      this.progress = 1;
    });
    audio.addEventListener("loadedmetadata", () => {
      const start = this.#start;
      this.#start = null;
      if (start !== null) audio.currentTime = Math.min(start, audio.duration);
    });
    audio.addEventListener("timeupdate", () => {
      this.progress = audio.duration > 0 ? audio.currentTime / audio.duration : 0;
    });
    audio.addEventListener("error", () => {
      this.playing = false;
      this.failed = true;
    });
    this.#audio = audio;
    return audio;
  }

  /** Starts a clip, from its beginning or `from` seconds into it; the bar appears. */
  play(track: Track, from = 0): void {
    const audio = this.#element();
    this.track = track;
    this.failed = false;
    this.progress = 0;
    this.#start = from > 0 ? from : null;
    audio.src = track.src;
    // A refused or failed start arrives as the element's `error` event too.
    audio.play().catch(() => {});
  }

  /** Pauses or resumes the clip. */
  toggle(): void {
    const audio = this.#audio;
    if (!audio || this.failed) return;
    if (audio.paused) audio.play().catch(() => {});
    else audio.pause();
  }

  /** Whether the element is paused; a file asked to play is not, even while it still loads. */
  get paused(): boolean {
    return this.#audio?.paused ?? true;
  }

  /** Moves to a place in what plays, in seconds; before its length is known, it starts there. */
  seekTo(seconds: number): void {
    const audio = this.#audio;
    if (!audio || this.failed || !Number.isFinite(seconds)) return;
    if (audio.duration > 0) {
      // A start still waiting for the metadata event would undo this move.
      this.#start = null;
      audio.currentTime = Math.min(audio.duration, Math.max(0, seconds));
    } else this.#start = Math.max(0, seconds);
  }

  /** Moves to a place in what plays, 0 to 1. */
  seek(share: number): void {
    const audio = this.#audio;
    if (!audio || this.failed || !(audio.duration > 0)) return;
    this.#start = null;
    audio.currentTime = Math.min(1, Math.max(0, share)) * audio.duration;
  }

  /** Whether this file was asked for last and the station did not deliver it. */
  failedOn(src: string): boolean {
    return this.failed && this.track?.src === src;
  }

  /** Replaces the held detection snapshot when a review updates it on the server. */
  updateDetection(detection: Schemas["Detection"]): void {
    if (this.track?.detection?.id === detection.id) {
      this.track = { ...this.track, detection };
    }
  }

  /** Stops the clip; the bar disappears. */
  stop(): void {
    this.#audio?.pause();
    this.#audio?.removeAttribute("src");
    this.#start = null;
    this.track = null;
    this.playing = false;
    this.failed = false;
    this.progress = 0;
  }
}

/** The app's one player. */
export const player = new Player();
