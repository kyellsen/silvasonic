// The navigation of web_interface_shell.md §8: the entries of the menu, the
// tabs of the phone shell, the area colour of each place, and whether a page
// has a time axis. One list serves the menu, the tab bar, the command palette
// and the phone's page titles.
import Activity from "@lucide/svelte/icons/activity";
import CloudSun from "@lucide/svelte/icons/cloud-sun";
import Ellipsis from "@lucide/svelte/icons/ellipsis";
import Eye from "@lucide/svelte/icons/eye";
import House from "@lucide/svelte/icons/house";
import Info from "@lucide/svelte/icons/info";
import LayoutDashboard from "@lucide/svelte/icons/layout-dashboard";
import Mic from "@lucide/svelte/icons/mic";
import Radio from "@lucide/svelte/icons/radio";
import ScrollText from "@lucide/svelte/icons/scroll-text";
import SlidersHorizontal from "@lucide/svelte/icons/sliders-horizontal";
import UserRound from "@lucide/svelte/icons/user-round";
import Users from "@lucide/svelte/icons/users";
import type { Component } from "svelte";
import { hasRole, type Role } from "#lib/auth/roles.ts";
import { m } from "#lib/paraglide/messages.js";

/** The `data-area` names of the design tokens (arbo_design, Areas). */
export type Area = "silvasonic" | "silvasonic-umwelt" | "silvasonic-station";

export interface NavEntry {
  id: string;
  path: string;
  label: () => string;
  icon: Component;
  area: Area;
  /** The page follows the time range; otherwise it shows the present state (*Now*). */
  timeAxis: boolean;
  /** A planned feature of `GET /info` the entry belongs to; it appears only while the station offers it. */
  capability?: string;
  /** Shown only when signed in with an active station session. */
  authOnly?: boolean;
  /** Minimum role required to see this entry when signed in. */
  role?: Role;
}

const overview: NavEntry = {
  id: "overview",
  path: "/",
  label: () => m.nav_overview(),
  icon: LayoutDashboard,
  area: "silvasonic",
  timeAxis: true,
};
const discover: NavEntry = {
  id: "discover",
  path: "/discover",
  label: () => m.nav_discover(),
  icon: Eye,
  area: "silvasonic",
  timeAxis: true,
};
const timeline: NavEntry = {
  id: "timeline",
  path: "/timeline",
  label: () => m.nav_timeline(),
  icon: Activity,
  area: "silvasonic",
  timeAxis: true,
};
const live: NavEntry = {
  id: "live",
  path: "/live",
  label: () => m.nav_live(),
  icon: Radio,
  area: "silvasonic",
  timeAxis: false,
  capability: "live_audio",
};
const environment: NavEntry = {
  id: "environment",
  path: "/environment",
  label: () => m.nav_environment(),
  icon: CloudSun,
  area: "silvasonic-umwelt",
  timeAxis: false,
  capability: "weather",
};
const stationEntry: NavEntry = {
  id: "station",
  path: "/station",
  label: () => m.nav_station(),
  icon: Mic,
  area: "silvasonic-station",
  timeAxis: false,
};
const settings: NavEntry = {
  id: "settings",
  path: "/settings",
  label: () => m.nav_settings(),
  icon: SlidersHorizontal,
  area: "silvasonic-station",
  timeAxis: false,
};
const account: NavEntry = {
  id: "account",
  path: "/account",
  label: () => m.nav_account(),
  icon: UserRound,
  area: "silvasonic-station",
  timeAxis: false,
  authOnly: true,
};
const users: NavEntry = {
  id: "users",
  path: "/users",
  label: () => m.nav_users(),
  icon: Users,
  area: "silvasonic-station",
  timeAxis: false,
  role: "admin",
};
const auditLog: NavEntry = {
  id: "audit-log",
  path: "/audit-log",
  label: () => m.nav_audit_log(),
  icon: ScrollText,
  area: "silvasonic-station",
  timeAxis: false,
  role: "admin",
};
const info: NavEntry = {
  id: "info",
  path: "/info",
  label: () => m.nav_info(),
  icon: Info,
  area: "silvasonic-station",
  timeAxis: false,
};
const more: NavEntry = {
  id: "more",
  path: "/more",
  label: () => m.nav_more(),
  icon: Ellipsis,
  area: "silvasonic-station",
  timeAxis: false,
};

export interface NavGroup {
  label: () => string;
  entries: NavEntry[];
}

/** The menu of the wide shell. */
export const NAV_GROUPS: NavGroup[] = [
  {
    label: () => m.nav_group_observe(),
    entries: [overview, discover, timeline, live, environment],
  },
  {
    label: () => m.nav_group_operate(),
    entries: [stationEntry, settings, account, users, auditLog, info],
  },
];

/** The tab bar of the phone shell (§7); the overview is *Today* there. */
export const TABS: NavEntry[] = [
  { ...overview, id: "today", label: () => m.nav_today(), icon: House },
  discover,
  live,
  stationEntry,
  more,
];

/** What *More* lists on a phone: every entry that is no tab. */
export const MORE_ENTRIES: NavEntry[] = [
  environment,
  timeline,
  settings,
  account,
  users,
  auditLog,
  info,
];

const ALL: NavEntry[] = [
  overview,
  discover,
  timeline,
  live,
  environment,
  stationEntry,
  settings,
  account,
  users,
  auditLog,
  info,
  more,
];

/** Whether an entry's place holds a path. */
export function holds(entry: NavEntry, pathname: string): boolean {
  if (entry.path === "/") return pathname === "/";
  return pathname === entry.path || pathname.startsWith(`${entry.path}/`);
}

/** The entry a path belongs to, or null for a path the app does not know. */
export function entryOf(pathname: string): NavEntry | null {
  return ALL.find((entry) => holds(entry, pathname)) ?? null;
}

/**
 * The entries a station shows: capability-gated entries appear while the station
 * offers them, and auth/role-gated entries appear only for signed-in users with
 * at least the required role.
 */
export function visible(
  entries: NavEntry[],
  has: (capability: string) => boolean,
  role: Role | null = null,
): NavEntry[] {
  return entries.filter((entry) => {
    if (entry.capability !== undefined && !has(entry.capability)) return false;
    if (entry.authOnly && role === null) return false;
    if (entry.role !== undefined && !hasRole(role, entry.role)) return false;
    return true;
  });
}

/** The sub-pages of Station, as tabs under its title. */
export const STATION_TABS = [
  { path: "/station", label: () => m.station_tab_microphones() },
  { path: "/station/storage", label: () => m.station_tab_storage() },
  { path: "/station/diagnostics", label: () => m.station_tab_diagnostics() },
  { path: "/station/modules", label: () => m.station_tab_modules() },
] as const;

/** Where the page of a species is: a place inside Discover (§4). */
export const SPECIES_PATH = "/discover/species";

/** The address of a species' page, without the time range. */
export function speciesPath(id: string): string {
  return `${SPECIES_PATH}/${encodeURIComponent(id)}`;
}

/** Where the page of a recording is: a place inside Timeline. */
export const RECORDINGS_PATH = "/timeline/recordings";

/** The address of a recording's page, without the time range. */
export function recordingPath(id: string): string {
  return `${RECORDINGS_PATH}/${encodeURIComponent(id)}`;
}

/** Where the statistics of Discover are. */
export const DISCOVER_STATISTICS_PATH = "/discover/statistics";

/**
 * The tabs of Discover under its group switch (§8, "tabs per group"): the
 * detections as a list, the species heard as cards (their index, above the
 * pages of the species), and the statistics.
 */
export const DISCOVER_TABS = [
  { path: "/discover", label: () => m.discover_tab_detections() },
  { path: SPECIES_PATH, label: () => m.discover_tab_species() },
  { path: DISCOVER_STATISTICS_PATH, label: () => m.discover_tab_statistics() },
] as const;

/**
 * What a page lets the user select, for the inspector with nothing selected
 * (§4): it says so and never shows filler. An empty list means nothing.
 */
export function selectables(pathname: string): string[] {
  if (pathname === "/") {
    return [m.inspector_hint_detection(), m.inspector_hint_timeline(), m.inspector_hint_heatmap()];
  }
  if (pathname === "/discover" || pathname.startsWith(`${SPECIES_PATH}/`)) {
    return [m.inspector_hint_discover()];
  }
  if (pathname === DISCOVER_STATISTICS_PATH) {
    return [m.inspector_hint_timeline(), m.inspector_hint_heatmap()];
  }
  if (pathname === "/timeline") return [m.inspector_hint_coverage(), m.inspector_hint_recording()];
  if (pathname.startsWith(`${RECORDINGS_PATH}/`)) return [m.inspector_hint_stretch()];
  if (pathname === "/station") return [m.inspector_hint_microphone()];
  if (pathname === "/station/storage") {
    return [m.inspector_hint_upload(), m.inspector_hint_deleted()];
  }
  if (pathname === "/station/diagnostics") return [m.inspector_hint_component()];
  return [];
}
