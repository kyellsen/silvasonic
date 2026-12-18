// Pure resolution for the Console's phone head (web_interface_shell.md §7,
// §10): whether the current Console page has a parent to go back to and which
// title it shows beside the back button or logo tile.

export interface ConsoleHeadState {
  /** Parent path when the page sits below the stations list, else null. */
  parentHref: string | null;
  /** Visible title in the phone head. */
  title: string;
}

const STATION_DETAIL_ROUTE = "/(fleet)/stations/[station_id]";

/** Resolves parent link and visible title for the Console's phone head. */
export function consoleHeadFor(
  routeId: string | null | undefined,
  detailTitle: string | null | undefined,
  stationsTitle: string,
): ConsoleHeadState {
  if (routeId === STATION_DETAIL_ROUTE) {
    const trimmed = detailTitle?.trim() ?? "";
    return {
      parentHref: "/stations",
      title: trimmed.length > 0 ? trimmed : stationsTitle,
    };
  }
  return {
    parentHref: null,
    title: stationsTitle,
  };
}
