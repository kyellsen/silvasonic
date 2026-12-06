// The words for the network's open enums (ADR-0048, `GET /network`). A value
// the app does not know gets a word for "another one", never the raw key.
// Each table `satisfies` a record over the generated type (as lib/labels.ts
// does), so a value the contract gains fails `pnpm run check`.
import type { Schemas } from "#lib/api/client.ts";
import { formatNumber } from "#lib/format/number.ts";
import { m } from "#lib/paraglide/messages.js";

type Words = Record<string, () => string>;

/** Words for every value of one enum of the contract, and for nothing else. */
type WordsFor<Value extends string> = Record<Value, () => string>;

const UPLINKS: Words = {
  ethernet: () => m.network_uplink_ethernet(),
  wifi: () => m.network_uplink_wifi(),
} satisfies WordsFor<Schemas["NetworkUplink"]["type"]>;

const BANDS: Words = {
  "2.4ghz": () => m.network_band_2_4(),
  "5ghz": () => m.network_band_5(),
  "6ghz": () => m.network_band_6(),
} satisfies WordsFor<Schemas["WifiBand"]>;

const SECURITY: Words = {
  open: () => m.network_security_open(),
  personal: () => m.network_security_personal(),
  enterprise: () => m.network_security_enterprise(),
  other: () => m.network_security_other(),
} satisfies WordsFor<Schemas["WifiSecurity"]>;

const REASONS: Words = {
  wrong_password: () => m.network_reason_wrong_password(),
  not_in_reach: () => m.network_reason_not_in_reach(),
  no_address: () => m.network_reason_no_address(),
  timeout: () => m.network_reason_timeout(),
} satisfies WordsFor<NonNullable<Schemas["WifiTrial"]["reason"]>>;

export function uplinkLabel(type: string): string {
  return UPLINKS[type]?.() ?? m.network_value_other();
}

export function bandLabel(band: string): string {
  return BANDS[band]?.() ?? m.network_value_other();
}

export function securityLabel(security: string): string {
  return SECURITY[security]?.() ?? m.network_security_other();
}

/** Why a trial rolled back, or null when the station gives no reason. */
export function reasonLabel(reason: string | null | undefined): string | null {
  if (reason === null || reason === undefined) return null;
  return REASONS[reason]?.() ?? m.network_reason_other();
}

/** Whether the station can join a network of this kind: open or WPA2/WPA3 Personal. */
export function joinable(security: string): boolean {
  return security === "open" || security === "personal";
}

/** A link rate in Mbit/s, as Wi-Fi rates are told. */
export function formatRate(bitsPerSecond: number, locale: string): string {
  return m.network_rate({ rate: formatNumber(bitsPerSecond / 1_000_000, locale) });
}
