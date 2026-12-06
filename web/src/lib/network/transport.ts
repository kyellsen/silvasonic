// Whether the page reaches the station unencrypted (ADR-0048 §2.3): then a
// Wi-Fi password typed into it can be read on the way, and the form says so.
// The warning goes once the station serves HTTPS (ADR-0035); there is no
// switch for it.

/** Whether a page served with `protocol` travels unencrypted. */
export function isPlain(protocol: string): boolean {
  return protocol === "http:";
}
