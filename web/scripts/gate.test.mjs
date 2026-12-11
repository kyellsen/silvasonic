import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  statSync,
  symlinkSync,
  utimesSync,
  writeFileSync,
} from "node:fs";
import { join, resolve } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { paraglideOptions } from "../paraglide.config.ts";
import * as viteConfigModule from "../vite.config.ts";
import * as compileModule from "./compile-i18n.mjs";
import * as gateModule from "./gate.mjs";
import * as stampModule from "./i18n-stamp.ts";

const WEB_DIR = resolve(import.meta.dirname, "..");
const TMP_ROOT = resolve(WEB_DIR, "..", ".tmp");
const tempDirs = [];

function makeTempDir(prefix) {
  mkdirSync(TMP_ROOT, { recursive: true });
  const dir = mkdtempSync(join(TMP_ROOT, prefix));
  tempDirs.push(dir);
  return dir;
}

function makeScratchWeb() {
  const dir = makeTempDir("web-i18n-test-");
  mkdirSync(join(dir, "messages"), { recursive: true });
  const schema = "https://inlang.com/schema/inlang-message-format";
  writeFileSync(
    join(dir, "messages", "en.json"),
    `${JSON.stringify({ $schema: schema, action_back: "Back", action_close: "Close" }, null, 2)}\n`,
  );
  writeFileSync(
    join(dir, "messages", "de.json"),
    `${JSON.stringify({ $schema: schema, action_back: "Zurueck", action_close: "Schliessen" }, null, 2)}\n`,
  );
  cpSync(join(WEB_DIR, "project.inlang"), join(dir, "project.inlang"), { recursive: true });
  cpSync(join(WEB_DIR, "scripts"), join(dir, "scripts"), { recursive: true });
  cpSync(join(WEB_DIR, "paraglide.config.ts"), join(dir, "paraglide.config.ts"));
  cpSync(join(WEB_DIR, "package.json"), join(dir, "package.json"));
  symlinkSync(join(WEB_DIR, "node_modules"), join(dir, "node_modules"), "dir");
  return dir;
}

/** Deterministic in-process stand-in for Paraglide's output writer (no WASM startup). */
function writeCompiledMessages(dir) {
  const outdir = join(dir, paraglideOptions.outdir);
  const en = JSON.parse(readFileSync(join(dir, "messages", "en.json"), "utf8"));
  const keys = Object.keys(en)
    .filter((k) => k !== "$schema")
    .sort();
  rmSync(outdir, { recursive: true, force: true });
  mkdirSync(join(outdir, "messages"), { recursive: true });
  const exportsBody = keys
    .map((k) => `export const ${k} = () => ${JSON.stringify(en[k])};`)
    .join("\n");
  writeFileSync(join(outdir, "messages", "_index.js"), `${exportsBody}\n`);
  writeFileSync(join(outdir, "messages.js"), "export * from './messages/_index.js';\n");
}

function flattenPlugins(entries) {
  const flat = [];
  for (const entry of entries) {
    if (Array.isArray(entry)) {
      flat.push(...flattenPlugins(entry));
    } else if (entry && typeof entry === "object") {
      flat.push(entry);
    }
  }
  return flat;
}

afterEach(() => {
  while (tempDirs.length > 0) {
    rmSync(tempDirs.pop(), { recursive: true, force: true });
  }
});

describe("parallel web gate (scripts/gate.mjs)", () => {
  it("exports the two prep steps and all five required checks in order", () => {
    const pkg = JSON.parse(readFileSync(join(WEB_DIR, "package.json"), "utf8"));
    expect(pkg.scripts.gate).toBe("node scripts/gate.mjs");
    expect(pkg.scripts["svelte-check"]).toContain("svelte-check");

    expect(Array.isArray(gateModule.PREP_STEPS)).toBe(true);
    expect(gateModule.PREP_STEPS.map((s) => s.name)).toEqual(["svelte-kit sync", "compile-i18n"]);

    expect(Array.isArray(gateModule.GATE_CHECKS)).toBe(true);
    expect(gateModule.GATE_CHECKS.map((c) => c.name)).toEqual([
      "lint",
      "design:check",
      "gen:api:check",
      "svelte-check",
      "test:unit",
    ]);
    for (const check of gateModule.GATE_CHECKS) {
      expect(check.cmd).toBe("pnpm");
      expect(check.args).toEqual(["run", check.name]);
    }
    const unitCheck = gateModule.GATE_CHECKS.find((c) => c.name === "test:unit");
    expect(unitCheck?.env?.SILVASONIC_I18N_FRESH).toBe("1");
  });

  it("runs checks concurrently so independent tasks overlap in time", async () => {
    const dir = makeTempDir("web-gate-overlap-");
    const markerA = join(dir, "a.ready");
    const markerB = join(dir, "b.ready");

    const waitScript = (own, peer) => `
      import { existsSync, writeFileSync } from "node:fs";
      writeFileSync(${JSON.stringify(own)}, "ok");
      const deadline = Date.now() + 3000;
      while (!existsSync(${JSON.stringify(peer)})) {
        if (Date.now() > deadline) {
          console.error("timed out waiting for peer check — checks did not overlap");
          process.exit(1);
        }
        await new Promise((r) => setTimeout(r, 15));
      }
      console.log("overlapped");
    `;

    const res = await gateModule.runChecks([
      {
        name: "check-a",
        cmd: process.execPath,
        args: ["--input-type=module", "-e", waitScript(markerA, markerB)],
      },
      {
        name: "check-b",
        cmd: process.execPath,
        args: ["--input-type=module", "-e", waitScript(markerB, markerA)],
      },
    ]);

    expect(res.exitCode).toBe(0);
    expect(res.output).toContain("all 2 checks passed");
  });

  it.each(["lint", "test:unit"])(
    "prints a failing %s block whole, un-interleaved, and after passing siblings",
    async (failingName) => {
      const failScript = `
        console.log(${JSON.stringify(`${failingName}: HEADER_MARKER`)});
        await new Promise((r) => setTimeout(r, 15));
        console.error(${JSON.stringify(`${failingName}: DETAIL_LINE_1`)});
        await new Promise((r) => setTimeout(r, 15));
        console.error(${JSON.stringify(`${failingName}: DETAIL_LINE_2`)});
        process.exit(2);
      `;
      const siblingScript = `
        for (let i = 0; i < 6; i++) {
          console.log("SIBLING_LINE_" + i);
          await new Promise((r) => setTimeout(r, 10));
        }
      `;

      // Pass the failing check first so the test verifies passing blocks still print before it.
      const res = await gateModule.runChecks([
        {
          name: failingName,
          cmd: process.execPath,
          args: ["--input-type=module", "-e", failScript],
        },
        {
          name: "design:check",
          cmd: process.execPath,
          args: ["--input-type=module", "-e", siblingScript],
        },
      ]);

      expect(res.exitCode).toBe(2);
      const lines = res.output.split("\n");
      const passHeaderIdx = lines.findIndex((line) => line.includes("── design:check: ok"));
      const failHeaderIdx = lines.findIndex((line) =>
        line.includes(`── ${failingName}: FAILED (exit 2)`),
      );
      const headerIdx = lines.findIndex((line) => line.includes(`${failingName}: HEADER_MARKER`));
      const detail1Idx = lines.findIndex((line) => line.includes(`${failingName}: DETAIL_LINE_1`));
      const detail2Idx = lines.findIndex((line) => line.includes(`${failingName}: DETAIL_LINE_2`));

      expect(passHeaderIdx).toBeGreaterThanOrEqual(0);
      expect(failHeaderIdx).toBeGreaterThan(passHeaderIdx);
      expect(headerIdx).toBeGreaterThan(failHeaderIdx);
      expect(detail1Idx).toBeGreaterThan(headerIdx);
      expect(detail2Idx).toBeGreaterThan(detail1Idx);

      const between = lines.slice(headerIdx, detail2Idx + 1);
      expect(between.some((line) => line.includes("SIBLING_LINE_"))).toBe(false);
      expect(res.output).toContain(`web gate: FAILED (${failingName})`);
    },
  );
});

describe("Paraglide i18n stamp (compile-i18n.mjs, i18n-stamp.ts & vite.config.ts)", () => {
  it("skips recompile when inputs and output match and keeps stamp outside outdir", async () => {
    expect(typeof compileModule.compileIfNeeded).toBe("function");
    const dir = makeScratchWeb();
    const outdir = join(dir, paraglideOptions.outdir);
    const stamp = join(dir, ".svelte-kit", "paraglide-compiled-from");
    let compileCalls = 0;
    const logs = [];
    const opts = {
      rootDir: dir,
      compileFn: async () => {
        compileCalls += 1;
        writeCompiledMessages(dir);
      },
      log: (msg) => logs.push(msg),
    };

    const first = await compileModule.compileIfNeeded(opts);
    expect(first.compiled).toBe(true);
    expect(compileCalls).toBe(1);
    expect(logs).toEqual([]);
    expect(existsSync(join(outdir, "messages.js"))).toBe(true);
    expect(existsSync(stamp)).toBe(true);
    expect(existsSync(join(outdir, ".compiled-from"))).toBe(false);

    const mtimeBefore = statSync(join(outdir, "messages.js")).mtimeMs;
    const second = await compileModule.compileIfNeeded(opts);
    expect(second.compiled).toBe(false);
    expect(compileCalls).toBe(1);
    expect(logs).toEqual(["messages unchanged since the last compile"]);
    expect(statSync(join(outdir, "messages.js")).mtimeMs).toBe(mtimeBefore);
  });

  it("recompiles when paraglide output holds messages from another tree while messages/ matches the stamp", async () => {
    expect(typeof compileModule.compileIfNeeded).toBe("function");
    const dir = makeScratchWeb();
    const outdir = join(dir, paraglideOptions.outdir);
    const logs = [];
    const runCompile = () =>
      compileModule.compileIfNeeded({
        rootDir: dir,
        compileFn: async () => writeCompiledMessages(dir),
        log: (msg) => logs.push(msg),
      });

    // 1. Compile messages A and write the stamp.
    await runCompile();

    // 2. Simulate Vite compiling messages B into src/lib/paraglide/ while leaving A's stamp behind.
    const origEn = readFileSync(join(dir, "messages", "en.json"), "utf8");
    const origDe = readFileSync(join(dir, "messages", "de.json"), "utf8");
    for (const locale of ["en", "de"]) {
      const msgPath = join(dir, "messages", `${locale}.json`);
      const parsed = JSON.parse(readFileSync(msgPath, "utf8"));
      parsed.zz_review_probe = "probe";
      writeFileSync(msgPath, `${JSON.stringify(parsed, null, 2)}\n`);
    }
    writeCompiledMessages(dir);

    // 3. Revert messages/ back to A without touching the stamp.
    writeFileSync(join(dir, "messages", "en.json"), origEn);
    writeFileSync(join(dir, "messages", "de.json"), origDe);

    const indexJs = join(outdir, "messages", "_index.js");
    expect(readFileSync(indexJs, "utf8")).toContain("zz_review_probe");

    // 4. compileIfNeeded must detect output drift and recompile A.
    const rerun = await runCompile();
    expect(rerun.compiled).toBe(true);
    expect(logs).toEqual([]);
    expect(readFileSync(indexJs, "utf8")).not.toContain("zz_review_probe");
  });

  it("reports freshness accurately and invalidates the stamp on demand", async () => {
    expect(typeof compileModule.compileIfNeeded).toBe("function");
    const dir = makeScratchWeb();
    const outdir = join(dir, paraglideOptions.outdir);
    const stamp = join(dir, ".svelte-kit", "paraglide-compiled-from");

    expect(stampModule.isParaglideFresh(dir)).toBe(false);
    await compileModule.compileIfNeeded({
      rootDir: dir,
      compileFn: async () => writeCompiledMessages(dir),
      log: () => {},
    });
    expect(stampModule.isParaglideFresh(dir)).toBe(true);

    // Changing a message file must fail freshness even if mtime is backdated below the stamp.
    const enPath = join(dir, "messages", "en.json");
    const origEn = readFileSync(enPath, "utf8");
    const oldTime = new Date(statSync(stamp).mtimeMs - 60_000);
    const modified = JSON.parse(origEn);
    modified.zz_mtime_probe = "changed";
    writeFileSync(enPath, `${JSON.stringify(modified, null, 2)}\n`);
    utimesSync(enPath, oldTime, oldTime);
    expect(stampModule.isParaglideFresh(dir)).toBe(false);

    // Restoring messages restores freshness, then mutating output breaks freshness.
    writeFileSync(enPath, origEn);
    expect(stampModule.isParaglideFresh(dir)).toBe(true);

    const messagesJs = join(outdir, "messages.js");
    const origOut = readFileSync(messagesJs, "utf8");
    writeFileSync(messagesJs, `${origOut}\n// stale output\n`);
    expect(stampModule.isParaglideFresh(dir)).toBe(false);

    // Restoring output restores freshness; invalidating removes the stamp.
    writeFileSync(messagesJs, origOut);
    expect(stampModule.isParaglideFresh(dir)).toBe(true);
    stampModule.invalidateParaglideStamp(dir);
    expect(existsSync(stamp)).toBe(false);
    expect(stampModule.isParaglideFresh(dir)).toBe(false);
  });

  it("skips Paraglide in Vitest only when fresh and drops the stamp when Vite compiles", async () => {
    expect(typeof stampModule.paraglideFreshForVitest).toBe("function");
    expect(typeof viteConfigModule.buildVitePlugins).toBe("function");

    const dir = makeScratchWeb();
    const stamp = join(dir, ".svelte-kit", "paraglide-compiled-from");
    await compileModule.compileIfNeeded({
      rootDir: dir,
      compileFn: async () => writeCompiledMessages(dir),
      log: () => {},
    });

    // 1. Fresh standalone Vitest run skips both Paraglide and stamp invalidation.
    expect(stampModule.paraglideFreshForVitest(dir, { VITEST: "true" })).toBe(true);
    const freshPlugins = flattenPlugins(viteConfigModule.buildVitePlugins(dir, { VITEST: "true" }));
    const freshNames = freshPlugins.map((p) => p.name ?? "");
    expect(freshNames).not.toContain("silvasonic-invalidate-i18n-stamp");
    expect(freshNames.some((n) => n.toLowerCase().includes("paraglide"))).toBe(false);

    // 2. Gate Vitest run (`SILVASONIC_I18N_FRESH=1`) skips when stamp + messages.js exist.
    expect(
      stampModule.paraglideFreshForVitest(dir, { VITEST: "true", SILVASONIC_I18N_FRESH: "1" }),
    ).toBe(true);
    const gatePlugins = flattenPlugins(
      viteConfigModule.buildVitePlugins(dir, { VITEST: "true", SILVASONIC_I18N_FRESH: "1" }),
    );
    expect(gatePlugins.map((p) => p.name ?? "")).not.toContain("silvasonic-invalidate-i18n-stamp");

    // 3. Non-Vitest runs (`vite dev` / `vite build`) always keep Paraglide + invalidator.
    expect(stampModule.paraglideFreshForVitest(dir, {})).toBe(false);
    const devPlugins = flattenPlugins(viteConfigModule.buildVitePlugins(dir, {}));
    const devNames = devPlugins.map((p) => p.name ?? "");
    expect(devNames).toContain("silvasonic-invalidate-i18n-stamp");
    expect(devNames.some((n) => n.toLowerCase().includes("paraglide"))).toBe(true);

    // 4. Stale standalone Vitest run includes both plugins and invalidator removes the stamp.
    const enPath = join(dir, "messages", "en.json");
    const origEn = readFileSync(enPath, "utf8");
    const modified = JSON.parse(origEn);
    modified.zz_stale_vitest = "stale";
    writeFileSync(enPath, `${JSON.stringify(modified, null, 2)}\n`);

    expect(stampModule.paraglideFreshForVitest(dir, { VITEST: "true" })).toBe(false);
    const stalePlugins = flattenPlugins(viteConfigModule.buildVitePlugins(dir, { VITEST: "true" }));
    const invalidator = stalePlugins.find((p) => p.name === "silvasonic-invalidate-i18n-stamp");
    expect(invalidator).toBeDefined();
    expect(stalePlugins.some((p) => (p.name ?? "").toLowerCase().includes("paraglide"))).toBe(true);

    expect(existsSync(stamp)).toBe(true);
    invalidator.buildStart();
    expect(existsSync(stamp)).toBe(false);

    // 5. Gate flag without a stamp still does not skip.
    expect(
      stampModule.paraglideFreshForVitest(dir, { VITEST: "true", SILVASONIC_I18N_FRESH: "1" }),
    ).toBe(false);
  });
});
