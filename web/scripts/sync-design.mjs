// The design tokens of the product family (ADR-0036): `arbo_design`, pinned to
// a tagged release and kept as a copy in vendor/arbo-design, which
// package.json links as the package `arbo-design`.
//
//   node scripts/sync-design.mjs           fetch the pinned tag into vendor/arbo-design
//   node scripts/sync-design.mjs --check   fail if the copy differs from what was fetched
//
// Why a copy: the repository of `arbo_design` is private, and the Gateway
// image is built on the station, where no credential for it exists. The copy
// is never edited: a colour changes in `arbo_design`, a new tag is released,
// TAG below is raised and this script run again. `--check` needs no network:
// it compares the files with the checksums RELEASE.json recorded. The
// copy's README.md belongs to this repository, not to the release: the
// check leaves it out and a sync keeps it.
//
// The source is the repository on GitHub; the variable ARBO_DESIGN_SOURCE
// names another one, such as a local checkout.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join, relative, resolve } from "node:path";

const TAG = "v0.1.0";
const SOURCE = process.env.ARBO_DESIGN_SOURCE ?? "git@github.com:kyellsen/arbo_design.git";
/** What the package publishes (`files` and `exports` of its package.json). */
const PUBLISHED = ["package.json", "css"];

const web = resolve(import.meta.dirname, "..");
const vendor = join(web, "vendor/arbo-design");
const record = join(vendor, "RELEASE.json");
const note = join(vendor, "README.md");

function filesUnder(dir) {
  const found = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) found.push(...filesUnder(path));
    else if (path !== record && path !== note) found.push(path);
  }
  return found.sort();
}

function checksums() {
  const sums = {};
  for (const path of filesUnder(vendor)) {
    sums[relative(vendor, path)] = createHash("sha256").update(readFileSync(path)).digest("hex");
  }
  return sums;
}

if (process.argv.includes("--check")) {
  if (!existsSync(record)) {
    console.error(`sync-design: no ${record}; run \`pnpm run design:sync\``);
    process.exit(1);
  }
  const recorded = JSON.parse(readFileSync(record, "utf8"));
  const now = checksums();
  const names = new Set([...Object.keys(recorded.files), ...Object.keys(now)]);
  const changed = [...names].filter((name) => recorded.files[name] !== now[name]).sort();
  if (recorded.tag !== TAG || changed.length > 0) {
    if (recorded.tag !== TAG) {
      console.error(`sync-design: the copy is ${recorded.tag}, the script pins ${TAG}`);
    }
    for (const name of changed) console.error(`sync-design: ${name} differs from the release`);
    console.error("sync-design: vendor/arbo-design is not edited; run `pnpm run design:sync`");
    process.exit(1);
  }
  console.log(`sync-design: vendor/arbo-design is arbo_design ${recorded.tag}`);
} else {
  const dir = mkdtempSync(join(tmpdir(), "silvasonic-arbo-design-"));
  try {
    const git = (...args) => execFileSync("git", args, { encoding: "utf8" }).trim();
    git("clone", "--quiet", "--depth", "1", "--branch", TAG, SOURCE, dir);
    const commit = git("-C", dir, "rev-parse", "HEAD");
    const kept = existsSync(note) ? readFileSync(note) : null;
    rmSync(vendor, { recursive: true, force: true });
    mkdirSync(vendor, { recursive: true });
    if (kept !== null) writeFileSync(note, kept);
    for (const name of PUBLISHED) cpSync(join(dir, name), join(vendor, name), { recursive: true });
    const release = { package: "arbo-design", tag: TAG, commit, files: checksums() };
    writeFileSync(record, `${JSON.stringify(release, null, 2)}\n`);
    console.log(`sync-design: wrote arbo_design ${TAG} (${commit.slice(0, 7)}) to ${vendor}`);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
