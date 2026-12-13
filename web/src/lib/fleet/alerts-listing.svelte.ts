// Paginated fleet alerts listing with live-refresh stale preservation:
// extends `Listing` so `ListFooter` works unchanged, adds `refresh()` matching
// `Query.refresh()` (keeps loaded alerts marked `stale` when a 30 s renewal
// fails transiently or loses connection), and tracks `paged` reactively so the
// panel pauses auto-refresh and drops its live `follows="now"` badge once the
// reader pages past the first page.
import type { FleetSchemas } from "#lib/api/fleet.ts";
import { type Ask, Listing } from "#lib/api/listing.svelte.ts";
import { busyRetry, keepsData, toQueryState } from "#lib/api/query.svelte.ts";

type FleetAlert = FleetSchemas["FleetAlert"];

export class FleetAlertListing extends Listing<FleetAlert> {
  /** True once the reader has loaded at least one additional page via `more()`. */
  paged = $state(false);
  #ask: Ask<FleetAlert> | null = null;
  #okAt: Date | null = null;
  #epoch = 0;
  #refreshController: AbortController | null = null;
  readonly #within: number | null;

  constructor({ within = null }: { within?: number | null } = {}) {
    super();
    this.#within = within;
  }

  #cancelRefresh(): void {
    this.#epoch += 1;
    this.#refreshController?.abort();
    this.#refreshController = null;
  }

  override async load(ask: Ask<FleetAlert>): Promise<void> {
    this.#cancelRefresh();
    const epoch = this.#epoch;
    this.#ask = ask;
    this.#okAt = null;
    this.paged = false;
    await super.load(ask);
    if (epoch === this.#epoch && this.state.kind === "ok") {
      this.#okAt = new Date();
    }
  }

  override async more(): Promise<void> {
    if (this.state.kind !== "ok" || this.state.data.next === null || this.adding === "loading") {
      return;
    }
    this.#cancelRefresh();
    const epoch = this.#epoch;
    await super.more();
    if (epoch === this.#epoch && this.adding === "idle" && this.state.kind === "ok") {
      this.paged = true;
    }
  }

  /**
   * Renews page 1 in place while keeping the last good alerts marked `stale`
   * on network outages or 5xx errors (mirroring `Query.refresh`). Skipped once
   * the reader has paged past page 1 or while another request is in flight.
   */
  async refresh(): Promise<void> {
    if (
      this.paged ||
      this.busy ||
      this.adding === "loading" ||
      this.#refreshController !== null ||
      this.#ask === null
    ) {
      return;
    }
    const ask = this.#ask;
    const epoch = ++this.#epoch;
    await this.#askRefresh(ask, epoch, 0);
  }

  override abort(): void {
    this.#cancelRefresh();
    super.abort();
  }

  async #askRefresh(ask: Ask<FleetAlert>, epoch: number, attempt: number): Promise<void> {
    const controller = new AbortController();
    this.#refreshController = controller;
    const limit =
      this.#within === null ? null : setTimeout(() => controller.abort(), this.#within);
    let result: Awaited<ReturnType<Ask<FleetAlert>>>;
    try {
      result = await ask(undefined, controller.signal);
    } finally {
      if (limit !== null) clearTimeout(limit);
      if (this.#refreshController === controller) this.#refreshController = null;
    }
    if (epoch !== this.#epoch) return;
    const wait = busyRetry(result, attempt);
    if (wait !== null) {
      setTimeout(() => {
        if (epoch === this.#epoch) void this.#askRefresh(ask, epoch, attempt + 1);
      }, wait * 1000);
      if (this.state.kind === "ok") return;
    }
    if (result.kind === "ok") {
      this.#okAt = new Date();
      this.state = {
        kind: "ok",
        data: { items: result.data.items, next: result.data.next_cursor },
      };
      return;
    }
    if (this.state.kind === "ok" && this.#okAt !== null && keepsData(result)) {
      const reason =
        result.kind === "problem"
          ? { kind: "problem" as const, problem: result.problem }
          : { kind: "unreachable" as const };
      this.state = { kind: "ok", data: this.state.data, stale: { asOf: this.#okAt, reason } };
      return;
    }
    this.state = toQueryState(result);
  }
}
