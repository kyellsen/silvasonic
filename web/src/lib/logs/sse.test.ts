import { describe, expect, it } from "vitest";
import { reconnectDelay } from "./backoff.ts";
import { MAX_PENDING_CHARS, SseParser } from "./sse.ts";

describe("SseParser", () => {
  it("returns the data of each message and skips comments", () => {
    const parser = new SseParser();
    expect(
      parser.push(': stream open\n\ndata: {"a":1}\n\n: heartbeat\n\ndata: {"b":2}\n\n'),
    ).toEqual(['{"a":1}', '{"b":2}']);
  });

  it("joins a message split across chunks, mid-line and between the lines", () => {
    const parser = new SseParser();
    expect(parser.push("da")).toEqual([]);
    expect(parser.push('ta: {"a"')).toEqual([]);
    expect(parser.push(":1}\n")).toEqual([]);
    expect(parser.push("\n")).toEqual(['{"a":1}']);
  });

  it("reads CRLF line ends, data lines without a space, and several data lines", () => {
    const parser = new SseParser();
    expect(parser.push("data:one\r\ndata: two\r\n\r\n")).toEqual(["one\ntwo"]);
  });

  it("ignores other fields and a blank line without data", () => {
    const parser = new SseParser();
    expect(parser.push("event: log\nid: 7\nretry: 1000\n\n\n")).toEqual([]);
    expect(parser.push("event: log\ndata: x\n\n")).toEqual(["x"]);
  });

  it("drops a line that never ends rather than holding it without bound", () => {
    const parser = new SseParser();
    expect(parser.push(`data: ${"x".repeat(MAX_PENDING_CHARS + 1)}`)).toEqual([]);
    expect(parser.push("\n\ndata: next\n\n")).toEqual(["next"]);
  });
});

describe("reconnectDelay", () => {
  it("grows with each failed attempt and stays at its longest wait", () => {
    expect([0, 1, 2, 3, 4, 5, 50].map((attempt) => reconnectDelay(attempt))).toEqual([
      1, 2, 5, 10, 30, 30, 30,
    ]);
  });

  it("waits at least as long as the station asks", () => {
    expect(reconnectDelay(0, 5)).toBe(5);
    expect(reconnectDelay(4, 5)).toBe(30);
  });
});
