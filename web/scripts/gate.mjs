// Parallel Station-app quality gate (ADR-0036).
//
// Runs the two code-generation prerequisites serially (`svelte-kit sync` and
// `compile-i18n.mjs`), then runs the five independent checks concurrently
// (`lint`, `design:check`, `gen:api:check`, `svelte-check`, `test:unit`).
//
// Each concurrent check's stdout and stderr are buffered into one block so
// outputs never interleave; any failure prints its complete block last and
// exits non-zero. Zero external dependencies.
import { spawn } from "node:child_process";
import { join, resolve } from "node:path";
import { performance } from "node:perf_hooks";
import { pathToFileURL } from "node:url";

const WEB_DIR = resolve(import.meta.dirname, "..");

function localBin(name) {
  return join(WEB_DIR, "node_modules", ".bin", name);
}

function formatDuration(ms) {
  return `${(ms / 1000).toFixed(2)}s`;
}

function runOne({ name, cmd, args, cwd = WEB_DIR, env = {} }) {
  return new Promise((done) => {
    const started = performance.now();
    const chunks = [];
    const child = spawn(cmd, args, {
      cwd,
      env: { ...process.env, ...env },
      stdio: ["ignore", "pipe", "pipe"],
    });
    child.stdout.on("data", (chunk) => chunks.push(chunk));
    child.stderr.on("data", (chunk) => chunks.push(chunk));
    child.on("error", (err) => {
      chunks.push(Buffer.from(`${err.message}\n`));
      done({
        name,
        code: 1,
        elapsedMs: performance.now() - started,
        output: Buffer.concat(chunks).toString("utf8"),
      });
    });
    child.on("close", (code, signal) => {
      done({
        name,
        code: code ?? (signal ? 1 : 0),
        elapsedMs: performance.now() - started,
        output: Buffer.concat(chunks).toString("utf8"),
      });
    });
  });
}

function formatBlock(result) {
  const status = result.code === 0 ? "ok" : `FAILED (exit ${result.code})`;
  const header = `── ${result.name}: ${status} [${formatDuration(result.elapsedMs)}] ──\n`;
  const body = result.output.trimEnd();
  if (!body) {
    return result.code === 0 ? header : `${header}(no output)\n`;
  }
  return `${header}${body}\n`;
}

export async function runChecks(checks) {
  const started = performance.now();
  const results = await Promise.all(checks.map((spec) => runOne(spec)));
  const passed = results.filter((r) => r.code === 0);
  const failed = results.filter((r) => r.code !== 0);
  // Print passing blocks first, failing blocks last so errors sit at the bottom of the log.
  const blocks = [...passed, ...failed].map(formatBlock);
  const total = formatDuration(performance.now() - started);
  const summary =
    failed.length === 0
      ? `web gate: all ${results.length} checks passed in ${total}\n`
      : `web gate: FAILED (${failed.map((r) => r.name).join(", ")}) in ${total}\n`;
  return {
    exitCode: failed.length === 0 ? 0 : failed[0].code || 1,
    output: `${blocks.join("\n")}\n${summary}`,
    results,
  };
}

async function main() {
  const prepSteps = [
    { name: "svelte-kit sync", cmd: localBin("svelte-kit"), args: ["sync"] },
    { name: "compile-i18n", cmd: process.execPath, args: ["scripts/compile-i18n.mjs"] },
  ];
  for (const step of prepSteps) {
    const res = await runOne(step);
    process.stdout.write(formatBlock(res));
    if (res.code !== 0) {
      process.exit(res.code || 1);
    }
  }

  const checks = [
    { name: "lint", cmd: "pnpm", args: ["run", "lint"] },
    { name: "design:check", cmd: "pnpm", args: ["run", "design:check"] },
    { name: "gen:api:check", cmd: "pnpm", args: ["run", "gen:api:check"] },
    { name: "svelte-check", cmd: "pnpm", args: ["run", "svelte-check"] },
    {
      name: "test:unit",
      cmd: "pnpm",
      args: ["run", "test:unit"],
      env: { SILVASONIC_I18N_FRESH: "1" },
    },
  ];
  const outcome = await runChecks(checks);
  process.stdout.write(`\n${outcome.output}`);
  process.exit(outcome.exitCode);
}

const invokedPath = process.argv[1];
if (invokedPath && import.meta.url === pathToFileURL(resolve(invokedPath)).href) {
  await main();
}
