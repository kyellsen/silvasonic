// The order of the known networks is their priority, highest first; among
// networks in reach the station joins the highest (ADR-0048 §2.1). Profiles
// made by the installer or `nmcli` all have 0, so ties are the rule on a
// fresh station, and moving a network must give distinct priorities.

/** The bounds of a priority in the contract. */
export const PRIORITY = { min: -999, max: 999 } as const;

export function clampPriority(value: number): number {
  return Math.min(PRIORITY.max, Math.max(PRIORITY.min, value));
}

/**
 * The priorities that put networks of these priorities, in this order, into
 * that order: as they are where they already fall strictly; else counted
 * down by one from the top, which is at least the count less one (so the
 * last gets 0 or more) and never past the contract's bounds.
 */
export function prioritiesFor(order: { priority: number }[]): number[] {
  const kept = order.map((item) => item.priority);
  if (kept.every((value, index) => index === 0 || value < (kept[index - 1] as number))) return kept;
  const top = clampPriority(Math.max(order.length - 1, kept[0] ?? 0));
  return order.map((_, index) => clampPriority(top - index));
}
