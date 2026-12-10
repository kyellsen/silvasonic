// Text mapping for the Overview's Upload tile (`GET /sync`): never claims
// "up to date" while recordings wait in the queue or without an archive.
import type { Schemas } from "#lib/api/client.ts";
import { formatNumber } from "#lib/format/number.ts";
import { formatRelative } from "#lib/format/time.ts";
import { reportedLabel, syncStateLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";

export interface UploadTileText {
  /** Large value: pending count when an archive is set, else the state word. */
  value: string;
  /** Short state word paired with `StateDot` in the tile badge. */
  badge: string;
  /** Subtitle line for queue and state, or null when nothing else applies. */
  detail: string | null;
  /** Relative time of the last successful upload, or null when none exists. */
  lastSuccess: string | null;
}

/**
 * Resolves the state word for `SyncStatus` without ever returning "Up to date"
 * while files are waiting or when no archive is set.
 */
function resolveWords(data: Schemas["SyncStatus"]): { statusWord: string; badgeWord: string } {
  const { state, target_state, pending_count } = data;
  if (state === "idle") {
    if (target_state === "set" && pending_count === 0) {
      const label = syncStateLabel("idle");
      return { statusWord: label, badgeWord: label };
    }
    if (pending_count !== null && pending_count > 0) {
      const waiting = m.overview_upload_waiting();
      return { statusWord: waiting, badgeWord: waiting };
    }
    if (target_state === "off") {
      const label = syncStateLabel("disabled");
      return { statusWord: label, badgeWord: label };
    }
    if (target_state === "no_target") {
      const label = syncStateLabel("unconfigured");
      return { statusWord: label, badgeWord: label };
    }
    const unknown = m.overview_state_unknown();
    return { statusWord: unknown, badgeWord: unknown };
  }
  if (state === "waiting_for_window") {
    return {
      statusWord: syncStateLabel("waiting_for_window"),
      badgeWord: m.overview_upload_window(),
    };
  }
  const label = syncStateLabel(state);
  return { statusWord: label, badgeWord: label };
}

/** Maps a `SyncStatus` answer into every line shown on the Overview's Upload tile. */
export function uploadTileText(
  data: Schemas["SyncStatus"],
  { locale, now, stale }: { locale: string; now: Date; stale: boolean },
): UploadTileText {
  const { statusWord, badgeWord } = resolveWords(data);
  const badge = stale ? m.overview_state_stale() : badgeWord;
  const lastSuccess = data.last_success_at
    ? `${m.sync_last_success()}: ${formatRelative(new Date(data.last_success_at), now, locale)}`
    : null;

  if (data.pending_count === null) {
    return {
      value: statusWord,
      badge,
      detail: stale ? reportedLabel(m.status_upload(), true) : null,
      lastSuccess,
    };
  }

  const detailText = data.pending_count > 0 ? `${m.sync_pending()} · ${statusWord}` : statusWord;

  return {
    value: formatNumber(data.pending_count, locale),
    badge,
    detail: reportedLabel(detailText, stale),
    lastSuccess,
  };
}
