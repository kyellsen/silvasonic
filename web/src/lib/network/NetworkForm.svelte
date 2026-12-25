<script lang="ts">
// Adding a known network or changing one (ADR-0048 §2.3, §2.4). The password
// lives in its field and nowhere else: no state of the page holds it, it is
// read from the form when sent, sent as the request's body, and the field is
// emptied once the station took it; closing the dialog drops the field. The
// show button changes only the field's type, so a mistyped key can be seen
// before it costs a trial; sending hides it again first, so that no browser
// keeps a shown key as a text field's value. The fields carry names and marks
// that keep password managers from taking the form for a login of the
// station. A password goes out only when it changes: a new one typed, or an
// open network chosen for one that had a password.
//
// Adding stores a candidate. A new password for the network that carries the
// station's uplink switches to it (`202`, a trial), so that is a step of its
// own: a note, Back, and a button of other words that takes clicks only after
// a moment (ARM_MS), so a double click or a second Enter cannot reach it.
import Eye from "@lucide/svelte/icons/eye";
import EyeOff from "@lucide/svelte/icons/eye-off";
import ShieldAlert from "@lucide/svelte/icons/shield-alert";
import { Dialog } from "bits-ui";
import type { Schemas } from "#lib/api/client.ts";
import SessionExpiredNotice from "#lib/auth/SessionExpiredNotice.svelte";
import { ARM_MS } from "#lib/components/guard.ts";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { isPlain } from "./transport.ts";

/** What the form is for: a new network, perhaps one found by a scan, or a known one. */
export type Target =
  | { kind: "add"; ssid: string }
  | { kind: "change"; network: Schemas["KnownWifiNetwork"] };

/**
 * Why the station did not take the values: `calm` for a state that passes
 * (a trial running, no answer, no changes taken), told as a notice; else a
 * refusal of the values themselves.
 */
export interface Refusal {
  text: string;
  calm: boolean;
  sessionExpired?: boolean;
}

/** What the form sends; `password` undefined keeps the stored one, null makes the network open. */
export interface Values {
  ssid: string;
  hidden: boolean;
  password: string | null | undefined;
}

let {
  target = $bindable(null),
  onsubmit,
  carries,
}: {
  target: Target | null;
  /** Sends the values; resolves to why the station did not take them, else null. */
  onsubmit: (target: Target, values: Values) => Promise<Refusal | null>;
  /** Whether a known network carries the station's uplink now, asked when the form is sent. */
  carries: (network: Schemas["KnownWifiNetwork"]) => boolean;
} = $props();

let open = $derived(target !== null);
let shown = $state<Target | null>(null);
/** Whether the password is shown as text. */
let visible = $state(false);
/** Whether the network is to be open, without a password. */
let openNetwork = $state(false);
/** Whether the switch to the network has been explained and is to be confirmed. */
let confirming = $state(false);
/** Whether the button that confirms the switch takes clicks yet. */
let armed = $state(false);
let sending = $state(false);
let error = $state<Refusal | null>(null);
/** The note of the switch, brought into view when it appears: on a phone it may start below the fold. */
let note = $state<HTMLElement | null>(null);

$effect(() => {
  if (target === null) return;
  shown = target;
  visible = false;
  confirming = false;
  sending = false;
  error = null;
  openNetwork = target.kind === "change" && !target.network.has_password;
});

$effect(() => {
  if (!confirming) return;
  armed = false;
  const timer = setTimeout(() => (armed = true), ARM_MS);
  return () => clearTimeout(timer);
});

$effect(() => {
  note?.scrollIntoView({ block: "nearest" });
});

// Leaving the page hides a shown key, so that no session restore keeps it.
$effect(() => {
  const hide = () => (visible = false);
  window.addEventListener("pagehide", hide);
  return () => window.removeEventListener("pagehide", hide);
});

let plain = $derived(isPlain(location.protocol));

function close(): void {
  target = null;
}

/**
 * The password to send: a key typed, null for an open network chosen where
 * one was stored (or for a new open network), and nothing where it stays.
 */
function passwordOf(current: Target, typed: string): string | null | undefined {
  if (openNetwork) return current.kind === "add" || current.network.has_password ? null : undefined;
  return typed === "" ? undefined : typed;
}

async function submit(event: SubmitEvent): Promise<void> {
  event.preventDefault();
  const form = event.currentTarget as HTMLFormElement;
  // Hidden before anything else: the key is never a text field's value when sent.
  visible = false;
  const key = form.elements.namedItem("wifi-key");
  if (key instanceof HTMLInputElement) key.type = "password";
  const current = shown;
  if (current === null || sending || (confirming && !armed)) return;
  const data = new FormData(form);
  const password = passwordOf(current, String(data.get("wifi-key") ?? ""));
  const values: Values = {
    ssid: current.kind === "add" ? String(data.get("wifi-name") ?? "") : current.network.ssid,
    hidden: data.get("hidden") === "on",
    password,
  };
  // A new password, or none, for the network that carries the uplink is a switch.
  const switches = current.kind === "change" && password !== undefined && carries(current.network);
  if (switches && !confirming) {
    confirming = true;
    return;
  }
  if (!switches) confirming = false;
  sending = true;
  error = null;
  const refused = await onsubmit(current, values);
  sending = false;
  if (refused === null) {
    form.reset();
    close();
  } else {
    error = refused;
    confirming = false;
  }
}
</script>

<Dialog.Root {open} onOpenChange={(next) => !next && close()}>
  <Dialog.Portal>
    <Dialog.Overlay class="fixed inset-0 z-40 bg-foreground/30" />
    <Dialog.Content
      class="fixed top-1/2 left-1/2 z-50 max-h-[calc(100dvh-2rem)] w-[min(34rem,calc(100vw-2rem))] -translate-x-1/2 -translate-y-1/2 overflow-y-auto rounded-xl bg-card p-5 text-card-foreground shadow-lg ring-1 ring-foreground/10"
      data-testid="network-form"
    >
      {#if shown}
        <Dialog.Title class="text-lg font-semibold">
          {shown.kind === "add"
            ? m.network_form_add_title()
            : m.network_form_change_title({ ssid: shown.network.ssid })}
        </Dialog.Title>
        <Dialog.Description class="mt-1 text-sm text-muted-foreground">
          {shown.kind === "add" ? m.network_form_add_text() : m.network_form_change_text()}
        </Dialog.Description>
        <!-- Not a login of the station: the marks keep 1Password, LastPass,
             Bitwarden and Dashlane out; the field names are none a browser
             reads as a user name or a password of the page. -->
        <form
          class="mt-4 space-y-4"
          method="post"
          autocomplete="off"
          onsubmit={submit}
          data-1p-ignore
          data-lpignore="true"
          data-bwignore
          data-form-type="other"
        >
          {#if shown.kind === "add"}
            <label class="block text-sm">
              <span class="text-muted-foreground">{m.network_ssid()}</span>
              <input
                name="wifi-name"
                value={shown.ssid}
                required
                maxlength={32}
                autocomplete="off"
                data-1p-ignore
                data-lpignore="true"
                data-bwignore
                data-form-type="other"
                autocapitalize="off"
                spellcheck="false"
                class="mt-1 block h-11 w-full rounded-md border border-input bg-background px-3 text-base"
                data-testid="network-ssid"
              />
            </label>
          {/if}

          {#if plain}
            <div class="flex items-start gap-3 rounded-lg bg-warning-soft px-3 py-2 text-sm" data-testid="network-plain">
              <ShieldAlert class="mt-0.5 size-4 shrink-0 text-warning-text" aria-hidden="true" />
              <div class="min-w-0 space-y-1">
                <p class="font-medium">{m.network_plain_title()}</p>
                <p>{m.network_plain_read()}</p>
                <p>{m.network_plain_fine()}</p>
                <p>{m.network_plain_risk()}</p>
              </div>
            </div>
          {/if}

          <div>
            <label class="block text-sm" for="network-password">
              <span class="text-muted-foreground">{m.network_password()}</span>
            </label>
            <div class="mt-1 flex gap-2">
              <input
                id="network-password"
                name="wifi-key"
                type={visible ? "text" : "password"}
                autocomplete="new-password"
                data-1p-ignore
                data-lpignore="true"
                data-bwignore
                data-form-type="other"
                autocapitalize="off"
                spellcheck="false"
                minlength={8}
                maxlength={64}
                required={!openNetwork && !(shown.kind === "change" && shown.network.has_password)}
                disabled={openNetwork}
                aria-describedby="network-password-hint"
                class="block h-11 min-w-0 flex-1 rounded-md border border-input bg-background px-3 text-base disabled:opacity-50"
                data-testid="network-password"
              />
              <button
                type="button"
                class={buttonVariants({ variant: "outline", size: "icon" })}
                aria-pressed={visible}
                aria-label={visible ? m.network_password_hide() : m.network_password_show()}
                onclick={() => (visible = !visible)}
                disabled={openNetwork}
                data-testid="network-password-toggle"
              >
                {#if visible}<EyeOff aria-hidden="true" />{:else}<Eye aria-hidden="true" />{/if}
              </button>
            </div>
            <p id="network-password-hint" class="mt-1 text-sm text-muted-foreground">
              {shown.kind === "change" && shown.network.has_password
                ? m.network_password_keep()
                : m.network_password_hint()}
            </p>
          </div>

          <label class="flex min-h-11 items-center gap-3 text-base">
            <input type="checkbox" name="open" class="size-5" bind:checked={openNetwork} data-testid="network-open" />
            {m.network_open_label()}
          </label>
          <label class="flex min-h-11 items-center gap-3 text-base">
            <input
              type="checkbox"
              name="hidden"
              class="size-5"
              checked={shown.kind === "change" ? shown.network.hidden : false}
              data-testid="network-hidden"
            />
            {m.network_hidden_label()}
          </label>

          {#if error?.sessionExpired}
            <SessionExpiredNotice />
          {:else if error?.calm}
            <p class="text-sm text-muted-foreground" role="status" data-testid="network-form-notice">{error.text}</p>
          {:else if error}
            <p class="text-sm text-danger-text" role="alert" data-testid="network-form-error">{error.text}</p>
          {/if}

          {#if confirming}
            <!-- A step of its own: other words, Back beside it, and a button
                 that takes clicks only after a moment. -->
            <div
              bind:this={note}
              class="space-y-3 rounded-lg bg-muted px-3 py-3 text-sm"
              role="status"
              data-testid="network-switch-note"
            >
              <p class="font-medium">{m.network_switch_title()}</p>
              <p>{m.network_switch_text()}</p>
              <p>{m.network_switch_outcome()}</p>
              <div class="flex flex-wrap justify-end gap-2">
                <button type="button" class={buttonVariants({ variant: "outline" })} onclick={() => (confirming = false)} data-testid="network-switch-back">
                  {m.action_back()}
                </button>
                <button
                  type="submit"
                  class={buttonVariants({ variant: "default" })}
                  disabled={sending || !armed}
                  data-testid="network-switch-confirm"
                >
                  {m.network_switch_action()}
                </button>
              </div>
            </div>
          {:else}
            <div class="flex flex-wrap justify-end gap-2">
              <button type="button" class={buttonVariants({ variant: "outline" })} onclick={close}>
                {m.action_cancel()}
              </button>
              <button
                type="submit"
                class={buttonVariants({ variant: "default" })}
                disabled={sending}
                data-testid="network-form-submit"
              >
                {shown.kind === "add" ? m.network_form_add_action() : m.network_form_change_action()}
              </button>
            </div>
          {/if}
        </form>
      {/if}
    </Dialog.Content>
  </Dialog.Portal>
</Dialog.Root>
