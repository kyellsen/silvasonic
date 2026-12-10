// Shared input + output digest helper for Paraglide compilation caching.
//
// The stamp lives under `.svelte-kit/` (outside `src/lib/paraglide/` so Vite or
// Paraglide directory cleanups do not erase it) and records both the input hash
// and the compiled output hash. If any Vite run (`vite dev`, `vite build`, or
// Vitest on another branch/tree) rewrites `src/lib/paraglide/`, both stamp
// invalidation and the output hash detect the drift immediately.
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { paraglideOptions } from "../paraglide.config.ts";

export const I18N_STAMP_REL = join(".svelte-kit", "paraglide-compiled-from");

function inputFiles(rootDir: string): string[] {
  const messages = readdirSync(join(rootDir, "messages"))
    .filter((name) => name.endsWith(".json"))
    .sort()
    .map((name) => join("messages", name));
  return [
    ...messages,
    join(paraglideOptions.project, "settings.json"),
    "paraglide.config.ts",
    "scripts/compile-i18n.mjs",
    "scripts/i18n-stamp.ts",
    "node_modules/@inlang/paraglide-js/package.json",
    "node_modules/@inlang/plugin-message-format/package.json",
  ];
}

export function inputDigest(rootDir: string): string {
  const hash = createHash("sha256");
  for (const relPath of inputFiles(rootDir)) {
    hash.update(`${relPath}\0`);
    hash.update(readFileSync(join(rootDir, relPath)));
    hash.update("\0");
  }
  return hash.digest("hex");
}

function collectOutputFiles(baseDir: string, relDir: string, out: string[]): void {
  const entries = readdirSync(join(baseDir, relDir), { withFileTypes: true }).sort((a, b) =>
    a.name.localeCompare(b.name),
  );
  for (const entry of entries) {
    const rel = relDir ? `${relDir}/${entry.name}` : entry.name;
    if (entry.isDirectory()) {
      collectOutputFiles(baseDir, rel, out);
    } else if (entry.isFile()) {
      out.push(rel);
    }
  }
}

export function outputDigest(rootDir: string): string | null {
  const outDir = join(rootDir, paraglideOptions.outdir);
  if (!existsSync(join(outDir, "messages.js"))) {
    return null;
  }
  const files: string[] = [];
  collectOutputFiles(outDir, "", files);
  const hash = createHash("sha256");
  for (const rel of files) {
    hash.update(`${rel}\0`);
    hash.update(readFileSync(join(outDir, rel)));
    hash.update("\0");
  }
  return hash.digest("hex");
}

export function readParaglideStamp(rootDir: string): { inputs: string; output: string } | null {
  const stampPath = join(rootDir, I18N_STAMP_REL);
  if (!existsSync(stampPath)) {
    return null;
  }
  const raw = readFileSync(stampPath, "utf8").trim();
  const sep = raw.indexOf(":");
  if (sep <= 0 || sep === raw.length - 1) {
    return null;
  }
  return { inputs: raw.slice(0, sep), output: raw.slice(sep + 1) };
}

export function writeParaglideStamp(rootDir: string, inputsHash: string, outputHash: string): void {
  const stampPath = join(rootDir, I18N_STAMP_REL);
  mkdirSync(dirname(stampPath), { recursive: true });
  writeFileSync(stampPath, `${inputsHash}:${outputHash}\n`);
}

export function invalidateParaglideStamp(rootDir: string): void {
  rmSync(join(rootDir, I18N_STAMP_REL), { force: true });
}

export function isParaglideFresh(rootDir: string): boolean {
  const stamp = readParaglideStamp(rootDir);
  if (stamp === null) {
    return false;
  }
  if (stamp.inputs !== inputDigest(rootDir)) {
    return false;
  }
  const currentOutput = outputDigest(rootDir);
  return currentOutput !== null && stamp.output === currentOutput;
}

export function paraglideFreshForVitest(
  rootDir: string,
  env: Record<string, string | undefined> = process.env,
): boolean {
  if (!env.VITEST) {
    return false;
  }
  if (env.SILVASONIC_I18N_FRESH === "1") {
    const stamp = join(rootDir, I18N_STAMP_REL);
    const messagesJs = join(rootDir, paraglideOptions.outdir, "messages.js");
    return existsSync(stamp) && existsSync(messagesJs);
  }
  return isParaglideFresh(rootDir);
}
