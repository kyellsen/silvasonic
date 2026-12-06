<script lang="ts">
// Station › Storage and Sync: the upload to the archive (`GET /sync`). What
// it says depends on whether an archive exists (`target_state`): switched
// off, on without a target, or set, and only then is there a queue and a
// budget to show. The budget only warns; it never holds an upload back.
import CloudOff from "@lucide/svelte/icons/cloud-off";
import type { Schemas } from "#lib/api/client.ts";
import EmptyState from "#lib/components/EmptyState.svelte";
import Facts from "#lib/components/Facts.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import StateDot from "#lib/components/StateDot.svelte";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatNumber } from "#lib/format/number.ts";
import { formatDate, formatDateTime } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  budgetPhaseLabel,
  reportedLabel,
  syncStateLabel,
  syncTargetLabel,
  type Tone,
} from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";

const TONES: Record<string, Tone> = {
  idle: "success",
  uploading: "success",
  waiting_for_window: "neutral",
  failing: "danger",
};

function when(time: string | null | undefined): string | null {
  return time ? formatDateTime(new Date(time), i18n.locale, range.zone) : null;
}

/** A day of the budget (`2026-12-06`, UTC). */
function day(value: string | null): string | null {
  return value ? formatDate(new Date(`${value}T00:00:00Z`), i18n.locale, "UTC") : null;
}

function size(value: number | null): string | null {
  return value === null ? null : formatBytes(value, i18n.locale);
}

/** The budget's rows; none while no budget is set. */
function budgetRows(archive: Schemas["SyncArchive"] | undefined) {
  if (!archive || archive.phase === "none") return [];
  const budget = size(archive.budget_bytes);
  const start = day(archive.budget_start);
  const end = day(archive.budget_end);
  return [
    { term: m.sync_budget(), value: budgetPhaseLabel(archive.phase) },
    {
      term: m.sync_budget_used(),
      value:
        budget === null
          ? null
          : m.sync_budget_used_of({ used: formatBytes(archive.used_bytes, i18n.locale), budget }),
    },
    { term: m.sync_budget_allowance(), value: size(archive.allowance_bytes) },
    { term: m.sync_budget_period(), value: start && end ? `${start}\u2013${end}` : null },
    { term: m.sync_budget_runs_out(), value: day(archive.exhausted_on) },
  ];
}

/** The target has not been reached since the last upload that worked. */
function unreachableSince(
  connectionError: string | null | undefined,
  success: string | null | undefined,
): string | null {
  if (!connectionError) return null;
  if (success && new Date(success).getTime() >= new Date(connectionError).getTime()) return null;
  return when(connectionError);
}
</script>

<Panel title={m.sync_title()} follows="now" class="lg:col-span-2">
  <QueryView
    state={station.sync.state}
    lines={3}
    unavailable={{ title: m.sync_unavailable_title(), text: m.sync_unavailable_text() }}
  >
    {#snippet children(data, stale)}
      <div data-testid="sync" data-target={data.target_state}>
        {#if data.target_state === "off"}
          <EmptyState
            kind="empty"
            icon={CloudOff}
            title={m.sync_off_title()}
            text={m.sync_off_text()}
          />
        {:else if data.target_state === "no_target"}
          <EmptyState
            kind="empty"
            icon={CloudOff}
            title={m.sync_no_target_title()}
            text={m.sync_no_target_text()}
          />
        {:else}
          <p class="flex items-center gap-2 text-base font-medium">
            <StateDot tone={stale ? "unknown" : (TONES[data.state] ?? "unknown")} />
            {reportedLabel(syncStateLabel(data.state), stale !== null)}
          </p>
          <div class="mt-2 grid gap-x-8 lg:grid-cols-2">
            <Facts
              rows={[
                {
                  term: m.sync_pending(),
                  value:
                    data.pending_count === null
                      ? null
                      : formatNumber(data.pending_count, i18n.locale),
                },
                {
                  term: m.sync_pending_size(),
                  value:
                    data.pending_bytes === null || data.pending_bytes === undefined
                      ? null
                      : formatBytes(data.pending_bytes, i18n.locale),
                },
                { term: m.sync_last_success(), value: when(data.last_success_at) },
                {
                  term: m.sync_unreachable_since(),
                  value: unreachableSince(data.last_connection_error_at, data.last_success_at),
                },
                {
                  term: m.sync_last_error(),
                  value: data.last_error?.message
                    ? data.last_error.time
                      ? m.sync_error_at({
                          time: when(data.last_error.time) ?? "",
                          message: data.last_error.message,
                        })
                      : data.last_error.message
                    : null,
                },
              ]}
            />
            <Facts
              rows={[
                {
                  term: m.sync_target(),
                  value: data.target ? syncTargetLabel(data.target.type) : null,
                },
                { term: m.sync_target_url(), value: data.target?.url },
                { term: m.sync_target_path(), value: data.target?.path },
                { term: m.sync_target_user(), value: data.target?.username },
              ]}
            />
            {#if budgetRows(data.archive).length > 0}
              <div data-testid="sync-budget">
                <Facts rows={budgetRows(data.archive)} />
              </div>
            {/if}
          </div>
        {/if}
      </div>
    {/snippet}
  </QueryView>
</Panel>
