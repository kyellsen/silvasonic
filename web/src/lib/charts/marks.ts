// Moving through the marks of a chart by keyboard (web_interface_shell.md §9:
// bars, cells and dots that open the inspector are reachable without a
// pointer). The marks are numbered row by row; a bar chart is one row.

/** The mark a key moves to from `index`, or null when the key does not move. */
export function moveMark(
  key: string,
  index: number,
  count: number,
  columns: number,
): number | null {
  if (count <= 0) return null;
  const last = count - 1;
  const clamp = (value: number): number => Math.min(last, Math.max(0, value));
  switch (key) {
    case "ArrowRight":
      return clamp(index + 1);
    case "ArrowLeft":
      return clamp(index - 1);
    case "ArrowDown":
      return index + columns <= last ? index + columns : index;
    case "ArrowUp":
      return index - columns >= 0 ? index - columns : index;
    case "Home":
      return 0;
    case "End":
      return last;
    default:
      return null;
  }
}
