// Import boundaries between the Fleet Console and the Station app (ADR-0058 §2.3).
//
// Fleet code (`lib/fleet`, `routes/(fleet)`) may import from fleet folders and
// shared folders only; station code must never import from fleet folders.
// Every top-level folder under `src/lib/` and `src/routes/` belongs to one of
// the three sets below so a new folder cannot escape the rule silently.
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";
import { describe, expect, it } from "vitest";

const SRC_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const SOURCE_EXTS = new Set([".js", ".mjs", ".mts", ".svelte", ".ts"]);
const SKIP_DIRS = new Set(["paraglide"]);

/** Single source of truth for folder ownership under `web/src/`. */
const BOUNDARIES = {
  fleet: ["lib/fleet", "routes/(fleet)"],
  station: [
    "routes/(station)",
    "routes/login",
    "routes/setup",
    "lib/audio",
    "lib/discover",
    "lib/inspector",
    "lib/logs",
    "lib/network",
    "lib/overview",
    "lib/review",
    "lib/settings",
    "lib/species",
    "lib/spectrogram",
    "lib/station",
    "lib/timeline",
    "lib/waveform",
  ],
  shared: [
    "lib/api",
    "lib/auth",
    "lib/charts",
    "lib/components",
    "lib/format",
    "lib/i18n",
    "lib/paraglide",
    "lib/range",
    "lib/shell",
    "lib/theme",
  ],
} as const;

type Side = keyof typeof BOUNDARIES;

const SVELTE_SCRIPT_RE = /<script\b[^>]*>([\s\S]*?)<\/script>/gi;

function toPosix(filePath: string): string {
  return filePath.split(path.sep).join("/");
}

function classifyPath(srcRel: string): Side | null {
  const normalized = srcRel.replace(/^\/+/, "");
  for (const side of ["fleet", "station", "shared"] as const) {
    for (const folder of BOUNDARIES[side]) {
      if (normalized === folder || normalized.startsWith(`${folder}/`)) {
        return side;
      }
    }
  }
  // Root files directly under `src/` (`app.d.ts`), `lib/` (`lib/labels.ts`,
  // `lib/utils.ts`), or `routes/` (`+layout.svelte`, `+error.svelte`) are shared.
  if (
    !normalized.includes("/") ||
    (normalized.startsWith("lib/") && !normalized.slice(4).includes("/")) ||
    (normalized.startsWith("routes/") && !normalized.slice(7).includes("/"))
  ) {
    return "shared";
  }
  return null;
}

function extractFromScript(scriptText: string, fileName: string): string[] {
  const sf = ts.createSourceFile(fileName, scriptText, ts.ScriptTarget.Latest, true);
  const specs: string[] = [];

  function visit(node: ts.Node): void {
    if (
      (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) &&
      node.moduleSpecifier &&
      ts.isStringLiteral(node.moduleSpecifier)
    ) {
      specs.push(node.moduleSpecifier.text);
    } else if (
      ts.isImportEqualsDeclaration(node) &&
      ts.isExternalModuleReference(node.moduleReference) &&
      ts.isStringLiteral(node.moduleReference.expression)
    ) {
      specs.push(node.moduleReference.expression.text);
    } else if (
      ts.isCallExpression(node) &&
      node.expression.kind === ts.SyntaxKind.ImportKeyword &&
      node.arguments.length > 0
    ) {
      const arg = node.arguments[0];
      if (arg && (ts.isStringLiteral(arg) || ts.isNoSubstitutionTemplateLiteral(arg))) {
        specs.push(arg.text);
      }
    } else if (
      ts.isImportTypeNode(node) &&
      ts.isLiteralTypeNode(node.argument) &&
      ts.isStringLiteral(node.argument.literal)
    ) {
      specs.push(node.argument.literal.text);
    }
    ts.forEachChild(node, visit);
  }

  visit(sf);
  return specs;
}

/** Extract every static, re-exported, type, and dynamic `import()` specifier from a source file. */
function extractSpecifiers(source: string, fileRel: string): string[] {
  if (fileRel.endsWith(".svelte")) {
    const specs: string[] = [];
    for (const match of source.matchAll(SVELTE_SCRIPT_RE)) {
      if (match[1] !== undefined) {
        specs.push(...extractFromScript(match[1], `${fileRel}.ts`));
      }
    }
    return specs;
  }
  return extractFromScript(source, fileRel);
}

/** Resolve an internal `#lib/`, `$lib/`, or relative specifier to a `web/src/`-relative POSIX path. */
function resolveTarget(fromRel: string, specifier: string): string | null {
  if (specifier.startsWith("#lib/")) {
    return path.posix.normalize(`lib/${specifier.slice(5)}`);
  }
  if (specifier.startsWith("$lib/")) {
    return path.posix.normalize(`lib/${specifier.slice(5)}`);
  }
  if (specifier.startsWith(".")) {
    const baseDir = path.posix.dirname(fromRel);
    return path.posix.normalize(path.posix.join(baseDir, specifier));
  }
  return null;
}

/** Return human-readable boundary violations for `{ "lib/...": source }` entries under `web/src/`. */
function findBoundaryViolations(files: Record<string, string>): string[] {
  const violations: string[] = [];
  for (const [fromRel, source] of Object.entries(files).sort(([a], [b]) => a.localeCompare(b))) {
    const fromSide = classifyPath(fromRel);
    if (fromSide === null) {
      violations.push(`${fromRel}: unclassified folder (add to BOUNDARIES)`);
      continue;
    }
    for (const specifier of extractSpecifiers(source, fromRel)) {
      const target = resolveTarget(fromRel, specifier);
      if (target === null) continue;
      const targetSide = classifyPath(target);
      if (fromSide === "fleet" && targetSide !== "fleet" && targetSide !== "shared") {
        violations.push(`${fromRel} (fleet) must not import ${specifier} -> ${target}`);
      } else if (fromSide === "station" && targetSide === "fleet") {
        violations.push(`${fromRel} (station) must not import ${specifier} -> ${target}`);
      } else if (fromSide === "shared" && targetSide === "fleet") {
        violations.push(`${fromRel} (shared) must not import ${specifier} -> ${target}`);
      }
    }
  }
  return violations;
}

function walkSources(dir: string): Record<string, string> {
  const files: Record<string, string> = {};
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (SKIP_DIRS.has(entry.name)) continue;
      Object.assign(files, walkSources(full));
    } else if (entry.isFile() && SOURCE_EXTS.has(path.extname(entry.name))) {
      const rel = toPosix(path.relative(SRC_ROOT, full));
      if (rel === "lib/boundaries.test.ts") continue;
      files[rel] = readFileSync(full, "utf8");
    }
  }
  return files;
}

describe("web import boundaries (ADR-0058 §2.3)", () => {
  it("classifies every folder under src/lib and src/routes in one place", () => {
    const allListed = [...BOUNDARIES.fleet, ...BOUNDARIES.station, ...BOUNDARIES.shared];
    expect(new Set(allListed).size).toBe(allListed.length);

    const onDisk: string[] = [];
    for (const parent of ["lib", "routes"]) {
      for (const entry of readdirSync(path.join(SRC_ROOT, parent), { withFileTypes: true })) {
        if (entry.isDirectory()) {
          onDisk.push(`${parent}/${entry.name}`);
        }
      }
    }
    const listedSet = new Set<string>(allListed);
    const diskSet = new Set(onDisk);
    // `lib/paraglide` is generated at build/gate time and may not exist before compile-i18n.
    const missingFromBoundaries = onDisk.filter((dir) => !listedSet.has(dir));
    const staleInBoundaries = allListed.filter(
      (dir) => dir !== "lib/paraglide" && !diskSet.has(dir),
    );
    expect(missingFromBoundaries).toEqual([]);
    expect(staleInBoundaries).toEqual([]);
  });

  it("catches seeded imports in both directions, via aliases, relative paths and dynamic import()", () => {
    const seededFleetToStation = findBoundaryViolations({
      "lib/fleet/Alias.svelte":
        '<script lang="ts">\nimport StorageCard from "#lib/station/StorageCard.svelte";\n</script>',
      "routes/(fleet)/stations/+page.svelte":
        '<script lang="ts">\nimport ConfirmDialog from "../../../lib/network/ConfirmDialog.svelte";\n</script>',
      "lib/fleet/dynamic.ts":
        'export async function load() { return import("../station/forecast.ts"); }\n',
      "lib/fleet/reexport.ts": 'export { cleanupForecast } from "#lib/station/forecast.ts";\n',
    });
    expect(seededFleetToStation).toHaveLength(4);

    const seededStationToFleet = findBoundaryViolations({
      "lib/station/Alias.svelte":
        '<script lang="ts">\nimport StationCard from "#lib/fleet/StationCard.svelte";\n</script>',
      "routes/(station)/overview/+page.svelte":
        '<script lang="ts">\nimport { fleetWords } from "../../../lib/fleet/words.ts";\n</script>',
      "lib/overview/dynamic.ts":
        'export async function load() { return import("#lib/fleet/stations.ts"); }\n',
      "lib/network/rel-dynamic.ts":
        'export async function load() { return import("../fleet/tokens.ts"); }\n',
    });
    expect(seededStationToFleet).toHaveLength(4);

    const allowed = findBoundaryViolations({
      "lib/fleet/Ok.svelte":
        '<script lang="ts">\nimport Panel from "#lib/components/Panel.svelte";\nimport { fleetWords } from "./words.ts";\n</script>',
      "routes/(fleet)/stations/+page.svelte":
        '<script lang="ts">\nimport StationCard from "#lib/fleet/StationCard.svelte";\nimport { formatBytes } from "#lib/format/bytes.ts";\n</script>',
      "lib/station/Ok.svelte":
        '<script lang="ts">\nimport Panel from "#lib/components/Panel.svelte";\nimport { ARM_MS } from "#lib/components/guard.ts";\n</script>',
    });
    expect(allowed).toEqual([]);
  });

  it("catches M2 Svelte markup dynamic import(), /src/ paths, import.meta.glob, and template import()", () => {
    const seeded = findBoundaryViolations({
      "lib/fleet/Markup.svelte":
        '{#await import("#lib/station/MicrophoneForm.svelte") then m}<svelte:component this={m.default} />{/await}',
      "lib/station/Markup.svelte":
        '{#await import("#lib/fleet/StationCard.svelte") then m}<svelte:component this={m.default} />{/await}',
      "lib/fleet/AbsSrc.ts": 'export const load = () => import("/src/lib/station/forecast.ts");\n',
      "lib/fleet/Glob.ts": 'export const mods = import.meta.glob("../station/*.ts");\n',
      "lib/fleet/Template.ts":
        "export const load = (n: string) => import(`../station/$" + "{n}.ts`);\n",
    });
    expect(seeded).toHaveLength(5);
  });

  it("catches L3 transitive fleet -> shared -> station imports", () => {
    const seeded = findBoundaryViolations({
      "lib/fleet/Page.svelte":
        '<script lang="ts">\nimport { leak } from "#lib/components/z.ts";\n</script>',
      "lib/components/z.ts":
        'export { cleanupForecast as leak } from "#lib/station/forecast.ts";\n',
      "lib/station/forecast.ts": "export const cleanupForecast = () => {};\n",
    });
    expect(seeded.some((msg) => msg.includes("lib/fleet/Page.svelte"))).toBe(true);
  });

  it("enforces fleet/station import boundaries across web/src", () => {
    const violations = findBoundaryViolations(walkSources(SRC_ROOT));
    expect(violations).toEqual([]);
  });
});
