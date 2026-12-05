<script lang="ts">
// The player bar (web_interface_shell.md §7): what is sounding, its progress,
// stop. It appears only while a clip or a recording plays; selecting it opens
// the detection or the recording in the inspector. On a phone it is the mini
// player above the tab bar.
import Pause from "@lucide/svelte/icons/pause";
import Play from "@lucide/svelte/icons/play";
import X from "@lucide/svelte/icons/x";
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { player } from "./player.svelte.ts";
import { selection } from "./selection.svelte.ts";

function show(): void {
  const detection = player.track?.detection;
  const recording = player.track?.recording;
  if (detection && selection.key !== `detection:${detection.id}`) {
    selection.select({ kind: "detection", detection });
  } else if (recording && selection.key !== `recording:${recording.id}`) {
    selection.select({ kind: "recording", recording });
  }
}
</script>

{#if player.track}
  <section
    aria-label={m.player_label()}
    class="z-20 flex h-(--shell-player) shrink-0 items-center gap-3 border-t bg-card px-3.5"
    data-testid="player-bar"
  >
    <Button
      variant="default"
      size="icon"
      class="rounded-full"
      disabled={player.failed}
      aria-label={player.playing ? m.player_pause() : m.player_play()}
      onclick={() => player.toggle()}
    >
      {#if player.playing}<Pause aria-hidden="true" />{:else}<Play aria-hidden="true" />{/if}
    </Button>
    <button type="button" class="min-w-0 flex-1 rounded-md text-left" onclick={show}>
      <span class="block truncate text-base font-medium">{player.track.title}</span>
      <span class="block truncate text-sm text-muted-foreground">
        {player.failed ? m.player_failed() : player.track.subtitle}
      </span>
    </button>
    <progress
      class="hidden h-1 w-40 overflow-hidden rounded-full accent-primary sm:block"
      max="1"
      value={player.progress}
      aria-label={m.player_progress()}
    ></progress>
    <Button variant="ghost" size="icon" aria-label={m.player_stop()} onclick={() => player.stop()}>
      <X aria-hidden="true" />
    </Button>
  </section>
{/if}
