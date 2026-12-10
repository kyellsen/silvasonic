<script lang="ts">
// The station's shell (web_interface_shell.md): the frame every page of the
// Station app sits in. The wide shell has the header, the menu, the inspector
// and the player bar; below 768 px (1024 px on touch devices) every region has
// one counterpart: head, tab bar, bottom sheet, mini player. The page itself
// stays where it is when the shells change, and page, range and selection are
// kept. The root layout renders it only in front of a station (mode.svelte.ts).
import LoaderCircle from "@lucide/svelte/icons/loader-circle";
import X from "@lucide/svelte/icons/x";
import { onMount, type Snippet, untrack } from "svelte";
import { type AuthCheckFailure, auth } from "#lib/auth/session.svelte.ts";
import { Button } from "#lib/components/ui/button/index.ts";
import { setPageZone } from "#lib/components/zone.ts";
import { i18n, problemText } from "#lib/i18n/locale.svelte.ts";
import InspectorContent from "#lib/inspector/InspectorContent.svelte";
import { inspectorTitle } from "#lib/inspector/title.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import CommandPalette from "#lib/shell/CommandPalette.svelte";
import Header from "#lib/shell/Header.svelte";
import { rereadHeld } from "#lib/shell/held.ts";
import Menu from "#lib/shell/Menu.svelte";
import { entryOf } from "#lib/shell/nav.ts";
import { overlays } from "#lib/shell/overlays.svelte.ts";
import PhoneHead from "#lib/shell/PhoneHead.svelte";
import PlayerBar from "#lib/shell/PlayerBar.svelte";
import { panels } from "#lib/shell/panels.svelte.ts";
import RangePanel from "#lib/shell/RangePanel.svelte";
import Sheet from "#lib/shell/Sheet.svelte";
import { selection } from "#lib/shell/selection.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import TabBar from "#lib/shell/TabBar.svelte";
import { viewport } from "#lib/shell/viewport.svelte.ts";
import { afterNavigate, goto } from "$app/navigation";
import { page } from "$app/state";

let { children }: { children: Snippet } = $props();

let entry = $derived(entryOf(page.url.pathname));
let area = $derived(entry?.area ?? "silvasonic");
let title = $derived(entry ? `${entry.label()} · Silvasonic` : "Silvasonic");
let shellReady = $derived(!auth.setupRequired && (!auth.active || auth.status === "authenticated"));
let authCheckFailed = $derived(
  auth.active && (auth.status === "error" || auth.status === "disabled"),
);

function authErrorText(failure: AuthCheckFailure | null): string {
  if (failure?.kind === "unreachable") return m.state_unreachable();
  if (failure?.kind === "problem") return problemText(failure.problem);
  if (failure?.kind === "unavailable") return m.auth_check_unavailable();
  return m.auth_check_failed_text();
}

// Times below are told in the range's zone, the station's (range.svelte.ts).
setPageZone(() => range.zone);

onMount(() => {
  const clock = setInterval(() => range.tick(), 60_000);
  return () => clearInterval(clock);
});

// Gate station routes on setup and authentication before starting station reads.
$effect(() => {
  if (auth.setupRequired) {
    void goto("/setup", { replaceState: true });
    return;
  }
  if (!auth.active) return;
  if (auth.status === "unknown") {
    untrack(() => {
      void auth.check();
    });
    return;
  }
  if (auth.status === "unauthenticated") {
    const next = `${page.url.pathname}${page.url.search}`;
    const target = next && next !== "/" ? `/login?next=${encodeURIComponent(next)}` : "/login";
    void goto(target, { replaceState: true });
  }
});

$effect(() => {
  if (!shellReady) return;
  return untrack(() => station.start());
});

// Leaving the page clears the selection and closes the drawer (§3, §4); a
// new range on the same page keeps both.
afterNavigate(({ from, to }) => {
  // The router can report a navigation without an address (seen on a reload
  // in the dev server); that is no change of page.
  const before = from?.url?.pathname;
  if (before !== undefined && before !== to?.url?.pathname) {
    selection.clear();
    panels.closeDrawer();
    if (auth.expiredOnWrite) auth.expiredOnWrite = false;
  }
});

// A new language renders the shell and the page anew (the key below), and
// with them their requests; what stays across it is read again in it.
let shown = i18n.locale;
$effect(() => {
  if (i18n.locale === shown) return;
  shown = i18n.locale;
  void rereadHeld();
});

function onkeydown(event: KeyboardEvent): void {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    overlays.palette = !overlays.palette;
    return;
  }
  // `Esc` closes menus first (they take the key themselves), then clears the
  // selection (§9).
  if (event.key === "Escape" && !event.defaultPrevented && selection.current) {
    selection.clear();
  }
}
</script>

<svelte:head>
  <title>{title}</title>
</svelte:head>
<svelte:window {onkeydown} />

{#key i18n.locale}
  {#if !shellReady}
    {#if authCheckFailed}
      <main
        class="flex min-h-[60vh] flex-col items-center justify-center gap-4 px-4 text-center"
        data-testid="auth-error"
      >
        <div class="max-w-md space-y-2">
          <h1 class="text-lg font-semibold text-foreground">{m.auth_check_failed_title()}</h1>
          <p class="text-sm text-muted-foreground" role="alert">
            {authErrorText(auth.checkError)}
          </p>
        </div>
        <Button variant="outline" onclick={() => void auth.retry()} data-testid="auth-retry">
          {m.auth_check_retry()}
        </Button>
      </main>
    {:else}
      <main
        class="flex min-h-[60vh] items-center justify-center gap-3 text-sm text-muted-foreground"
        data-testid="auth-loading"
      >
        <LoaderCircle class="size-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />
        <p role="status">{m.state_loading()}</p>
      </main>
    {/if}
  {:else}
    <div
      class="flex h-dvh flex-col overflow-hidden"
    data-area={area}
    data-shell={viewport.wide ? "wide" : "phone"}
  >
    <a
      href="#main"
      class="sr-only focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-50 focus:rounded-md focus:bg-background focus:px-4 focus:py-3"
    >
      {m.shell_skip_to_content()}
    </a>
    {#if viewport.wide}<Header />{:else}<PhoneHead />{/if}
    <div class="relative flex min-h-0 flex-1">
      {#if viewport.wide}<Menu />{/if}
      <main id="main" class="min-w-0 flex-1 overflow-y-auto" tabindex="-1">
        <div
          class="mx-auto w-full max-w-[1280px] px-4 pt-4 pb-16 md:px-[22px] md:pt-5 xl:px-7 xl:pt-6"
        >
          {#if auth.logoutError}
            <div
              class="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-lg bg-danger-soft px-3.5 py-2.5 text-sm text-danger-text"
              role="alert"
              data-testid="logout-error"
            >
              <p>
                {m.auth_logout_failed()} {authErrorText(auth.logoutError)}
              </p>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onclick={() => auth.dismissLogoutError()}
                data-testid="logout-error-dismiss"
              >
                {m.action_close()}
              </Button>
            </div>
          {/if}
          {@render children()}
        </div>
      </main>
      {#if viewport.wide && panels.inspectorOpen}
        <aside
          id="inspector"
          aria-label={m.inspector_title()}
          class="flex shrink-0 flex-col overflow-y-auto border-l bg-card {viewport.roomy
            ? 'w-(--shell-inspector)'
            : 'absolute inset-y-0 right-0 z-10 w-[min(380px,94vw)] shadow-lg'}"
          data-mode={viewport.roomy ? "column" : "drawer"}
          data-testid="inspector"
        >
          <div class="flex items-center gap-2 px-4 pt-4">
            <div class="mr-auto min-w-0">
              <p class="truncate text-xs text-muted-foreground">{entry?.label() ?? ""}</p>
              <h2 class="text-lg font-semibold">{inspectorTitle(selection.current)}</h2>
            </div>
            {#if selection.current}
              <Button
                variant="ghost"
                size="icon"
                aria-label={m.inspector_clear()}
                onclick={() => selection.clear()}
              >
                <X aria-hidden="true" />
              </Button>
            {/if}
          </div>
          <div class="px-4 pt-3 pb-6">
            <InspectorContent />
          </div>
        </aside>
      {/if}
    </div>
    <PlayerBar />
    {#if !viewport.wide}<TabBar />{/if}
  </div>

  {#if !viewport.wide}
    <Sheet
      bind:open={
        () => selection.current !== null,
        (open) => {
          if (!open) selection.clear();
        }
      }
      title={inspectorTitle(selection.current)}
      testid="inspector-sheet"
    >
      <InspectorContent />
    </Sheet>
    <Sheet bind:open={overlays.range} title={m.range_title()} testid="range-sheet">
      <RangePanel ondone={() => (overlays.range = false)} />
    </Sheet>
  {/if}
  <CommandPalette />
  {/if}
{/key}
