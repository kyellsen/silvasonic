// How long the log panel waits before it connects again: longer after each
// attempt that failed, so a station whose log source is down is asked a few
// times a minute rather than in a fixed loop, and at least as long as the
// station itself asks for (`Retry-After`).

/** The waits in seconds, one per failed attempt; the last one repeats. */
export const BACKOFF_S: readonly number[] = [1, 2, 5, 10, 30];

/** The seconds to wait before attempt `attempt + 1`: the backoff, or the station's wait if longer. */
export function reconnectDelay(attempt: number, minimum = 0): number {
  const step = BACKOFF_S[Math.min(Math.max(attempt, 0), BACKOFF_S.length - 1)] ?? 30;
  return Math.max(step, minimum);
}
