<script lang="ts">
// The picture of a species, or a quiet placeholder where there is none: the
// sign of its group when the category is known, else the initial of its name.
// Never a broken image: a picture that fails to load gives way to the
// placeholder, here and in every other view of it, for a few minutes
// (species/picture.svelte.ts); one that loads clears that everywhere.
// The caller's class gives the frame its size and shape, so the frame stands
// before the picture arrives and nothing on the page moves when it does.
// The picture is decorative: the name beside it says what it shows. Its
// author and licence stay one tap away, on the card and on the species' page.
import Bird from "@lucide/svelte/icons/bird";
import MoonStar from "@lucide/svelte/icons/moon-star";
import PawPrint from "@lucide/svelte/icons/paw-print";
import type { Schemas } from "#lib/api/client.ts";
import {
  pictureFailed,
  pictureLoaded,
  pictureToShow,
  type Source,
} from "#lib/species/picture.svelte.ts";
import { cn } from "#lib/utils.ts";

let {
  url,
  source = "named",
  name,
  category = null,
  width,
  height,
  class: frame = "",
  sign = "size-10",
}: {
  /** The picture's address; none shows the placeholder. */
  url: string | null | undefined;
  /** `guessed` where the address is the species' route, not one the contract names. */
  source?: Source;
  /** The species' name, for the initial when the category is not known. */
  name: string;
  category?: Schemas["SpeciesCategory"] | null;
  /** The picture's size in CSS pixels at its largest, for the browser's layout. */
  width: number;
  height: number;
  /** Size, shape and rounding of the frame. */
  class?: string;
  /** Size of the group's sign in the placeholder. */
  sign?: string;
} = $props();

let picture = $derived(pictureToShow(url, source));
let Sign = $derived(
  category === "bird" ? Bird : category === "bat" ? MoonStar : category ? PawPrint : null,
);
// By code point, so a letter outside the basic plane stays whole.
let initial = $derived(([...name.trim()][0] ?? "").toLocaleUpperCase());
</script>

<span class={cn("block shrink-0 overflow-hidden bg-muted", frame)} data-testid="species-picture">
  {#if picture}
    <!-- `lazy`: a long list asks for a picture only near the screen. -->
    <img
      src={picture}
      alt=""
      {width}
      {height}
      loading="lazy"
      decoding="async"
      class="size-full object-cover"
      onload={() => pictureLoaded(picture ?? "")}
      onerror={() => pictureFailed(picture ?? "", source)}
    />
  {:else}
    <span
      class="flex size-full items-center justify-center text-muted-foreground"
      data-testid="species-picture-placeholder"
      aria-hidden="true"
    >
      {#if Sign}
        <Sign class={sign} />
      {:else}
        <span class="text-base font-medium">{initial}</span>
      {/if}
    </span>
  {/if}
</span>
