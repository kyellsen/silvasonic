// Compiles the Paraglide messages into src/lib/paraglide without a Vite run,
// with the same options as the Vite plugin (paraglide.config.ts).
//
// It compiles only when something it reads has changed: the compile takes
// about 3.5 s and `check` / `gate` runs it before svelte-check. What it reads
// is hashed (the message files, the inlang project settings, the compiler
// options, this script and the pinned compiler's version) and the hash is
// kept under `.svelte-kit/` (outside `src/lib/paraglide/` so Vite/Paraglide
// cleanups never wipe it); a missing output or another hash compiles again.
// `--force` compiles regardless.
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { compile } from "@inlang/paraglide-js";
import { paraglideOptions } from "../paraglide.config.ts";

const OUTPUT = paraglideOptions.outdir;
const STAMP = join(".svelte-kit", "paraglide-compiled-from");

function inputs() {
  const messages = readdirSync("messages")
    .filter((name) => name.endsWith(".json"))
    .sort()
    .map((name) => join("messages", name));
  return [
    ...messages,
    join(paraglideOptions.project, "settings.json"),
    "paraglide.config.ts",
    "scripts/compile-i18n.mjs",
    "node_modules/@inlang/paraglide-js/package.json",
    "node_modules/@inlang/plugin-message-format/package.json",
  ];
}

function digest() {
  const hash = createHash("sha256");
  for (const path of inputs()) {
    hash.update(`${path}\0`);
    hash.update(readFileSync(path));
    hash.update("\0");
  }
  return hash.digest("hex");
}

const wanted = digest();
const compiled =
  existsSync(STAMP) && existsSync(join(OUTPUT, "messages.js"))
    ? readFileSync(STAMP, "utf8").trim()
    : null;
if (compiled === wanted && !process.argv.includes("--force")) {
  console.log("messages unchanged since the last compile");
} else {
  await compile(paraglideOptions);
  mkdirSync(dirname(STAMP), { recursive: true });
  writeFileSync(STAMP, `${wanted}\n`);
}
