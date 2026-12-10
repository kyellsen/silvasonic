import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const WEB_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const SKIP_DIRS = new Set([".svelte-kit", "build", "node_modules", "paraglide", "test-results"]);
const SKIP_FILES = new Set([
  "fleet-schema.d.ts",
  "fixture-addresses.test.ts",
  "pnpm-lock.yaml",
  "schema.d.ts",
]);
const TEXT_EXTS = new Set([
  ".html",
  ".js",
  ".json",
  ".md",
  ".mjs",
  ".mts",
  ".svelte",
  ".ts",
  ".yaml",
  ".yml",
]);

const PRIVATE_IPV4 =
  /\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|169\.254\.\d{1,3}\.\d{1,3}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})\b/g;
const PRIVATE_IPV6 =
  /(?<![0-9a-f:])(?:f[cd][0-9a-f]{2}|fe[89ab][0-9a-f]):(?:[0-9a-f]{0,4}:)+[0-9a-f]{0,4}(?![0-9a-z:])/gi;

function walk(dir: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.isDirectory()) {
      if (!SKIP_DIRS.has(entry.name)) out.push(...walk(path.join(dir, entry.name)));
    } else if (
      entry.isFile() &&
      !SKIP_FILES.has(entry.name) &&
      TEXT_EXTS.has(path.extname(entry.name))
    ) {
      out.push(path.join(dir, entry.name));
    }
  }
  return out;
}

function findPrivateAddresses(text: string): string[] {
  const hits: string[] = [];
  for (const regex of [PRIVATE_IPV4, PRIVATE_IPV6]) {
    for (const match of text.matchAll(regex)) {
      hits.push(match[0]);
    }
  }
  return hits;
}

describe("public fixture addresses (RFC 5737 / RFC 3849)", () => {
  it("catches private IPv6 addresses ending in :: and link-local ranges while allowing RFC 3849", () => {
    for (const sample of [
      "fd00::",
      "fe80::",
      "fc00::",
      "fd00::/48",
      "fe90::1",
      "fd00::1",
      'address: "fd00::"',
      "http://[fe80::]/api",
    ]) {
      expect(findPrivateAddresses(sample), sample).not.toEqual([]);
    }
    for (const allowed of [
      "2001:db8::1",
      "2001:db8:fd00::1",
      "192.0.2.40",
      "198.51.100.42",
      "203.0.113.7",
    ]) {
      expect(findPrivateAddresses(allowed), allowed).toEqual([]);
    }
  });

  it("uses documentation ranges rather than private LAN addresses anywhere in web/", () => {
    const findings: string[] = [];
    for (const file of walk(WEB_ROOT)) {
      const rel = path.relative(WEB_ROOT, file);
      const lines = readFileSync(file, "utf8").split("\n");
      lines.forEach((line, index) => {
        for (const hit of findPrivateAddresses(line)) {
          findings.push(`${rel}:${index + 1}: ${hit}`);
        }
      });
    }
    expect(findings).toEqual([]);
  });
});
