import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Player, type Track } from "./player.svelte.ts";

/** An audio element as far as the player uses it: a file loads when the test says so. */
class FakeAudio extends EventTarget {
  #src = "";
  paused = true;
  duration = Number.NaN;
  #time = 0;
  /** Positions set before the file's length was known; the element drops them. */
  dropped: number[] = [];

  get src(): string {
    return this.#src;
  }

  /** A new file is not read yet: its length is unknown and it stands at its start. */
  set src(value: string) {
    this.#src = value;
    this.duration = Number.NaN;
    this.#time = 0;
  }

  get currentTime(): number {
    return this.#time;
  }

  set currentTime(value: number) {
    if (Number.isNaN(this.duration)) {
      this.dropped.push(value);
      return;
    }
    this.#time = value;
  }

  play(): Promise<void> {
    this.paused = false;
    return Promise.resolve();
  }

  pause(): void {
    this.paused = true;
    this.dispatchEvent(new Event("pause"));
  }

  removeAttribute(): void {
    this.src = "";
  }

  /** The station answers: the length is known. */
  load(duration: number): void {
    this.measure(duration);
    this.announce();
  }

  /** The length is known; the element has not yet told anyone (a queued task). */
  measure(duration: number): void {
    this.duration = duration;
  }

  /** The queued metadata event arrives. */
  announce(): void {
    this.dispatchEvent(new Event("loadedmetadata"));
  }
}

let made: FakeAudio[] = [];

beforeEach(() => {
  made = [];
  vi.stubGlobal(
    "Audio",
    class extends FakeAudio {
      constructor() {
        super();
        made.push(this);
      }
    },
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

function track(src: string): Track {
  return { title: "Recording", subtitle: "", src, detection: null };
}

function element(): FakeAudio {
  const audio = made[0];
  if (!audio) throw new Error("the player made no audio element");
  return audio;
}

describe("starting partway into a file", () => {
  it("moves there once the file's length is known", () => {
    const player = new Player();
    player.play(track("/a.wav"), 7);
    expect(element().currentTime).toBe(0);
    element().load(10);
    expect(element().currentTime).toBe(7);
  });

  it("takes the last place asked for before the file loads", () => {
    const player = new Player();
    player.play(track("/a.wav"), 3);
    // A second click while the station still answers: the same file, another place.
    expect(player.paused).toBe(false);
    player.seekTo(7);
    element().load(10);
    expect(element().currentTime).toBe(7);
    expect(player.paused).toBe(false);
  });

  it("moves at once while the file plays", () => {
    const player = new Player();
    player.play(track("/a.wav"));
    element().load(10);
    player.seekTo(4);
    expect(element().currentTime).toBe(4);
    player.seekTo(12);
    expect(element().currentTime).toBe(10);
  });

  it("does not carry a start over to the next file", () => {
    const player = new Player();
    player.play(track("/a.wav"), 5);
    // The first file never loads (the station refused it); the next starts at its beginning.
    player.play(track("/b.wav"));
    element().load(10);
    expect(element().currentTime).toBe(0);
    player.play(track("/c.wav"), 2);
    player.stop();
    player.play(track("/c.wav"));
    element().load(10);
    expect(element().currentTime).toBe(0);
  });

  it("keeps a move made after the length is known but before the element says so", () => {
    const player = new Player();
    player.play(track("/a.wav"), 3);
    element().measure(10);
    player.seekTo(7);
    element().announce();
    expect(element().currentTime).toBe(7);
    player.play(track("/b.wav"), 3);
    element().measure(10);
    player.seek(0.5);
    element().announce();
    expect(element().currentTime).toBe(5);
  });

  it("ignores a place that is no number", () => {
    const player = new Player();
    player.play(track("/a.wav"));
    player.seekTo(Number.NaN);
    element().load(10);
    expect(element().currentTime).toBe(0);
  });
});
