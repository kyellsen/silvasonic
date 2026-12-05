<script lang="ts">
// Active alerts in the header (web_interface_shell.md §2), with a count. An
// alert carries a code and parameters; the wording is the app's (labels.ts,
// alerts.ts), and an alert leads to the page of its cause. A code the app
// does not know is shown as it came. While the station does not offer the
// operation there is no bell: a bell that can never ring would promise a
// warning that cannot come.
import Bell from "@lucide/svelte/icons/bell";
import { Popover } from "bits-ui";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import QueryView from "#lib/components/QueryView.svelte";
import StateDot from "#lib/components/StateDot.svelte";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import { formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { alertTitle } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { alertDetail, alertPath } from "./alerts.ts";
import { station } from "./station.svelte.ts";

let { variant = "ghost" }: { variant?: "ghost" } = $props();

const alerts = new Query<Schemas["AlertPage"]>();
let open = $state(false);
let asked = false;

function load(): void {
  if (alerts.state.kind === "unavailable") return;
  void alerts.load(() => call(api.GET("/alerts", { params: { query: { state: ["active"] } } })));
}

$effect(() => {
  if (!asked) {
    asked = true;
    load();
  }
});

let count = $derived(alerts.data?.items.length ?? 0);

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
    if (now) load();
  }}
>
  <Popover.Trigger
    class={buttonVariants({ variant, size: "icon", class: "relative" })}
    aria-label={count > 0
      ? m.notifications_label_count({ count: String(count) })
      : m.notifications_label()}
  >
    <Bell aria-hidden="true" />
    {#if count > 0}
      <span
        class="num absolute top-1.5 right-1.5 min-w-4 rounded-full bg-warning px-1 text-center text-[0.65rem] leading-4 font-semibold text-warning-foreground"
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
      <QueryView state={alerts.state}>
        {#snippet children(page)}
          {#if page.items.length === 0}
            <p class="text-sm text-muted-foreground">{m.notifications_none()}</p>
          {:else}
            <ul class="-mx-2 text-sm" data-testid="alerts">
              {#each page.items as alert (alert.id)}
                {@const path = alertPath(alert.code)}
                {@const detail = alertDetail(alert, (id) => station.microphoneName(id), i18n.locale)}
                {#snippet body()}
                  <StateDot
                    tone={alert.severity === "critical" ? "danger" : "warning"}
                    class="mt-1.5"
                  />
                  <span class="min-w-0">
                    <span class="block font-medium">{alertTitle(alert.code)}</span>
                    <span class="block text-xs text-muted-foreground">
                      {#if detail}{detail}{" · "}{/if}{formatRelative(
                        new Date(alert.raised_at),
                        range.now,
                        i18n.locale,
                      )}
                    </span>
                  </span>
                {/snippet}
                <li>
                  {#if path}
                    <a
                      href={range.href(path)}
                      class="flex min-h-11 items-start gap-2.5 rounded-md px-2 py-1.5 hover:bg-muted"
                      onclick={() => (open = false)}
                    >
                      {@render body()}
                    </a>
                  {:else}
                    <div class="flex min-h-11 items-start gap-2.5 px-2 py-1.5">{@render body()}</div>
                  {/if}
                </li>
              {/each}
            </ul>
          {/if}
        {/snippet}
      </QueryView>
    </Popover.Content>
  </Popover.Portal>
</Popover.Root>
{/if}
