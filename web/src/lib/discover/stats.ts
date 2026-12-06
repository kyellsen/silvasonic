// The figures of the statistics tab of Discover that the app derives from an
// answer of the API rather than asking for: pure, so vitest tests them.

/** Detections per hour of day, 0 to 23, summed over the dates of the heat map. */
export function hourProfile(cells: readonly { hour: number; detection_count: number }[]): number[] {
  const hours = Array.from({ length: 24 }, () => 0);
  for (const cell of cells) {
    if (Number.isInteger(cell.hour) && cell.hour >= 0 && cell.hour < 24) {
      hours[cell.hour] = (hours[cell.hour] ?? 0) + cell.detection_count;
    }
  }
  return hours;
}

/** The sum of the counts of a list; zero for an empty one. */
export function total(items: readonly { detection_count: number }[]): number {
  return items.reduce((sum, item) => sum + item.detection_count, 0);
}
