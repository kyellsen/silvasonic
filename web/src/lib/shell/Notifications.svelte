<script lang="ts">
// Active alerts in the header (web_interface_shell.md §2), with a count. An
// alert carries a code and parameters; the wording is the app's (labels.ts,
// alerts.ts), and an alert leads to the page of its cause. A code the app
// does not know is shown as it came. The bell badge always reflects all open
// active alerts; inside the popover the list can be narrowed by `min_severity`.
// While the station does not offer the operation there is no bell: a bell that
// can never ring would promise a warning that cannot come.
import Bell from "@lucide/svelte/icons/bell";
import { Popover } from "bits-ui";
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import QueryView from "#lib/components/QueryView.svelte";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import { highestAlertSeverity, subscribeOverviewRecovered } from "#lib/overview/alerts.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import AlertList from "./AlertList.svelte";
import { ALERT_SEVERITY_FILTERS, type AlertSeverityFilter, minSeverityParam } from "./alerts.ts";
import { REFRESH_MS, station } from "./station.svelte.ts";
import { stationAlertHref } from "./station-alerts.ts";

let { variant = "ghost" }: { variant?: "ghost" } = $props();

const SEVERITY_LABELS: Record<AlertSeverityFilter, () => string> = {
  all: () => m.notifications_severity_all(),
  warning: () => m.notifications_severity_warning(),
  critical: () => m.notifications_severity_critical(),
};

const alerts = new Query<Schemas["AlertPage"]>({ within: REFRESH_MS });
const filtered = new Query<Schemas["AlertPage"]>({ within: REFRESH_MS });
let open = $state(false);
let minSeverity = $state<AlertSeverityFilter>("all");

function refresh(): void {
  if (alerts.state.kind === "unavailable") return;
  void alerts.refresh((signal) =>
    call(api.GET("/alerts", { params: { query: { state: ["active"] } }, signal })),
  );
  const severity = minSeverityParam(minSeverity);
  if (open && severity !== undefined) {
    void filtered.refresh((signal) =>
      call(
        api.GET("/alerts", {
          params: { query: { state: ["active"], min_severity: severity } },
          signal,
        }),
      ),
    );
  }
}

function chooseSeverity(next: AlertSeverityFilter): void {
  minSeverity = next;
  const severity = minSeverityParam(next);
  if (severity === undefined) {
    filtered.abort();
    return;
  }
  void filtered.load((signal) =>
    call(
      api.GET("/alerts", {
        params: { query: { state: ["active"], min_severity: severity } },
        signal,
      }),
    ),
  );
}

$effect(() => {
  untrack(() => refresh());
  const timer = setInterval(() => {
    if (document.visibilityState === "visible") refresh();
  }, REFRESH_MS);
  const stopRecovery = subscribeOverviewRecovered(() => {
    refresh();
  });
  return () => {
    clearInterval(timer);
    stopRecovery();
    alerts.abort();
    filtered.abort();
  };
});

const BADGE_STYLE: Record<"critical" | "warning" | "info", string> = {
  critical: "bg-destructive text-(--arbo-danger-ink)",
  warning: "bg-warning text-warning-foreground",
  info: "bg-muted text-foreground ring-1 ring-foreground/20",
};

let count = $derived(alerts.data?.items.length ?? 0);
let badgeSeverity = $derived(highestAlertSeverity(alerts.data?.items ?? []));
let displayed = $derived(minSeverity === "all" ? alerts.state : filtered.state);

// Shown from the first answer on, and kept while a later read is under way.
let shown = $state(false);
$effect(() => {
  const kind = alerts.state.kind;
  if (kind === "unavailable") shown = false;
  else if (kind !== "loading") shown = true;
});
</script>

{#if shown}
<Popover.Root
  bind:open
  onOpenChange={(now) => {
    if (now) refresh();
  }}
>
  <Popover.Trigger
    class={buttonVariants({ variant, size: "icon", class: "relative" })}
    aria-label={count > 0
      ? m.notifications_label_count({ count: String(count) })
      : m.notifications_label()}
  >
    <Bell aria-hidden="true" />
    {#if count > 0 && badgeSeverity}
      <span
        class="num absolute top-1.5 right-1.5 min-w-4 rounded-full px-1 text-center text-[0.65rem] leading-4 font-semibold {BADGE_STYLE[
          badgeSeverity
        ]}"
        data-testid="notifications-badge"
        data-severity={badgeSeverity}
      >
        {count}
      </span>
    {/if}
  </Popover.Trigger>
  <Popover.Portal>
    <Popover.Content
      align="end"
      sideOffset={6}
      class="z-50 w-80 max-w-[calc(100vw-2rem)] rounded-lg bg-popover p-3 text-popover-foreground shadow-md ring-1 ring-foreground/10"
    >
      <h2 class="mb-2 text-base font-semibold">{m.notifications_title()}</h2>
      <fieldset class="mb-2">
        <legend class="sr-only">{m.notifications_severity_label()}</legend>
        <div class="flex gap-1 rounded-lg bg-muted p-1" data-testid="notifications-severity">
          {#each ALERT_SEVERITY_FILTERS as option (option)}
            <label
              class="flex min-h-11 flex-1 cursor-pointer items-center justify-center rounded-md px-2 text-xs whitespace-nowrap text-muted-foreground has-checked:bg-card has-checked:font-medium has-checked:text-foreground has-checked:shadow-sm has-focus-visible:outline-(length:--arbo-focus-width) has-focus-visible:outline-ring"
            >
              <input
                type="radio"
                name="notifications-severity"
                class="sr-only"
                value={option}
                checked={minSeverity === option}
                onchange={() => chooseSeverity(option)}
              />
              {SEVERITY_LABELS[option]()}
            </label>
          {/each}
        </div>
      </fieldset>
      <QueryView state={displayed}>
        {#snippet children(page)}
          {#if page.items.length === 0}
            <p class="text-sm text-muted-foreground" data-testid="notifications-empty">
              {minSeverity === "all" ? m.notifications_none() : m.notifications_none_filtered()}
            </p>
          {:else}
            <AlertList
              alerts={page.items}
              now={range.now}
              microphoneName={(id) => station.microphoneName(id)}
              href={stationAlertHref}
              onfollow={() => (open = false)}
            />
          {/if}
        {/snippet}
      </QueryView>
    </Popover.Content>
  </Popover.Portal>
</Popover.Root>
{/if}
