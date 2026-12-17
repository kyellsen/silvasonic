// What every page needs of the station: its identity, its microphones, what
// it offers, and its live status. The header's status dot and station menu
// read them, and so do the pages. Live status is asked for again every half
// minute while the page is visible, and a read without an answer by the next
// one counts as no answer; an operation the station does not offer yet is
// asked for once and then left alone.
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import { type Dot, dotOf } from "./dot.ts";

/** How often the present state is read again. */
export const REFRESH_MS = 30_000;

class StationState {
  readonly info = new Query<Schemas["Info"]>();
  readonly identity = new Query<Schemas["Station"]>();
  readonly microphones = new Query<Schemas["MicrophonePage"]>({ within: REFRESH_MS });
  readonly status = new Query<Schemas["StationStatus"]>({ within: REFRESH_MS });
  readonly sync = new Query<Schemas["SyncStatus"]>({ within: REFRESH_MS });
  readonly alerts = new Query<Schemas["AlertPage"]>({ within: REFRESH_MS });
  #timer: ReturnType<typeof setInterval> | null = null;

  /** Hollow while the live status could not be read again: an old green is never shown. */
  get dot(): Dot {
    return this.status.stale ? "stale" : dotOf(this.status.data);
  }

  /** A microphone's name for a detection or a recording, or null while unknown. */
  microphoneName(id: string): string | null {
    return this.microphones.data?.items.find((microphone) => microphone.id === id)?.name ?? null;
  }

  /** Whether the station offers a planned feature (`GET /info`). */
  has(capability: string): boolean {
    return this.info.data?.capabilities.includes(capability) ?? false;
  }

  /** Reads everything once and starts the refresh; returns what stops it. */
  start(): () => void {
    // The start of the app has read it already to know it faces a station (mode.svelte.ts).
    if (this.info.state.kind !== "ok") void this.info.load(() => call(api.GET("/info")));
    void this.identity.load(() => call(api.GET("/station")));
    void this.refresh();
    this.#timer = setInterval(() => {
      if (document.visibilityState === "visible") void this.refresh();
    }, REFRESH_MS);
    return () => {
      if (this.#timer) clearInterval(this.#timer);
      this.#timer = null;
    };
  }

  /** Reads active alerts once; shared by the header bell, Overview strip, and Analysis tile. */
  async refreshAlerts(): Promise<void> {
    if (this.alerts.state.kind === "unavailable") return;
    await this.alerts.refresh((signal) =>
      call(api.GET("/alerts", { params: { query: { state: ["active"] } }, signal })),
    );
  }

  /** Reads the present state again; a read still under way is not asked twice. */
  async refresh(): Promise<void> {
    const reads = [this.microphones.refresh((signal) => call(api.GET("/microphones", { signal })))];
    if (this.status.state.kind !== "unavailable") {
      reads.push(this.status.refresh((signal) => call(api.GET("/station/status", { signal }))));
    }
    if (this.sync.state.kind !== "unavailable") {
      reads.push(this.sync.refresh((signal) => call(api.GET("/sync", { signal }))));
    }
    reads.push(this.refreshAlerts());
    await Promise.all(reads);
  }
}

/** The app's one station state. */
export const station = new StationState();
