<script lang="ts">
// The Silvasonic mark inside its area-coloured tile (web_interface_shell.md §2,
// §8). Shared by the Station app header and the Console shell; the surrounding
// element sets `data-area` so the tile takes that screen's area colour.
import AudioLines from "@lucide/svelte/icons/audio-lines";
</script>

<span
  class="flex size-9 shrink-0 items-center justify-center rounded-lg bg-area-soft text-area-text"
>
  <AudioLines class="size-5" aria-hidden="true" />
</span>
