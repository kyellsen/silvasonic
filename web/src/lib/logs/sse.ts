// Server-Sent Events read from a response body (`text/event-stream`, WHATWG
// HTML, "Server-sent events"). The app reads the stream through the API's
// client rather than `EventSource`, so it sees the status and the problem of
// a refused stream, can call the request off, and decides itself when to
// connect again. Only `data` matters here: the log stream sends one JSON
// document per message and keeps the connection open with comments.

/** Longest text kept while waiting for the end of a line; more is dropped. */
export const MAX_PENDING_CHARS = 1_048_576;

/** Splits the text of an event stream, chunk by chunk, into the data of its messages. */
export class SseParser {
  #pending = "";
  #data: string[] = [];

  /** The data of every message the chunk completes. */
  push(chunk: string): string[] {
    const messages: string[] = [];
    const lines = (this.#pending + chunk).split("\n");
    this.#pending = lines.pop() ?? "";
    if (this.#pending.length > MAX_PENDING_CHARS) {
      // A line without an end: no message of the API is this long.
      this.#pending = "";
      this.#data = [];
    }
    for (const raw of lines) {
      const line = raw.endsWith("\r") ? raw.slice(0, -1) : raw;
      if (line === "") {
        if (this.#data.length > 0) messages.push(this.#data.join("\n"));
        this.#data = [];
      } else if (!line.startsWith(":")) {
        const colon = line.indexOf(":");
        const field = colon === -1 ? line : line.slice(0, colon);
        let value = colon === -1 ? "" : line.slice(colon + 1);
        if (value.startsWith(" ")) value = value.slice(1);
        if (field === "data") this.#data.push(value);
      }
    }
    return messages;
  }
}
