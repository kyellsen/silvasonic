<script lang="ts">
// Settings › Network (ADR-0048): how the station is connected, the last
// trial of a network, the Wi-Fi radio and its country, and the known networks
// in the order the station tries them. NetworkManager on the station is the
// only record; the page shows what `GET /network` and the list answer and
// reads them again after every change.
//
// Changes go only while the station takes them (`writes_enabled` of
// `GET /info`); else a sentence says why the buttons are missing. Whatever
// switches the station to another network asks first, and so does whatever
// would cut its last uplink (`409 last_uplink`, then `?confirm=true`). While
// a trial runs, the page asks for its outcome every few seconds; a browser
// on the old Wi-Fi loses the page meanwhile and finds the outcome under
// "Last trial" once it is back. Without the station's network helper every
// read answers `503 network_unavailable`: the page says the feature is not
// on this station yet.
import ArrowDown from "@lucide/svelte/icons/arrow-down";
import ArrowLeft from "@lucide/svelte/icons/arrow-left";
import ArrowUp from "@lucide/svelte/icons/arrow-up";
import Lock from "@lucide/svelte/icons/lock";
import LockOpen from "@lucide/svelte/icons/lock-open";
import TriangleAlert from "@lucide/svelte/icons/triangle-exclamation-point";
import Wifi from "@lucide/svelte/icons/wifi";
import { Switch } from "bits-ui";
import { onMount } from "svelte";
import {
  type ApiResult,
  api,
  call,
  isSessionEnded,
  isTransient,
  type Schemas,
} from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import { Query } from "#lib/api/query.svelte.ts";
import SessionExpiredNotice from "#lib/auth/SessionExpiredNotice.svelte";
import { auth } from "#lib/auth/session.svelte.ts";
import ConfirmDialog, { type Question } from "#lib/components/ConfirmDialog.svelte";
import EmptyState from "#lib/components/EmptyState.svelte";
import Facts from "#lib/components/Facts.svelte";
import PageHead from "#lib/components/PageHead.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import { formatPercent } from "#lib/format/number.ts";
import { formatDateTime } from "#lib/format/time.ts";
import { i18n, problemText } from "#lib/i18n/locale.svelte.ts";
import {
  type Countries,
  countryName,
  countryOptions,
  countryProposal,
  loadCountries,
} from "#lib/network/country.ts";
import {
  bandLabel,
  formatRate,
  joinable,
  reasonLabel,
  securityLabel,
  uplinkLabel,
} from "#lib/network/labels.ts";
import NetworkForm, {
  type Refusal,
  type Target,
  type Values,
} from "#lib/network/NetworkForm.svelte";
import { clampPriority, prioritiesFor } from "#lib/network/priority.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { REFRESH_MS, station } from "#lib/shell/station.svelte.ts";

type Known = Schemas["KnownWifiNetwork"];

/** How often the page asks for a running trial's outcome. */
const TRIAL_MS = 3000;

// While a trial runs, a read without an answer is given up by the next tick,
// so a browser that lost the station keeps asking every few seconds.
const status = new Query<Schemas["NetworkStatus"]>({
  within: (): number => (trialRunning ? TRIAL_MS : REFRESH_MS),
});
const known = new Query<Schemas["KnownWifiNetworkPage"]>({ within: REFRESH_MS });
const scan = new Query<Schemas["VisibleWifiNetworkPage"]>();

/** Whether the station takes changes; until `GET /info` says so, it does not. */
let writable = $derived(auth.can("admin"));
/** The station's time zone, from which the country is proposed; never the browser's. */
let zone = $derived(station.identity.data?.timezone ?? null);

let countries = $state<Countries | null>(null);
let scanned = $state(false);
let busy = $state(false);
/** What the last change of the radio came to where it did not go through. */
let radioNotice = $state<string | null>(null);
let radioSessionExpired = $state(false);
/** What the last change of a network came to where it did not go through. */
let networksNotice = $state<string | null>(null);
let networksSessionExpired = $state(false);
let question = $state<Question | null>(null);
let form = $state<Target | null>(null);
/** Turned when a change of the radio did not go through, so its controls show the station's state again. */
let radioKey = $state(0);

/** The station has no network helper: nothing under /network answers. */
function missing(problem: Problem): boolean {
  return problem.code === "network_unavailable";
}

let absent = $derived(
  (status.state.kind === "problem" && missing(status.state.problem)) ||
    (known.state.kind === "problem" && missing(known.state.problem)),
);
let trialRunning: boolean = $derived(status.data?.last_trial?.outcome === "running");
let options = $derived(countries ? countryOptions(countries, i18n.locale) : []);
let country = $derived(status.data?.wifi.country ?? null);
let proposal = $derived(countries ? countryProposal(countries, zone, country) : null);

function readStatus(how: "anew" | "again" = "anew"): void {
  const request = (signal: AbortSignal) => call(api.GET("/network", { signal }));
  void (how === "anew" ? status.load(request) : status.refresh(request));
}

function readKnown(how: "anew" | "again" = "anew"): void {
  const request = (signal: AbortSignal) => call(api.GET("/network/wifi/networks", { signal }));
  void (how === "anew" ? known.load(request) : known.refresh(request));
}

function readScan(): void {
  scanned = true;
  void scan.load((signal) => call(api.GET("/network/wifi/scan", { signal })));
}

onMount(() => {
  readStatus();
  readKnown();
  // Without the table (offline, or a chunk gone after an update) the country shows by name only.
  loadCountries()
    .then((loaded) => (countries = loaded))
    .catch(() => {});
  const timer = setInterval(() => {
    if (document.visibilityState !== "visible") return;
    readStatus("again");
    readKnown("again");
  }, REFRESH_MS);
  return () => {
    clearInterval(timer);
    status.abort();
    known.abort();
    scan.abort();
  };
});

// While a trial runs, its outcome is asked for every few seconds; once it is
// in, the list is read again, for a new password gives the network a new id.
let wasRunning = false;
$effect(() => {
  const running = trialRunning;
  if (wasRunning && !running) readKnown();
  wasRunning = running;
  if (!running) return;
  const timer = setInterval(() => {
    if (document.visibilityState === "visible") readStatus("again");
  }, TRIAL_MS);
  return () => clearInterval(timer);
});

/**
 * Sorts a refused change: the text for a person, after reading again what
 * the refusal says has changed. `last_uplink` is handled by the caller.
 */
function refusal(result: Exclude<ApiResult<unknown>, { kind: "ok" }>): string {
  if (result.kind === "unreachable") return m.state_unreachable();
  const { problem } = result;
  // A station that stopped taking changes says so in `GET /info` too.
  if (problem.code === "writes_disabled") void station.info.load(() => call(api.GET("/info")));
  if (problem.code === "conflict") return m.network_conflict();
  // The text of a refusal, never its detail: nothing a person typed comes back.
  return problemText(problem);
}

/**
 * A refused change of the form: calm where it passes or is no fault of the
 * values (a trial running, which also refuses adding; no answer; no changes
 * taken), else a refusal of the values.
 */
function formRefusal(result: Exclude<ApiResult<unknown>, { kind: "ok" }>): Refusal {
  if (result.kind === "problem" && isSessionEnded(result.problem)) {
    return { text: m.auth_write_session_expired(), calm: false, sessionExpired: true };
  }
  const calm =
    result.kind === "unreachable" ||
    ["conflict", "writes_disabled"].includes(result.problem.code) ||
    isTransient(result.problem);
  return { text: refusal(result), calm };
}

function cutsUplink(result: ApiResult<unknown>): boolean {
  return result.kind === "problem" && result.problem.code === "last_uplink";
}

async function setRadio(body: Schemas["WifiUpdate"], confirm = false): Promise<void> {
  if (busy) return;
  busy = true;
  radioNotice = null;
  radioSessionExpired = false;
  const result = await call(
    api.PATCH("/network/wifi", {
      params: { query: confirm ? { confirm: true } : {} },
      body,
      headers: { "Content-Type": "application/merge-patch+json" },
    }),
  );
  busy = false;
  if (result.kind === "ok") {
    readStatus();
  } else if (result.kind === "problem" && isSessionEnded(result.problem)) {
    radioSessionExpired = true;
    radioKey++;
  } else if (cutsUplink(result) && !confirm) {
    question = {
      title: m.network_cut_title(),
      text: [m.network_cut_radio(), m.network_cut_text()],
      action: m.network_cut_radio_action(),
      destructive: true,
      run: () => setRadio(body, true),
      cancel: () => radioKey++,
    };
  } else {
    // The switch and the select show the station's state again, not the refused choice.
    radioNotice = refusal(result);
    radioKey++;
    readStatus();
  }
}

/** Whether a known network carries the station's uplink now: the switch the contract answers with a trial. */
function carries(network: Known): boolean {
  const data = status.data;
  return data?.uplink?.type === "wifi" && data.wifi.link?.network_id === network.id;
}

async function save(target: Target, values: Values): Promise<Refusal | null> {
  if (target.kind === "add") {
    const result = await call(
      api.POST("/network/wifi/networks", {
        body: {
          ssid: values.ssid,
          password: values.password ?? null,
          hidden: values.hidden,
          // Added last: the new network comes after the ones the station knows.
          priority: clampPriority(lowest() - 1),
        },
      }),
    );
    if (result.kind !== "ok") return formRefusal(result);
    readKnown();
    return null;
  }
  const { network } = target;
  const body: Schemas["KnownWifiNetworkUpdate"] = { hidden: values.hidden };
  if (values.password !== undefined) body.password = values.password;
  const result = await call(
    api.PATCH("/network/wifi/networks/{network_id}", {
      params: { path: { network_id: network.id } },
      body,
      headers: { "Content-Type": "application/merge-patch+json" },
    }),
  );
  if (result.kind !== "ok") return formRefusal(result);
  // `202`: a new password for the network that carries the uplink, being tried.
  readStatus();
  readKnown();
  return null;
}

/** The lowest priority of the known networks, 1 without any (a first network gets 0). */
function lowest(): number {
  const items = known.data?.items ?? [];
  return items.length === 0 ? 1 : Math.min(...items.map((item) => item.priority));
}

function askConnect(network: Known): void {
  question = {
    title: m.network_switch_title(),
    text: [
      m.network_switch_to({ ssid: network.ssid }),
      m.network_switch_text(),
      m.network_switch_outcome(),
    ],
    action: m.network_switch_action(),
    run: () => connect(network),
  };
}

async function connect(network: Known): Promise<void> {
  networksNotice = null;
  networksSessionExpired = false;
  const result = await call(
    api.POST("/network/wifi/networks/{network_id}/connect", {
      params: { path: { network_id: network.id } },
    }),
  );
  if (result.kind === "problem" && isSessionEnded(result.problem)) {
    networksSessionExpired = true;
    return;
  }
  if (result.kind !== "ok") networksNotice = refusal(result);
  readStatus();
}

function askRemove(network: Known): void {
  question = {
    title: m.network_remove_title({ ssid: network.ssid }),
    text: [m.network_remove_text()],
    action: m.network_remove_action(),
    destructive: true,
    run: () => remove(network),
  };
}

async function remove(network: Known, confirm = false): Promise<void> {
  networksNotice = null;
  networksSessionExpired = false;
  const result = await call(
    api.DELETE("/network/wifi/networks/{network_id}", {
      params: { path: { network_id: network.id }, query: confirm ? { confirm: true } : {} },
    }),
  );
  if (result.kind === "problem" && isSessionEnded(result.problem)) {
    networksSessionExpired = true;
    return;
  }
  if (cutsUplink(result) && !confirm) {
    question = {
      title: m.network_cut_title(),
      text: [m.network_cut_remove({ ssid: network.ssid }), m.network_cut_text()],
      action: m.network_cut_remove_action(),
      destructive: true,
      run: () => remove(network, true),
    };
    return;
  }
  if (result.kind !== "ok") networksNotice = refusal(result);
  readKnown();
  readStatus();
}

/**
 * Moves a network one place up or down. Neighbours of different priority
 * swap theirs: two changes. Where priorities tie, the list is counted anew
 * (`prioritiesFor`). Whatever the answers, the list is read again rather
 * than reckoned on here.
 */
async function move(items: Known[], index: number, by: -1 | 1): Promise<void> {
  const network = items[index];
  const neighbour = items[index + by];
  if (!network || !neighbour || busy || trialRunning) return;
  busy = true;
  networksNotice = null;
  networksSessionExpired = false;
  const order = [...items];
  order[index] = neighbour;
  order[index + by] = network;
  const changes: [Known, number][] =
    network.priority !== neighbour.priority
      ? [
          [network, neighbour.priority],
          [neighbour, network.priority],
        ]
      : prioritiesFor(order)
          .map((priority, at): [Known, number] => [order[at] as Known, priority])
          .filter(([item, priority]) => item.priority !== priority);
  let expired = false;
  for (const [item, priority] of changes) {
    const result = await call(
      api.PATCH("/network/wifi/networks/{network_id}", {
        params: { path: { network_id: item.id } },
        body: { priority },
        headers: { "Content-Type": "application/merge-patch+json" },
      }),
    );
    if (result.kind !== "ok") {
      if (result.kind === "problem" && isSessionEnded(result.problem)) {
        networksSessionExpired = true;
        expired = true;
      } else {
        networksNotice = refusal(result);
      }
      break;
    }
  }
  busy = false;
  if (!expired) readKnown();
}

function since(value: string | null): string | null {
  return value === null ? null : formatDateTime(new Date(value), i18n.locale, range.zone);
}

function trialText(trial: Schemas["WifiTrial"]): string {
  const at = since(trial.finished_at ?? trial.started_at) ?? "";
  if (trial.outcome === "running") {
    return m.network_trial_running({ ssid: trial.ssid, time: since(trial.started_at) ?? "" });
  }
  if (trial.outcome === "connected")
    return m.network_trial_connected({ ssid: trial.ssid, time: at });
  if (trial.outcome === "rolled_back")
    return m.network_trial_rolled_back({ ssid: trial.ssid, time: at });
  return m.network_trial_other({ ssid: trial.ssid, time: at });
}

const ICON_BUTTON = buttonVariants({ variant: "ghost", size: "icon" });
const SMALL_BUTTON = buttonVariants({ variant: "outline" });
</script>

<PageHead title={m.network_title()}>
  <a href={range.href("/settings")} class="inline-flex min-h-11 items-center gap-1 text-base text-muted-foreground hover:text-foreground">
    <ArrowLeft class="size-4" aria-hidden="true" />{m.nav_settings()}
  </a>
</PageHead>

{#if absent}
  <div class="max-w-3xl" data-testid="network-absent">
    <EmptyState kind="unavailable" icon={Wifi} title={m.network_absent_title()} text={m.network_absent_text()} />
  </div>
{:else}
  <div class="grid max-w-3xl gap-3.5">
    {#if station.info.data && !writable}
      <p class="text-sm text-muted-foreground" data-testid="network-read-only">{m.network_read_only()}</p>
    {/if}

    <Panel title={m.network_connection()} follows="now">
      <QueryView state={status.state} lines={4}>
        {#snippet children(data)}
          <div class="space-y-4" data-testid="network-connection">
            {#if data.uplink}
              <Facts
                rows={[
                  { term: m.network_uplink(), value: uplinkLabel(data.uplink.type) },
                  { term: m.network_since(), value: since(data.uplink.connected_at) },
                  { term: m.network_address(), value: data.uplink.ipv4_address },
                  {
                    term: m.network_metered(),
                    value: data.uplink.metered ? m.network_metered_yes() : m.network_metered_no(),
                  },
                ]}
              />
            {:else}
              <p class="text-base" data-testid="network-no-uplink">{m.network_no_uplink()}</p>
            {/if}
            <section data-testid="network-link">
              <h3 class="mb-1 text-sm font-medium">{m.network_wifi_link()}</h3>
              {#if data.wifi.link}
                {@const link = data.wifi.link}
                {#if link.signal_percent !== null}
                  <div class="mt-2 flex items-center gap-3">
                    <div
                      class="relative h-2 flex-1 rounded-full bg-muted"
                      role="meter"
                      aria-label={m.network_signal()}
                      aria-valuemin={0}
                      aria-valuemax={100}
                      aria-valuenow={Math.round(link.signal_percent)}
                    >
                      <div class="h-full rounded-full bg-primary" style:width="{Math.min(100, link.signal_percent)}%"></div>
                    </div>
                    <span class="num text-sm">{formatPercent(link.signal_percent, i18n.locale)}</span>
                  </div>
                {/if}
                <Facts
                  rows={[
                    { term: m.network_ssid(), value: link.ssid },
                    { term: m.network_band(), value: link.band === null ? null : bandLabel(link.band) },
                    {
                      term: m.network_rate_term(),
                      value:
                        link.link_rate_bits_per_s === null
                          ? null
                          : formatRate(link.link_rate_bits_per_s, i18n.locale),
                    },
                    { term: m.network_since(), value: since(link.connected_at) },
                  ]}
                />
              {:else}
                <p class="text-sm text-muted-foreground">
                  {data.wifi.enabled ? m.network_no_link() : m.network_radio_off()}
                </p>
              {/if}
            </section>
            <section data-testid="network-trial">
              <h3 class="mb-1 text-sm font-medium">{m.network_last_trial()}</h3>
              {#if data.last_trial}
                {@const trial = data.last_trial}
                <p class="text-base" role="status">{trialText(trial)}</p>
                {#if trial.outcome === "rolled_back" && reasonLabel(trial.reason)}
                  <p class="text-sm text-muted-foreground">{reasonLabel(trial.reason)}</p>
                {/if}
              {:else}
                <p class="text-sm text-muted-foreground">{m.network_no_trial()}</p>
              {/if}
            </section>
          </div>
        {/snippet}
      </QueryView>
    </Panel>

    <Panel title={m.network_radio()} follows="now">
      <QueryView state={status.state} lines={3}>
        {#snippet children(data)}
          <div class="space-y-4" data-testid="network-radio">
            <div class="flex min-h-11 items-center justify-between gap-3">
              <span class="text-base" id="network-radio-switch">{m.network_radio_switch()}</span>
              {#if writable}
                {#key radioKey}
                <Switch.Root
                  bind:checked={() => data.wifi.enabled, (next) => void setRadio({ enabled: next })}
                  disabled={busy}
                  aria-labelledby="network-radio-switch"
                  data-testid="network-radio-switch"
                  class="inline-flex h-6 w-11 shrink-0 items-center rounded-full border-2 border-transparent bg-input transition-colors focus-visible:ring-[3px] focus-visible:ring-ring/50 focus-visible:outline-none disabled:opacity-50 data-[state=checked]:bg-primary"
                >
                  <Switch.Thumb
                    class="pointer-events-none block size-5 rounded-full bg-background shadow transition-transform data-[state=checked]:translate-x-5"
                  />
                </Switch.Root>
                {/key}
              {:else}
                <span class="text-base font-medium">
                  {data.wifi.enabled ? m.network_radio_on() : m.network_radio_off_short()}
                </span>
              {/if}
            </div>

            {#if writable && options.length > 0}
              {#key radioKey}
              <label class="block text-sm">
                <span class="text-muted-foreground">{m.network_country()}</span>
                <select
                  class="mt-1 block h-11 w-full min-w-0 rounded-md border border-input bg-background px-3 text-base"
                  value={country ?? ""}
                  disabled={busy}
                  onchange={(event) => void setRadio({ country: event.currentTarget.value })}
                  data-testid="network-country"
                >
                  {#if country === null}<option value="" disabled>{m.network_country_choose()}</option>{/if}
                  {#each options as option (option.value)}
                    <option value={option.value}>{option.label}</option>
                  {/each}
                </select>
              </label>
              {/key}
            {:else}
              <Facts
                rows={[
                  {
                    term: m.network_country(),
                    value: country === null ? m.network_country_unset() : countryName(country, i18n.locale),
                  },
                ]}
              />
            {/if}

            {#if country === null}
              <div class="flex items-start gap-3 rounded-lg bg-warning-soft px-3 py-2 text-sm" data-testid="network-country-missing">
                <TriangleAlert class="mt-0.5 size-4 shrink-0 text-warning-text" aria-hidden="true" />
                <p>{m.network_country_missing()}</p>
              </div>
            {/if}
            {#if proposal !== null && zone !== null}
              <div class="flex flex-wrap items-center gap-3 text-sm" data-testid="network-country-proposal">
                <p class="min-w-0 flex-1">
                  {m.network_country_proposal({ zone, country: countryName(proposal, i18n.locale) })}
                </p>
                {#if writable}
                  <button type="button" class={SMALL_BUTTON} disabled={busy} onclick={() => void setRadio({ country: proposal })}>
                    {m.network_country_take({ country: countryName(proposal, i18n.locale) })}
                  </button>
                {/if}
              </div>
            {/if}

            <Facts
              rows={[
                {
                  term: m.network_access_point(),
                  value: data.wifi.access_point_open ? m.network_access_point_open() : m.network_access_point_closed(),
                },
              ]}
            />
            {#if radioSessionExpired}
              <SessionExpiredNotice />
            {:else if radioNotice}
              <p class="text-sm text-muted-foreground" role="status" data-testid="network-radio-notice">{radioNotice}</p>
            {/if}
          </div>
        {/snippet}
      </QueryView>
    </Panel>

    <Panel title={m.network_known()} follows="now">
      <QueryView state={known.state} lines={3}>
        {#snippet children(page)}
          <p class="mb-3 text-sm text-muted-foreground">{m.network_known_order()}</p>
          {#if page.items.length === 0}
            <p class="text-base" data-testid="network-known-none">{m.network_known_none()}</p>
          {:else}
            <ol class="divide-y" data-testid="network-known">
              {#each page.items as network, index (network.id)}
                <li class="py-3" data-testid="known-network" data-ssid={network.ssid}>
                  <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
                    <span class="flex min-w-0 items-center gap-2 text-base font-medium">
                      {#if network.has_password}
                        <Lock class="size-4 shrink-0 text-muted-foreground" aria-label={m.network_has_password()} />
                      {:else}
                        <LockOpen class="size-4 shrink-0 text-muted-foreground" aria-label={m.network_no_password()} />
                      {/if}
                      <span class="truncate">{network.ssid}</span>
                    </span>
                    {#if network.active}
                      <span class="rounded-full bg-success-soft px-2 py-0.5 text-xs text-success-text" data-testid="known-active">
                        {m.network_active()}
                      </span>
                    {/if}
                    {#if network.hidden}
                      <span class="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">{m.network_hidden()}</span>
                    {/if}
                  </div>
                  {#if writable}
                    <div class="mt-2 flex flex-wrap items-center gap-2">
                      <button
                        type="button"
                        class={ICON_BUTTON}
                        disabled={busy || trialRunning || index === 0}
                        aria-label={m.network_move_up({ ssid: network.ssid })}
                        onclick={() => void move(page.items, index, -1)}
                        data-testid="known-up"
                      >
                        <ArrowUp aria-hidden="true" />
                      </button>
                      <button
                        type="button"
                        class={ICON_BUTTON}
                        disabled={busy || trialRunning || index === page.items.length - 1}
                        aria-label={m.network_move_down({ ssid: network.ssid })}
                        onclick={() => void move(page.items, index, 1)}
                        data-testid="known-down"
                      >
                        <ArrowDown aria-hidden="true" />
                      </button>
                      {#if !network.active}
                        <button
                          type="button"
                          class={SMALL_BUTTON}
                          disabled={trialRunning}
                          onclick={() => askConnect(network)}
                          data-testid="known-connect"
                        >
                          {m.network_connect()}
                        </button>
                      {/if}
                      <button
                        type="button"
                        class={SMALL_BUTTON}
                        disabled={trialRunning}
                        onclick={() => (form = { kind: "change", network })}
                        data-testid="known-change"
                      >
                        {m.network_change()}
                      </button>
                      <button
                        type="button"
                        class={buttonVariants({ variant: "destructive" })}
                        disabled={trialRunning}
                        onclick={() => askRemove(network)}
                        data-testid="known-remove"
                      >
                        {m.network_remove()}
                      </button>
                    </div>
                  {/if}
                </li>
              {/each}
            </ol>
          {/if}
          {#if writable && trialRunning}
            <p class="mt-2 text-sm text-muted-foreground" data-testid="network-trial-wait">{m.network_trial_wait()}</p>
          {/if}
          {#if networksSessionExpired}
            <div class="mt-2"><SessionExpiredNotice /></div>
          {:else if networksNotice}
            <p class="mt-2 text-sm text-muted-foreground" role="status" data-testid="network-notice">{networksNotice}</p>
          {/if}
          <div class="mt-4 flex flex-wrap gap-2">
            {#if writable}
              <button
                type="button"
                class={buttonVariants({ variant: "default" })}
                disabled={trialRunning}
                onclick={() => (form = { kind: "add", ssid: "" })}
                data-testid="network-add"
              >
                {m.network_add()}
              </button>
            {/if}
            <button type="button" class={SMALL_BUTTON} onclick={readScan} data-testid="network-scan">
              {scanned ? m.network_scan_again() : m.network_scan()}
            </button>
          </div>
        {/snippet}
      </QueryView>
    </Panel>

    {#if scanned}
      <Panel title={m.network_visible()} follows="now">
        <QueryView state={scan.state} lines={3}>
          {#snippet children(page)}
            {#if page.items.length === 0}
              <p class="text-base" data-testid="network-visible-none">{m.network_visible_none()}</p>
            {:else}
              <ul class="divide-y" data-testid="network-visible">
                {#each page.items as visible, index (`${visible.ssid}-${visible.band}-${index}`)}
                  <li class="flex flex-wrap items-center gap-x-3 gap-y-1 py-3" data-testid="visible-network" data-ssid={visible.ssid}>
                    <span class="min-w-0 flex-1">
                      <span class="block truncate text-base font-medium">{visible.ssid}</span>
                      <span class="num block text-sm text-muted-foreground">
                        {formatPercent(visible.signal_percent, i18n.locale)} · {bandLabel(visible.band)} · {securityLabel(visible.security)}
                      </span>
                    </span>
                    {#if visible.known}
                      <span class="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">{m.network_visible_known()}</span>
                    {:else if !joinable(visible.security)}
                      <span class="text-sm text-muted-foreground" data-testid="visible-unsupported">{m.network_unsupported()}</span>
                    {:else if writable && known.state.kind === "ok"}
                      <!-- Only with the list in hand: a new network goes after the known ones. -->
                      <button
                        type="button"
                        class={SMALL_BUTTON}
                        disabled={trialRunning}
                        onclick={() => (form = { kind: "add", ssid: visible.ssid })}
                        data-testid="visible-add"
                      >
                        {m.network_add_this()}
                      </button>
                    {/if}
                  </li>
                {/each}
              </ul>
            {/if}
          {/snippet}
        </QueryView>
      </Panel>
    {/if}
  </div>
{/if}

<NetworkForm bind:target={form} onsubmit={save} {carries} />
<ConfirmDialog bind:question />
