// One distinct sign from @lucide/svelte for each species category of the
// contract, shared between SpeciesPicture placeholders and Discover's group
// switch. The table satisfies Record<Schemas["SpeciesCategory"], Component>,
// so a new category in the contract fails type-checking until it gets a sign.
import AudioWaveform from "@lucide/svelte/icons/audio-waveform";
import Bird from "@lucide/svelte/icons/bird";
import Bug from "@lucide/svelte/icons/bug";
import ChartRadar from "@lucide/svelte/icons/chart-radar";
import Droplets from "@lucide/svelte/icons/droplets";
import Fish from "@lucide/svelte/icons/fish";
import MoonStar from "@lucide/svelte/icons/moon-star";
import PawPrint from "@lucide/svelte/icons/paw-print";
import Shapes from "@lucide/svelte/icons/shapes";
import Speech from "@lucide/svelte/icons/speech";
import Turtle from "@lucide/svelte/icons/turtle";
import Wind from "@lucide/svelte/icons/wind";
import type { Component } from "svelte";
import type { Schemas } from "#lib/api/client.ts";

/** Sign for Discover's "All" entry (distinct from every category's sign). */
export const ALL_GROUPS_ICON: Component = Shapes;

/** One distinct icon per contract category. */
export const CATEGORY_ICONS = {
  bird: Bird,
  bat: MoonStar,
  mammal: PawPrint,
  amphibian: Droplets,
  reptile: Turtle,
  fish: Fish,
  insect: Bug,
  arachnid: ChartRadar,
  human: Speech,
  environment: Wind,
  other: AudioWaveform,
} as const satisfies Record<Schemas["SpeciesCategory"], Component>;

const ICONS: Record<string, Component> = CATEGORY_ICONS;

/** The icon for a species category, or null when the category is unknown. */
export function categoryIcon(category: string | null | undefined): Component | null {
  if (!category || !Object.hasOwn(ICONS, category)) return null;
  return ICONS[category] ?? null;
}

/** The icon for an entry of Discover's group switch (`all` or a category). */
export function groupIcon(group: string): Component {
  if (group === "all" || !Object.hasOwn(ICONS, group)) return ALL_GROUPS_ICON;
  return ICONS[group] ?? ALL_GROUPS_ICON;
}
