<script lang="ts">
// A state colour as a dot. It never stands alone: the words of the state are
// beside it or in the accessible name of what holds it.
import type { Tone } from "#lib/labels.ts";

let { tone, class: className = "" }: { tone: Tone | "unknown"; class?: string } = $props();

const TONES: Record<Tone | "unknown", string> = {
  success: "bg-success",
  warning: "bg-warning",
  danger: "bg-destructive",
  neutral: "bg-muted-foreground",
  // Hollow: the state is not known.
  unknown: "border-2 border-muted-foreground",
};
</script>

<span
  class="inline-block size-2.5 shrink-0 rounded-full {TONES[tone]} {className}"
  data-tone={tone}
  aria-hidden="true"
></span>
