// The zone a page tells its times in, for components that do not know which
// app they are in: the Station app gives its range's zone (the station's),
// every other page the device's.
import { getContext, setContext } from "svelte";
import { DEVICE_ZONE } from "#lib/format/time.ts";

const KEY = Symbol("page-zone");

/** Gives the components below the zone of the page; call during a layout's start. */
export function setPageZone(zone: () => string): void {
  setContext(KEY, zone);
}

/** The zone of the page as a function to read in a template; call during a component's start. */
export function pageZone(): () => string {
  return getContext<(() => string) | undefined>(KEY) ?? (() => DEVICE_ZONE);
}
