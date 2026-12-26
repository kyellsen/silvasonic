// Import boundaries between the Fleet Console and the Station app (ADR-0058 §2.3)
// and typed-client boundary enforcement for `web/src` (ADR-0032).
//
// 1. Fleet code (`lib/fleet`, `routes/(fleet)`) may import from fleet folders
//    and shared folders only — directly or transitively — and never reaches
//    station code. Station code and shared code must never import from fleet
//    folders. Shared-to-station edges are ratcheted in a shrinking exception list.
// 2. Every `.ts`, `.js`, and `.svelte` file (both `<script>` and Svelte markup)
//    is parsed via TypeScript / `svelte/compiler`, catching static imports,
//    re-exports, dynamic `import()`, `import.meta.glob()`, `/src/` paths, and
//    template/non-literal dynamic imports.
// 3. `fetch`, `/api/v1`, and `API_BASE` may appear in non-test code under
//    `web/src` only in `TYPED_CLIENT_ALLOWLIST`, each with its reason.
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { parse as parseSvelte } from "svelte/compiler";
import ts from "typescript";
import { beforeAll, describe, expect, it } from "vitest";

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
type TypedClientToken = "fetch" | "/api/v1" | "API_BASE";

/**
 * Existing `shared -> station` imports (ratchet: may only shrink).
 * Fleet code reaches none of these files (enforced transitively below).
 */
const SHARED_TO_STATION_EXCEPTIONS: Record<string, { targets: readonly string[]; reason: string }> =
  {
    "lib/components/DetectionRow.svelte": {
      targets: [
        "lib/review/ReviewBadge.svelte",
        "lib/review/updates.svelte.ts",
        "lib/species/name.ts",
        "lib/species/picture.svelte.ts",
      ],
      reason: "station detection list row shared across station views; unreachable from fleet",
    },
    "lib/components/SpeciesPicture.svelte": {
      targets: ["lib/species/category-icon.ts", "lib/species/picture.svelte.ts"],
      reason: "station species portrait helper; unreachable from fleet",
    },
    "lib/shell/Notifications.svelte": {
      targets: ["lib/overview/alerts.ts"],
      reason: "station top-bar alert popover; unreachable from fleet",
    },
    "lib/shell/selection.svelte.ts": {
      targets: ["lib/timeline/coverage.ts"],
      reason: "station timeline selection state; unreachable from fleet",
    },
  };

/**
 * Non-test files under `web/src` permitted to reference `fetch`, `/api/v1`, or
 * `API_BASE`, each with its reason. Every entry is ratcheted: unused tokens fail.
 */
const TYPED_CLIENT_ALLOWLIST: Record<
  string,
  { tokens: readonly TypedClientToken[]; reason: string }
> = {
  "lib/api/client.ts": {
    tokens: ["/api/v1", "API_BASE"],
    reason: "defines API_BASE and constructs the typed openapi-fetch Station/Fleet clients",
  },
  "lib/audio/time-expansion.ts": {
    tokens: ["fetch"],
    reason: "default fetch implementation for API-issued FLAC byte-range audio URLs",
  },
  "lib/discover/export.ts": {
    tokens: ["API_BASE"],
    reason: "builds browser download href URL for /detections/export",
  },
  "lib/species/picture.svelte.ts": {
    tokens: ["API_BASE"],
    reason: "builds <img src> URL for /species/{id}/image portraits",
  },
  "lib/timeline/audio.ts": {
    tokens: ["fetch"],
    reason: "default fetch implementation for API-issued timeline audio media URLs",
  },
  "lib/waveform/read.ts": {
    tokens: ["fetch"],
    reason: "fetches API-issued binary waveform media URLs",
  },
};

interface ExtractedImports {
  specifiers: string[];
  globPatterns: string[];
  nonLiteralImports: string[];
}

function toPosix(filePath: string): string {
  return filePath.split(path.sep).join("/");
}

function isTestFile(rel: string): boolean {
  return /\.(?:test|spec)\.[cm]?[jt]s$/.test(rel) || rel.endsWith(".d.ts");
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

function staticGlobPrefix(pattern: string): string {
  const idx = pattern.search(/[*?[{]/);
  return idx === -1 ? pattern : pattern.slice(0, idx);
}

const ALL_CLASSIFIED_FOLDERS: readonly string[] = [
  ...BOUNDARIES.fleet,
  ...BOUNDARIES.station,
  ...BOUNDARIES.shared,
];

function isPrefixAboveClassifiedFolder(prefix: string): boolean {
  const clean = prefix.replace(/^\/+/, "").replace(/\/+$/, "");
  if (clean === "" || clean === ".") return true;
  if (ALL_CLASSIFIED_FOLDERS.some((folder) => clean === folder || clean.startsWith(`${folder}/`))) {
    return false;
  }
  return ALL_CLASSIFIED_FOLDERS.some((folder) => folder.startsWith(`${clean}/`));
}

function expandBraces(pattern: string): string[] {
  const match = pattern.match(/\{([^{}]+)\}/);
  if (!match || match.index === undefined) return [pattern];
  const before = pattern.slice(0, match.index);
  const after = pattern.slice(match.index + match[0].length);
  const options = (match[1] ?? "").split(",");
  const results: string[] = [];
  for (const option of options) {
    for (const expanded of expandBraces(`${before}${option}${after}`)) {
      results.push(expanded);
      if (results.length >= 64) return results;
    }
  }
  return results;
}

function globToRegExp(glob: string): RegExp {
  let regex = "^";
  for (let i = 0; i < glob.length; i += 1) {
    const ch = glob[i] ?? "";
    if (ch === "*" && glob[i + 1] === "*") {
      if (glob[i + 2] === "/") {
        regex += "(?:.*/)?";
        i += 2;
      } else {
        regex += ".*";
        i += 1;
      }
    } else if (ch === "*") {
      regex += "[^/]*";
    } else if (ch === "?") {
      regex += "[^/]";
    } else if ("\\^$.|+()[]{}".includes(ch)) {
      regex += `\\${ch}`;
    } else {
      regex += ch;
    }
  }
  regex += "$";
  return new RegExp(regex);
}

const GLOBAL_FETCH_OBJECTS = new Set(["globalThis", "window", "self"]);
const WHOLE_TREE_TIMEOUT_MS = 30_000;

let cachedRepoSources: Record<string, string> | null = null;
function getRepoSources(): Record<string, string> {
  if (cachedRepoSources === null) {
    cachedRepoSources = walkSources(SRC_ROOT);
  }
  return cachedRepoSources;
}

const tsAstCache = new Map<string, ts.SourceFile>();
function getTsAst(source: string, fileName: string): ts.SourceFile {
  const key = `${fileName}\0${source}`;
  const cached = tsAstCache.get(key);
  if (cached) return cached;
  const sf = ts.createSourceFile(fileName, source, ts.ScriptTarget.Latest, true);
  tsAstCache.set(key, sf);
  return sf;
}

function extractFromTsScript(scriptText: string, fileName: string): ExtractedImports {
  const sf = getTsAst(scriptText, fileName);
  const specifiers: string[] = [];
  const globPatterns: string[] = [];
  const nonLiteralImports: string[] = [];

  function recordGlobArg(arg: ts.Expression): void {
    if (ts.isStringLiteral(arg) || ts.isNoSubstitutionTemplateLiteral(arg)) {
      globPatterns.push(arg.text);
    } else if (ts.isArrayLiteralExpression(arg)) {
      for (const el of arg.elements) {
        if (ts.isStringLiteral(el) || ts.isNoSubstitutionTemplateLiteral(el)) {
          globPatterns.push(el.text);
        } else {
          nonLiteralImports.push(`non-literal import.meta.glob(${el.getText(sf)})`);
        }
      }
    } else {
      nonLiteralImports.push(`non-literal import.meta.glob(${arg.getText(sf)})`);
    }
  }

  function visit(node: ts.Node): void {
    if (
      (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) &&
      node.moduleSpecifier &&
      ts.isStringLiteral(node.moduleSpecifier)
    ) {
      specifiers.push(node.moduleSpecifier.text);
    } else if (
      ts.isImportEqualsDeclaration(node) &&
      ts.isExternalModuleReference(node.moduleReference) &&
      ts.isStringLiteral(node.moduleReference.expression)
    ) {
      specifiers.push(node.moduleReference.expression.text);
    } else if (
      ts.isCallExpression(node) &&
      node.expression.kind === ts.SyntaxKind.ImportKeyword &&
      node.arguments.length > 0
    ) {
      const arg = node.arguments[0];
      if (!arg) return;
      if (ts.isStringLiteral(arg) || ts.isNoSubstitutionTemplateLiteral(arg)) {
        specifiers.push(arg.text);
      } else if (ts.isTemplateExpression(arg)) {
        const prefix = arg.head.text;
        if (prefix) specifiers.push(prefix);
        nonLiteralImports.push(`non-literal dynamic import(${arg.getText(sf)})`);
      } else {
        nonLiteralImports.push(`non-literal dynamic import(${arg.getText(sf)})`);
      }
    } else if (
      ts.isCallExpression(node) &&
      ts.isPropertyAccessExpression(node.expression) &&
      node.expression.name.text === "glob" &&
      ts.isMetaProperty(node.expression.expression) &&
      node.expression.expression.keywordToken === ts.SyntaxKind.ImportKeyword &&
      node.arguments.length > 0
    ) {
      const arg = node.arguments[0];
      if (arg) recordGlobArg(arg);
    } else if (
      ts.isImportTypeNode(node) &&
      ts.isLiteralTypeNode(node.argument) &&
      ts.isStringLiteral(node.argument.literal)
    ) {
      specifiers.push(node.argument.literal.text);
    }
    ts.forEachChild(node, visit);
  }

  visit(sf);
  return { specifiers, globPatterns, nonLiteralImports };
}

function walkEstree(node: unknown, visitor: (n: Record<string, unknown>) => void): void {
  if (!node || typeof node !== "object") return;
  if (Array.isArray(node)) {
    for (const item of node) walkEstree(item, visitor);
    return;
  }
  const rec = node as Record<string, unknown>;
  if (typeof rec.type === "string") {
    visitor(rec);
  }
  for (const [key, value] of Object.entries(rec)) {
    if (key === "loc" || key === "start" || key === "end") continue;
    if (value && typeof value === "object") {
      walkEstree(value, visitor);
    }
  }
}

const svelteAstCache = new Map<string, ReturnType<typeof parseSvelte>>();

function getSvelteAst(source: string, fileRel: string): ReturnType<typeof parseSvelte> {
  const key = `${fileRel}\0${source}`;
  const cached = svelteAstCache.get(key);
  if (cached) return cached;
  const ast = parseSvelte(source, { filename: fileRel, modern: true });
  svelteAstCache.set(key, ast);
  return ast;
}

function extractFromSvelte(source: string, fileRel: string): ExtractedImports {
  const ast = getSvelteAst(source, fileRel);
  const specifiers: string[] = [];
  const globPatterns: string[] = [];
  const nonLiteralImports: string[] = [];

  function recordEstreeGlobArg(arg: Record<string, unknown>): void {
    if (arg.type === "Literal" && typeof arg.value === "string") {
      globPatterns.push(arg.value);
    } else if (arg.type === "ArrayExpression" && Array.isArray(arg.elements)) {
      for (const el of arg.elements) {
        const elRec = el as Record<string, unknown> | null;
        if (elRec?.type === "Literal" && typeof elRec.value === "string") {
          globPatterns.push(elRec.value);
        } else {
          nonLiteralImports.push("non-literal import.meta.glob(...)");
        }
      }
    } else {
      nonLiteralImports.push("non-literal import.meta.glob(...)");
    }
  }

  walkEstree(ast, (node) => {
    const type = node.type;
    if (
      type === "ImportDeclaration" ||
      type === "ExportNamedDeclaration" ||
      type === "ExportAllDeclaration"
    ) {
      const src = node.source as Record<string, unknown> | null | undefined;
      if (src?.type === "Literal" && typeof src.value === "string") {
        specifiers.push(src.value);
      }
    } else if (type === "ImportExpression") {
      const src = node.source as Record<string, unknown> | null | undefined;
      if (src?.type === "Literal" && typeof src.value === "string") {
        specifiers.push(src.value);
      } else if (src?.type === "TemplateLiteral" && Array.isArray(src.quasis)) {
        const quasis = src.quasis as Record<string, unknown>[];
        const exprs = Array.isArray(src.expressions) ? src.expressions : [];
        const firstVal = (quasis[0]?.value ?? {}) as Record<string, unknown>;
        const head =
          typeof firstVal.cooked === "string"
            ? firstVal.cooked
            : typeof firstVal.raw === "string"
              ? firstVal.raw
              : "";
        if (exprs.length === 0) {
          specifiers.push(head);
        } else {
          if (head) specifiers.push(head);
          nonLiteralImports.push(`non-literal dynamic import(\`${head}...\`)`);
        }
      } else {
        nonLiteralImports.push("non-literal dynamic import(...)");
      }
    } else if (type === "CallExpression") {
      const callee = node.callee as Record<string, unknown> | undefined;
      if (
        callee?.type === "MemberExpression" &&
        (callee.property as Record<string, unknown> | undefined)?.name === "glob" &&
        (callee.object as Record<string, unknown> | undefined)?.type === "MetaProperty"
      ) {
        const args = node.arguments as Record<string, unknown>[] | undefined;
        if (args?.[0]) recordEstreeGlobArg(args[0]);
      }
    } else if (type === "TSImportType") {
      const arg = node.argument as Record<string, unknown> | undefined;
      const literal = arg?.literal as Record<string, unknown> | undefined;
      if (literal?.type === "Literal" && typeof literal.value === "string") {
        specifiers.push(literal.value);
      }
    }
  });

  return { specifiers, globPatterns, nonLiteralImports };
}

/** Extract every static, re-exported, type, glob, and dynamic `import()` specifier from a source file. */
function extractImports(source: string, fileRel: string): ExtractedImports {
  if (fileRel.endsWith(".svelte")) {
    return extractFromSvelte(source, fileRel);
  }
  return extractFromTsScript(source, fileRel);
}

/** Resolve an internal `#lib/`, `$lib/`, `/src/`, or relative specifier to a `web/src/`-relative POSIX path. */
function resolveTarget(fromRel: string, specifier: string): string | null {
  if (specifier.startsWith("#lib/")) {
    return path.posix.normalize(`lib/${specifier.slice(5)}`);
  }
  if (specifier.startsWith("$lib/")) {
    return path.posix.normalize(`lib/${specifier.slice(5)}`);
  }
  if (specifier.startsWith("/src/")) {
    return path.posix.normalize(specifier.slice(5));
  }
  if (specifier.startsWith(".")) {
    const baseDir = path.posix.dirname(fromRel);
    return path.posix.normalize(path.posix.join(baseDir, specifier));
  }
  return null;
}

function resolveKnownFile(target: string, knownFiles: Set<string>): string | null {
  if (knownFiles.has(target)) return target;
  for (const ext of [".ts", ".svelte", ".js", ".mjs", ".mts", "/index.ts", "/index.js"]) {
    const candidate = `${target}${ext}`;
    if (knownFiles.has(candidate)) return candidate;
  }
  return null;
}

/** Return human-readable boundary violations for `{ "lib/...": source }` entries under `web/src/`. */
function findBoundaryViolations(
  files: Record<string, string>,
  sharedToStationExceptions: Record<
    string,
    { targets: readonly string[]; reason: string }
  > = SHARED_TO_STATION_EXCEPTIONS,
): { violations: string[]; staleSharedExceptions: string[] } {
  const violations: string[] = [];
  const knownFiles = new Set(Object.keys(files));
  const adjacency = new Map<string, Set<string>>();
  const matchedSharedExceptions = new Set<string>();

  for (const [fromRel, source] of Object.entries(files).sort(([a], [b]) => a.localeCompare(b))) {
    const fromSide = classifyPath(fromRel);
    if (fromSide === null) {
      violations.push(`${fromRel}: unclassified folder (add to BOUNDARIES)`);
      continue;
    }
    const { specifiers, globPatterns, nonLiteralImports } = extractImports(source, fromRel);
    const seenNonLiteral = new Set<string>();
    const targets = new Set<string>();

    function checkResolvedTarget(specifier: string, resolvedFile: string): void {
      targets.add(resolvedFile);
      const targetSide = classifyPath(resolvedFile);

      if (fromSide === "fleet" && targetSide !== "fleet" && targetSide !== "shared") {
        violations.push(`${fromRel} (fleet) must not import ${specifier} -> ${resolvedFile}`);
        seenNonLiteral.add(specifier);
      } else if (fromSide === "station" && targetSide === "fleet") {
        violations.push(`${fromRel} (station) must not import ${specifier} -> ${resolvedFile}`);
        seenNonLiteral.add(specifier);
      } else if (fromSide === "shared" && targetSide === "fleet") {
        violations.push(`${fromRel} (shared) must not import ${specifier} -> ${resolvedFile}`);
        seenNonLiteral.add(specifier);
      } else if (fromSide === "shared" && targetSide === "station") {
        const allowed = sharedToStationExceptions[fromRel];
        if (allowed?.targets.includes(resolvedFile)) {
          matchedSharedExceptions.add(`${fromRel} -> ${resolvedFile}`);
        } else {
          violations.push(
            `${fromRel} (shared) must not import station module ${specifier} -> ${resolvedFile}`,
          );
        }
      }
    }

    for (const specifier of specifiers) {
      const target = resolveTarget(fromRel, specifier);
      if (target === null) continue;
      const resolvedFile = resolveKnownFile(target, knownFiles) ?? target;
      checkResolvedTarget(specifier, resolvedFile);
    }

    for (const rawGlob of globPatterns) {
      const resolvedGlob = resolveTarget(fromRel, rawGlob);
      if (resolvedGlob === null) continue;
      for (const expanded of expandBraces(resolvedGlob)) {
        const prefix = staticGlobPrefix(expanded);
        if (isPrefixAboveClassifiedFolder(prefix)) {
          violations.push(
            `${fromRel} (${fromSide}): wide import.meta.glob(${JSON.stringify(rawGlob)}) ` +
              `spans classified folders (prefix ${JSON.stringify(prefix || ".")})`,
          );
        } else {
          const cleanPrefix = prefix.replace(/\/+$/, "");
          if (cleanPrefix) {
            checkResolvedTarget(rawGlob, cleanPrefix);
          }
        }
        const matcher = globToRegExp(expanded);
        for (const candidate of knownFiles) {
          if (candidate !== fromRel && matcher.test(candidate)) {
            checkResolvedTarget(rawGlob, candidate);
          }
        }
      }
    }

    for (const note of nonLiteralImports) {
      // Only add a separate non-literal violation when no static prefix already flagged this file.
      if (seenNonLiteral.size === 0) {
        violations.push(`${fromRel} (${fromSide}): ${note}`);
      }
    }

    adjacency.set(fromRel, targets);
  }

  // L3: check fleet side transitively so `fleet -> shared -> station` is always caught.
  for (const start of Object.keys(files).sort()) {
    if (classifyPath(start) !== "fleet") continue;
    const parent = new Map<string, string | null>([[start, null]]);
    const queue: string[] = [start];
    while (queue.length > 0) {
      const cur = queue.shift();
      if (!cur) break;
      const curSide = classifyPath(cur);
      if (cur !== start && curSide === "station") {
        const chain: string[] = [cur];
        let step = parent.get(cur) ?? null;
        while (step !== null) {
          chain.push(step);
          step = parent.get(step) ?? null;
        }
        chain.reverse();
        if (chain.length > 2) {
          violations.push(`${start} (fleet) transitively reaches station: ${chain.join(" -> ")}`);
        }
        continue;
      }
      for (const next of [...(adjacency.get(cur) ?? [])].sort()) {
        if (!parent.has(next)) {
          parent.set(next, cur);
          queue.push(next);
        }
      }
    }
  }

  const staleSharedExceptions: string[] = [];
  for (const [fromRel, entry] of Object.entries(sharedToStationExceptions)) {
    for (const target of entry.targets) {
      const key = `${fromRel} -> ${target}`;
      if (!matchedSharedExceptions.has(key)) {
        staleSharedExceptions.push(key);
      }
    }
  }

  return {
    violations: [...new Set(violations)].sort(),
    staleSharedExceptions: staleSharedExceptions.sort(),
  };
}

function isInsideTypePosition(node: ts.Node): boolean {
  let cur: ts.Node | undefined = node.parent;
  while (cur) {
    if (
      ts.isTypeNode(cur) ||
      ts.isTypeAliasDeclaration(cur) ||
      ts.isInterfaceDeclaration(cur) ||
      ts.isTypeParameterDeclaration(cur)
    ) {
      return true;
    }
    cur = cur.parent;
  }
  return false;
}

function isStringConstFetch(expr: ts.Expression): boolean {
  return (
    (ts.isStringLiteral(expr) || ts.isNoSubstitutionTemplateLiteral(expr)) && expr.text === "fetch"
  );
}

function extractTypedClientTokensFromTs(source: string, fileName: string): Set<TypedClientToken> {
  const sf = getTsAst(source, fileName);
  const found = new Set<TypedClientToken>();

  function visit(node: ts.Node): void {
    if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) {
      if (node.text.includes("/api/v1")) found.add("/api/v1");
    } else if (ts.isTemplateHead(node) || ts.isTemplateMiddle(node) || ts.isTemplateTail(node)) {
      if (node.text.includes("/api/v1")) found.add("/api/v1");
    } else if (ts.isCallExpression(node)) {
      let callee: ts.Expression = node.expression;
      while (ts.isParenthesizedExpression(callee)) callee = callee.expression;
      if (
        (ts.isPropertyAccessExpression(callee) && callee.name.text === "fetch") ||
        (ts.isElementAccessExpression(callee) && isStringConstFetch(callee.argumentExpression))
      ) {
        found.add("fetch");
      }
    } else if (
      ts.isElementAccessExpression(node) &&
      ts.isIdentifier(node.expression) &&
      GLOBAL_FETCH_OBJECTS.has(node.expression.text) &&
      isStringConstFetch(node.argumentExpression)
    ) {
      found.add("fetch");
    } else if (ts.isIdentifier(node)) {
      if (node.text === "API_BASE") {
        found.add("API_BASE");
      } else if (node.text === "fetch" && !isInsideTypePosition(node)) {
        const parent = node.parent;
        const isPropName =
          (ts.isPropertyAccessExpression(parent) && parent.name === node) ||
          (ts.isPropertyAssignment(parent) && parent.name === node) ||
          (ts.isMethodDeclaration(parent) && parent.name === node) ||
          (ts.isPropertySignature(parent) && parent.name === node);
        const isGlobalFetchAccess =
          ts.isPropertyAccessExpression(parent) &&
          parent.name === node &&
          ts.isIdentifier(parent.expression) &&
          GLOBAL_FETCH_OBJECTS.has(parent.expression.text);
        const isDeclName =
          (ts.isFunctionDeclaration(parent) && parent.name === node) ||
          (ts.isParameter(parent) && parent.name === node) ||
          (ts.isVariableDeclaration(parent) && parent.name === node) ||
          (ts.isBindingElement(parent) && parent.name === node);
        if (isGlobalFetchAccess || (!isPropName && !isDeclName)) {
          found.add("fetch");
        }
      }
    }
    ts.forEachChild(node, visit);
  }

  visit(sf);
  return found;
}

function isEstreeStringFetch(node: Record<string, unknown> | null | undefined): boolean {
  if (!node) return false;
  if (node.type === "Literal" && node.value === "fetch") return true;
  if (node.type === "TemplateLiteral" && Array.isArray(node.quasis)) {
    const exprs = Array.isArray(node.expressions) ? node.expressions : [];
    if (exprs.length === 0 && node.quasis.length === 1) {
      const val = ((node.quasis[0] as Record<string, unknown> | undefined)?.value ?? {}) as Record<
        string,
        unknown
      >;
      return (val.cooked ?? val.raw) === "fetch";
    }
  }
  return false;
}

function extractTypedClientTokensFromSvelte(
  source: string,
  fileRel: string,
): Set<TypedClientToken> {
  const ast = getSvelteAst(source, fileRel);
  const found = new Set<TypedClientToken>();

  function walkWithParent(
    node: unknown,
    parent: Record<string, unknown> | null,
    keyInParent: string,
  ): void {
    if (!node || typeof node !== "object") return;
    if (Array.isArray(node)) {
      for (const item of node) walkWithParent(item, parent, keyInParent);
      return;
    }
    const rec = node as Record<string, unknown>;
    const type = rec.type;
    if (typeof type === "string") {
      // Skip TS type subtrees inside `<script lang="ts">`.
      if (
        type === "TSTypeQuery" ||
        type === "TSTypeAnnotation" ||
        type === "TSTypeAliasDeclaration" ||
        type === "TSInterfaceDeclaration" ||
        type === "TSTypeReference"
      ) {
        return;
      }
      if (type === "CallExpression") {
        let callee = rec.callee as Record<string, unknown> | undefined;
        if (callee?.type === "ChainExpression") {
          callee = callee.expression as Record<string, unknown> | undefined;
        }
        if (callee?.type === "MemberExpression") {
          const prop = callee.property as Record<string, unknown> | undefined;
          if (
            (!callee.computed && prop?.type === "Identifier" && prop.name === "fetch") ||
            (Boolean(callee.computed) && isEstreeStringFetch(prop))
          ) {
            found.add("fetch");
          }
        }
      } else if (
        type === "MemberExpression" &&
        rec.computed &&
        isEstreeStringFetch(rec.property as Record<string, unknown> | undefined) &&
        (rec.object as Record<string, unknown> | undefined)?.type === "Identifier" &&
        GLOBAL_FETCH_OBJECTS.has(String((rec.object as Record<string, unknown> | undefined)?.name))
      ) {
        found.add("fetch");
      } else if (type === "Literal" && typeof rec.value === "string") {
        if (rec.value.includes("/api/v1")) found.add("/api/v1");
      } else if (type === "TemplateElement") {
        const val = (rec.value ?? {}) as Record<string, unknown>;
        const text = typeof val.cooked === "string" ? val.cooked : String(val.raw ?? "");
        if (text.includes("/api/v1")) found.add("/api/v1");
      } else if (type === "Text" && typeof rec.data === "string") {
        if (rec.data.includes("/api/v1")) found.add("/api/v1");
      } else if (type === "Identifier" && typeof rec.name === "string") {
        if (rec.name === "API_BASE") {
          found.add("API_BASE");
        } else if (rec.name === "fetch") {
          const isMemberProp =
            parent?.type === "MemberExpression" && keyInParent === "property" && !parent.computed;
          const isGlobalFetch =
            isMemberProp &&
            (parent?.object as Record<string, unknown> | undefined)?.type === "Identifier" &&
            GLOBAL_FETCH_OBJECTS.has(
              String((parent?.object as Record<string, unknown> | undefined)?.name),
            );
          const isPropKey =
            (parent?.type === "Property" && keyInParent === "key" && !parent.computed) ||
            (parent?.type === "MethodDefinition" && keyInParent === "key");
          const isDecl =
            (parent?.type === "FunctionDeclaration" && keyInParent === "id") ||
            (parent?.type === "VariableDeclarator" && keyInParent === "id") ||
            keyInParent === "params";
          if (isGlobalFetch || (!isMemberProp && !isPropKey && !isDecl)) {
            found.add("fetch");
          }
        }
      }
    }
    for (const [k, value] of Object.entries(rec)) {
      if (k === "loc" || k === "start" || k === "end" || k === "comments") continue;
      if (value && typeof value === "object") {
        walkWithParent(value, rec, k);
      }
    }
  }

  walkWithParent(ast, null, "");
  return found;
}

/** R5: report unlisted `fetch`, `/api/v1`, and `API_BASE` uses across non-test `web/src` files. */
function findTypedClientViolations(
  files: Record<string, string>,
  allowlist: Record<
    string,
    { tokens: readonly TypedClientToken[]; reason: string }
  > = TYPED_CLIENT_ALLOWLIST,
): { violations: string[]; stale: string[] } {
  const violations: string[] = [];
  const matched = new Set<string>();

  for (const [rel, source] of Object.entries(files).sort(([a], [b]) => a.localeCompare(b))) {
    if (isTestFile(rel)) continue;
    const tokens = rel.endsWith(".svelte")
      ? extractTypedClientTokensFromSvelte(source, rel)
      : extractTypedClientTokensFromTs(source, rel);
    const allowed = new Set<TypedClientToken>(allowlist[rel]?.tokens ?? []);

    for (const token of [...tokens].sort()) {
      if (allowed.has(token)) {
        matched.add(`${rel}:${token}`);
      } else {
        violations.push(`${rel}: uses ${token} outside TYPED_CLIENT_ALLOWLIST`);
      }
    }
  }

  const stale: string[] = [];
  for (const [rel, entry] of Object.entries(allowlist)) {
    for (const token of entry.tokens) {
      const key = `${rel}:${token}`;
      if (!matched.has(key)) {
        stale.push(key);
      }
    }
  }

  return { violations: violations.sort(), stale: stale.sort() };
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
  beforeAll(() => {
    getRepoSources();
  }, WHOLE_TREE_TIMEOUT_MS);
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
    const seededFleetToStation = findBoundaryViolations(
      {
        "lib/fleet/Alias.svelte":
          '<script lang="ts">\nimport StorageCard from "#lib/station/StorageCard.svelte";\n</script>',
        "routes/(fleet)/stations/+page.svelte":
          '<script lang="ts">\nimport ConfirmDialog from "../../../lib/network/ConfirmDialog.svelte";\n</script>',
        "lib/fleet/dynamic.ts":
          'export async function load() { return import("../station/forecast.ts"); }\n',
        "lib/fleet/reexport.ts": 'export { cleanupForecast } from "#lib/station/forecast.ts";\n',
      },
      {},
    ).violations;
    expect(seededFleetToStation).toHaveLength(4);

    const seededStationToFleet = findBoundaryViolations(
      {
        "lib/station/Alias.svelte":
          '<script lang="ts">\nimport StationCard from "#lib/fleet/StationCard.svelte";\n</script>',
        "routes/(station)/overview/+page.svelte":
          '<script lang="ts">\nimport { fleetWords } from "../../../lib/fleet/words.ts";\n</script>',
        "lib/overview/dynamic.ts":
          'export async function load() { return import("#lib/fleet/stations.ts"); }\n',
        "lib/network/rel-dynamic.ts":
          'export async function load() { return import("../fleet/tokens.ts"); }\n',
      },
      {},
    ).violations;
    expect(seededStationToFleet).toHaveLength(4);

    const allowed = findBoundaryViolations(
      {
        "lib/fleet/Ok.svelte":
          '<script lang="ts">\nimport Panel from "#lib/components/Panel.svelte";\nimport { fleetWords } from "./words.ts";\n</script>',
        "routes/(fleet)/stations/+page.svelte":
          '<script lang="ts">\nimport StationCard from "#lib/fleet/StationCard.svelte";\nimport { formatBytes } from "#lib/format/bytes.ts";\n</script>',
        "lib/station/Ok.svelte":
          '<script lang="ts">\nimport Panel from "#lib/components/Panel.svelte";\nimport { ARM_MS } from "#lib/components/guard.ts";\n</script>',
      },
      {},
    ).violations;
    expect(allowed).toEqual([]);
  });

  it("catches M2 Svelte markup dynamic import(), /src/ paths, import.meta.glob, and template import()", () => {
    const seeded = findBoundaryViolations(
      {
        "lib/fleet/Markup.svelte":
          '{#await import("#lib/station/MicrophoneForm.svelte") then m}<svelte:component this={m.default} />{/await}',
        "lib/station/Markup.svelte":
          '{#await import("#lib/fleet/StationCard.svelte") then m}<svelte:component this={m.default} />{/await}',
        "lib/fleet/AbsSrc.ts":
          'export const load = () => import("/src/lib/station/forecast.ts");\n',
        "lib/fleet/Glob.ts": 'export const mods = import.meta.glob("../station/*.ts");\n',
        "lib/fleet/Template.ts":
          "export const load = (n: string) => import(`../station/$" + "{n}.ts`);\n",
      },
      {},
    ).violations;
    expect(seeded).toHaveLength(5);
  });

  it("catches wide import.meta.glob patterns that reach across classified folders (r3 F4)", () => {
    const seeded = findBoundaryViolations(
      {
        "lib/fleet/WideGlob.ts": 'export const mods = import.meta.glob("../**/*.svelte");\n',
        "lib/fleet/BraceGlob.ts":
          'export const mods = import.meta.glob("../{station,review}/*.ts");\n',
        "lib/station/MicrophoneForm.svelte": "<div />",
        "lib/station/forecast.ts": "export const x = 1;\n",
      },
      {},
    ).violations;
    expect(seeded.some((msg) => msg.includes("lib/fleet/WideGlob.ts"))).toBe(true);
    expect(seeded.some((msg) => msg.includes("lib/fleet/BraceGlob.ts"))).toBe(true);
  });

  it("catches L3 transitive fleet -> shared -> station imports", () => {
    const seeded = findBoundaryViolations(
      {
        "lib/fleet/Page.svelte":
          '<script lang="ts">\nimport { leak } from "#lib/components/z.ts";\n</script>',
        "lib/components/z.ts":
          'export { cleanupForecast as leak } from "#lib/station/forecast.ts";\n',
        "lib/station/forecast.ts": "export const cleanupForecast = () => {};\n",
      },
      {},
    ).violations;
    expect(seeded.some((msg) => msg.includes("lib/fleet/Page.svelte"))).toBe(true);
    expect(seeded.some((msg) => msg.includes("lib/components/z.ts"))).toBe(true);
  });

  it(
    "enforces fleet/station import boundaries across web/src",
    () => {
      const { violations, staleSharedExceptions } = findBoundaryViolations(getRepoSources());
      expect(violations).toEqual([]);
      expect(staleSharedExceptions).toEqual([]);
    },
    WHOLE_TREE_TIMEOUT_MS,
  );
});

describe("web typed client boundary (R5, ADR-0032)", () => {
  beforeAll(() => {
    getRepoSources();
  }, WHOLE_TREE_TIMEOUT_MS);
  it("catches seeded raw fetch, /api/v1, and API_BASE bypasses and stale allowlist entries", () => {
    const seeded = findTypedClientViolations(
      {
        // Seed 21 / E08
        "lib/station/rogue.ts":
          'export async function lvl() { return fetch("/api/v1/storage/level"); }\n',
        "lib/overview/raw.ts":
          'import { API_BASE } from "#lib/api/client.ts";\nexport const u = `$' +
          "{API_BASE}/x`;\n",
        "lib/station/Img.svelte": '<img src="/api/v1/species/1/image" alt="bird" />',
        "lib/station/OkComment.ts":
          "// Everything goes through /api/v1 via fetch.\nexport type F = typeof fetch;\n",
      },
      {
        "lib/api/client.ts": { tokens: ["API_BASE"], reason: "stale" },
      },
    );
    expect(seeded.violations).toContain(
      "lib/station/rogue.ts: uses /api/v1 outside TYPED_CLIENT_ALLOWLIST",
    );
    expect(seeded.violations).toContain(
      "lib/station/rogue.ts: uses fetch outside TYPED_CLIENT_ALLOWLIST",
    );
    expect(seeded.violations).toContain(
      "lib/overview/raw.ts: uses API_BASE outside TYPED_CLIENT_ALLOWLIST",
    );
    expect(seeded.violations).toContain(
      "lib/station/Img.svelte: uses /api/v1 outside TYPED_CLIENT_ALLOWLIST",
    );
    expect(seeded.violations.some((msg) => msg.includes("OkComment.ts"))).toBe(false);
    expect(seeded.stale).toEqual(["lib/api/client.ts:API_BASE"]);
  });

  it("catches self.fetch in TS and Svelte (Finding 9b)", () => {
    const seeded = findTypedClientViolations(
      {
        "lib/station/self-ts.ts": 'export const load = () => self.fetch("/x");\n',
        "lib/station/SelfSvelte.svelte": '<script lang="ts">const p = self.fetch("/x");</script>',
      },
      {},
    );
    expect(seeded.violations).toContain(
      "lib/station/self-ts.ts: uses fetch outside TYPED_CLIENT_ALLOWLIST",
    );
    expect(seeded.violations).toContain(
      "lib/station/SelfSvelte.svelte: uses fetch outside TYPED_CLIENT_ALLOWLIST",
    );
  });

  it('catches event.fetch and bracketed ["fetch"] calls in TS and Svelte (r3 F5)', () => {
    const seeded = findTypedClientViolations(
      {
        "lib/station/event-fetch.ts":
          'export const load = (event: { fetch: typeof fetch }) => event.fetch("/x");\n',
        "lib/station/bracket-fetch.ts": 'export const load = () => globalThis["fetch"]("/x");\n',
        "lib/station/EventSvelte.svelte":
          '<script lang="ts">export let event: { fetch: typeof fetch }; const p = event.fetch("/x");</script>',
        "lib/station/BracketSvelte.svelte":
          '<script lang="ts">const p = globalThis["fetch"]("/x");</script>',
      },
      {},
    );
    expect(seeded.violations).toContain(
      "lib/station/event-fetch.ts: uses fetch outside TYPED_CLIENT_ALLOWLIST",
    );
    expect(seeded.violations).toContain(
      "lib/station/bracket-fetch.ts: uses fetch outside TYPED_CLIENT_ALLOWLIST",
    );
    expect(seeded.violations).toContain(
      "lib/station/EventSvelte.svelte: uses fetch outside TYPED_CLIENT_ALLOWLIST",
    );
    expect(seeded.violations).toContain(
      "lib/station/BracketSvelte.svelte: uses fetch outside TYPED_CLIENT_ALLOWLIST",
    );
  });

  it("catches aliased event.fetch and event['fetch'] value references in TS and Svelte (r4 F5)", () => {
    const seeded = findTypedClientViolations(
      {
        "lib/station/alias-dot.ts":
          'export const load = (event: { fetch: typeof fetch }) => { const f = event.fetch; return f("/x"); };\n',
        "lib/station/alias-bracket.ts":
          'export const load = (event: { fetch: typeof fetch }) => { const f = event["fetch"]; return f("/x"); };\n',
        "lib/station/AliasSvelte.svelte":
          '<script lang="ts">export let event: { fetch: typeof fetch }; const f = event.fetch; const p = f("/x");</script>',
      },
      {},
    );
    expect(seeded.violations).toContain(
      "lib/station/alias-dot.ts: uses fetch outside TYPED_CLIENT_ALLOWLIST",
    );
    expect(seeded.violations).toContain(
      "lib/station/alias-bracket.ts: uses fetch outside TYPED_CLIENT_ALLOWLIST",
    );
    expect(seeded.violations).toContain(
      "lib/station/AliasSvelte.svelte: uses fetch outside TYPED_CLIENT_ALLOWLIST",
    );
  });

  it(
    "allows fetch, /api/v1, and API_BASE only in TYPED_CLIENT_ALLOWLIST across web/src",
    () => {
      const { violations, stale } = findTypedClientViolations(getRepoSources());
      expect(violations).toEqual([]);
      expect(stale).toEqual([]);
    },
    WHOLE_TREE_TIMEOUT_MS,
  );
});
