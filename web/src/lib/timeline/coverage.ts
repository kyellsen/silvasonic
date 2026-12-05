// How much of each hour or day every microphone recorded
// (`GET /stats/recordings/coverage`), as a grid: a row per microphone, a
// column per bucket of the time range. A dataset is only as good as its
// coverage, so a gap is a state of its own, not a paler shade.
import type { Schemas } from "#lib/api/client.ts";
import { bucketStarts } from "#lib/overview/buckets.ts";
import type { TimeWindow } from "#lib/range/range.ts";

type Item = Schemas["RecordingCoverage"]["items"][number];

/**
 * - `complete`: recorded without a gap.
 * - `gaps`: recorded, with at least one gap.
 * - `none`: the microphone should have recorded and did not.
 * - `idle`: nothing was expected (not enrolled, switched off, or before the station existed).
 */
export type CoverageState = "complete" | "gaps" | "none" | "idle";

export interface CoverageCell {
  window: TimeWindow;
  microphoneId: string;
  recordedS: number;
  expectedS: number;
  gapCount: number;
  state: CoverageState;
}

export interface CoverageGrid {
  /** The start of every column. */
  starts: Date[];
  /** A row per microphone that was expected to record in the range. */
  rows: { microphoneId: string; cells: CoverageCell[] }[];
}

function stateOf(item: Item | undefined): CoverageState {
  if (!item || item.expected_s <= 0) return "idle";
  if (item.recorded_s <= 0) return "none";
  return item.gap_count > 0 ? "gaps" : "complete";
}

/**
 * The grid of a coverage answer. `microphoneIds` gives the order of the rows
 * (the station's); a microphone of the answer that is not among them follows.
 */
export function coverageGrid(
  items: Item[],
  microphoneIds: string[],
  window: TimeWindow,
  bucket: "hour" | "day",
  zone: string,
): CoverageGrid {
  const starts = bucketStarts(window, bucket, zone);
  const byCell = new Map(
    items.map((item) => [`${item.microphone_id}|${new Date(item.start).getTime()}`, item]),
  );
  const expected = new Set(items.map((item) => item.microphone_id));
  const order = [
    ...microphoneIds.filter((id) => expected.has(id)),
    ...[...expected].filter((id) => !microphoneIds.includes(id)),
  ];
  const rows = order.map((microphoneId) => ({
    microphoneId,
    cells: starts.map((start, index): CoverageCell => {
      const item = byCell.get(`${microphoneId}|${start.getTime()}`);
      return {
        window: { from: start, to: starts[index + 1] ?? window.to },
        microphoneId,
        recordedS: item?.recorded_s ?? 0,
        expectedS: item?.expected_s ?? 0,
        gapCount: item?.gap_count ?? 0,
        state: stateOf(item),
      };
    }),
  }));
  return { starts, rows };
}

/** The share of the expected time that was recorded, 0 to 100, or null where nothing was expected. */
export function coveragePercent(
  cell: Pick<CoverageCell, "recordedS" | "expectedS">,
): number | null {
  if (cell.expectedS <= 0) return null;
  return Math.min(100, (cell.recordedS / cell.expectedS) * 100);
}
