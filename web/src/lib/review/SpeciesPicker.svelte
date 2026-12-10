<script lang="ts">
// Searchable picker over the station's species list (`GET /species?detected=false`),
// keyboard reachable (ArrowUp/ArrowDown/Enter/Escape) and safe inside both the
// desktop inspector column and the phone bottom sheet.
import Check from "@lucide/svelte/icons/check";
import Search from "@lucide/svelte/icons/search";
import X from "@lucide/svelte/icons/x";
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { i18n, problemText } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { speciesDisplayName } from "#lib/species/name.ts";
import {
  cachedSpeciesName,
  rememberSpecies,
  resolveSpeciesName,
  type SpeciesName,
} from "./updates.svelte.ts";

const SEARCH_DEBOUNCE_MS = 200;
const SPECIES_LIMIT = 50;
const SPECIES_QUERY_MAX = 100;

let {
  selectedId = $bindable(""),
  disabled = false,
  onpick,
  oncancel,
}: {
  selectedId: string;
  disabled?: boolean;
  onpick?: (species: Schemas["Species"]) => void;
  oncancel?: () => void;
} = $props();

const listId = "review-species-listbox";

let query = $state("");
let items = $state<Schemas["Species"][]>([]);
let loading = $state(false);
let error = $state<string | null>(null);
let activeIndex = $state(-1);
let listboxEl = $state<HTMLDivElement | null>(null);
let selectedSpecies = $state<SpeciesName | null>(null);
let controller: AbortController | null = null;

async function fetchSpecies(search: string, locale: string): Promise<void> {
  controller?.abort();
  const current = new AbortController();
  controller = current;
  loading = true;
  error = null;
  const trimmed = search.trim().slice(0, SPECIES_QUERY_MAX);
  const result = await call(
    api.GET("/species", {
      params: {
        query: {
          detected: false,
          q: trimmed === "" ? undefined : trimmed,
          sort: "name",
          limit: SPECIES_LIMIT,
        },
      },
      signal: current.signal,
    }),
  );
  if (current.signal.aborted || controller !== current) return;
  loading = false;
  if (result.kind === "ok") {
    items = result.data.items;
    rememberSpecies(result.data.items, locale);
    activeIndex = items.length > 0 ? 0 : -1;
    return;
  }
  if (result.kind === "unreachable") {
    error = m.state_unreachable();
    return;
  }
  error = problemText(result.problem);
}

$effect(() => {
  const search = query;
  const locale = i18n.locale;
  const delay = search.trim() === "" ? 0 : SEARCH_DEBOUNCE_MS;
  const timer = setTimeout(() => {
    untrack(() => void fetchSpecies(search, locale));
  }, delay);
  return () => {
    clearTimeout(timer);
    controller?.abort();
  };
});

$effect(() => {
  const id = selectedId;
  const locale = i18n.locale;
  if (!id) {
    selectedSpecies = null;
    return;
  }
  const cached = cachedSpeciesName(id, locale);
  if (cached) {
    selectedSpecies = cached;
    return;
  }
  selectedSpecies = null;
  const abort = new AbortController();
  void resolveSpeciesName(id, locale, abort.signal).then((entry) => {
    if (!abort.signal.aborted && selectedId === id && entry) {
      selectedSpecies = entry;
    }
  });
  return () => abort.abort();
});

function pick(species: Schemas["Species"]): void {
  const entry: SpeciesName = {
    id: species.id,
    common_name: species.common_name,
    scientific_name: species.scientific_name,
    category: species.category,
  };
  rememberSpecies([entry], i18n.locale);
  selectedId = species.id;
  selectedSpecies = entry;
  onpick?.(species);
}

function scrollActiveIntoView(): void {
  const active = activeIndex >= 0 ? items[activeIndex] : undefined;
  if (!active || !listboxEl) return;
  const option = listboxEl.querySelector(`[data-species-id="${CSS.escape(active.id)}"]`);
  if (!(option instanceof HTMLElement)) return;
  const top = option.offsetTop;
  const bottom = top + option.offsetHeight;
  if (top < listboxEl.scrollTop) {
    listboxEl.scrollTop = top;
  } else if (bottom > listboxEl.scrollTop + listboxEl.clientHeight) {
    listboxEl.scrollTop = bottom - listboxEl.clientHeight;
  }
}

function handleKeydown(event: KeyboardEvent): void {
  if (event.key === "ArrowDown") {
    if (items.length === 0) return;
    event.preventDefault();
    activeIndex = (activeIndex + 1) % items.length;
    scrollActiveIntoView();
  } else if (event.key === "ArrowUp") {
    if (items.length === 0) return;
    event.preventDefault();
    activeIndex = activeIndex <= 0 ? items.length - 1 : activeIndex - 1;
    scrollActiveIntoView();
  } else if (event.key === "Enter") {
    const active = activeIndex >= 0 ? items[activeIndex] : undefined;
    if (!active) return;
    event.preventDefault();
    pick(active);
  } else if (event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    oncancel?.();
  }
}

let listboxOpen = $derived(!error && items.length > 0);
let selectedName = $derived(selectedSpecies ? speciesDisplayName(selectedSpecies) : null);
let activeOptionId = $derived.by(() => {
  const active = activeIndex >= 0 ? items[activeIndex] : undefined;
  return active ? `species-opt-${active.id}` : undefined;
});
</script>

<div class="space-y-2" data-testid="species-picker">
  <label class="block text-sm">
    <span class="text-muted-foreground">{m.review_species_label()}</span>
    <span class="relative mt-1 block">
      <Search
        class="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground"
        aria-hidden="true"
      />
      <input
        type="search"
        role="combobox"
        maxlength={SPECIES_QUERY_MAX}
        aria-expanded={listboxOpen}
        aria-controls={listboxOpen ? listId : undefined}
        aria-activedescendant={listboxOpen ? activeOptionId : undefined}
        aria-autocomplete="list"
        placeholder={m.review_species_placeholder()}
        value={query}
        {disabled}
        oninput={(event) => (query = event.currentTarget.value)}
        onkeydown={handleKeydown}
        class="block h-11 w-full rounded-md border border-input bg-background pr-3 pl-9 text-sm disabled:opacity-60"
        data-testid="review-species-search"
      />
    </span>
  </label>

  {#if selectedId}
    <div
      class="flex items-center justify-between gap-2 rounded-md border border-border bg-primary-soft px-3 py-2 text-sm text-primary-text"
      data-testid="review-species-selected"
    >
      <div class="min-w-0 flex-1">
        <span class="block text-xs text-muted-foreground">{m.review_species_selected()}</span>
        <span
          class="block truncate font-medium"
          class:italic={selectedName?.scientificOnly ?? false}
        >
          {selectedName ? selectedName.primary : selectedId}
        </span>
        {#if selectedName?.secondary}
          <span class="block truncate text-xs text-muted-foreground italic">
            {selectedName.secondary}
          </span>
        {/if}
      </div>
      <button
        type="button"
        {disabled}
        onclick={() => (selectedId = "")}
        aria-label={m.review_species_clear()}
        class="inline-flex size-9 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-background/60 hover:text-foreground disabled:opacity-50"
        data-testid="review-species-clear"
      >
        <X class="size-4" aria-hidden="true" />
      </button>
    </div>
  {/if}

  {#if loading && items.length === 0}
    <p class="text-xs text-muted-foreground" role="status">{m.review_species_loading()}</p>
  {:else if error}
    <p class="text-xs text-danger-text" role="alert">{error}</p>
  {:else if items.length === 0}
    <p class="text-xs text-muted-foreground" data-testid="review-species-none">
      {m.review_species_none()}
    </p>
  {:else}
    <div
      bind:this={listboxEl}
      id={listId}
      role="listbox"
      aria-label={m.review_species_label()}
      class="relative max-h-52 divide-y overflow-y-auto rounded-md border border-border bg-background"
      data-testid="review-species-options"
    >
      {#each items as species, index (species.id)}
        {@const chosen = selectedId === species.id}
        {@const highlighted = index === activeIndex}
        {@const optionName = speciesDisplayName(species)}
        <button
          id="species-opt-{species.id}"
          type="button"
          role="option"
          aria-selected={chosen}
          {disabled}
          class="flex min-h-10 w-full items-center justify-between gap-2 px-3 py-2 text-left text-sm transition-colors hover:bg-muted {chosen
            ? 'bg-primary-soft text-primary-text'
            : highlighted
              ? 'bg-muted/70'
              : ''}"
          onclick={() => pick(species)}
          onmouseenter={() => (activeIndex = index)}
          data-testid="review-species-option"
          data-species-id={species.id}
        >
          <span class="min-w-0 flex-1">
            <span class="block truncate font-medium" class:italic={optionName.scientificOnly}>
              {optionName.primary}
            </span>
            {#if optionName.secondary}
              <span class="block truncate text-xs text-muted-foreground italic">
                {optionName.secondary}
              </span>
            {/if}
          </span>
          {#if chosen}
            <Check class="size-4 shrink-0" aria-hidden="true" />
          {/if}
        </button>
      {/each}
    </div>
  {/if}
</div>
