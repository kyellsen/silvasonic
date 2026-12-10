// The Station app (ADR-0036): SvelteKit as a pure single-page app. No server
// rendering and no Node at run time: adapter-static writes one fallback page,
// index.html, that the Gateway answers every unknown path with, plus the
// hashed files under /_app/, precompressed as .br and .gz.
// vitest reads its settings here too, and svelte-check its Svelte options.
import { existsSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { paraglideVitePlugin } from "@inlang/paraglide-js";
import adapter from "@sveltejs/adapter-static";
import { sveltekit } from "@sveltejs/kit/vite";
import tailwindcss from "@tailwindcss/vite";
import { defineConfig } from "vitest/config";
import { paraglideOptions } from "./paraglide.config.ts";

const SRC = `${import.meta.dirname}/src/`;

// During Vitest runs, skip paraglideVitePlugin when `compile-i18n.mjs` has
// already written fresh output. This avoids a redundant ~3.5 s recompile and
// prevents Vitest from rewriting `src/lib/paraglide/` while `svelte-check`
// reads it concurrently during `pnpm run gate`.
function paraglideFreshForVitest(): boolean {
  if (!process.env.VITEST) return false;
  const stamp = join(import.meta.dirname, ".svelte-kit", "paraglide-compiled-from");
  const messagesJs = join(import.meta.dirname, paraglideOptions.outdir, "messages.js");
  if (!existsSync(stamp) || !existsSync(messagesJs)) return false;
  if (process.env.SILVASONIC_I18N_FRESH === "1") return true;
  const stampMtime = statSync(stamp).mtimeMs;
  const messagesDir = join(import.meta.dirname, "messages");
  return readdirSync(messagesDir)
    .filter((name) => name.endsWith(".json"))
    .every((name) => statSync(join(messagesDir, name)).mtimeMs <= stampMtime);
}

export default defineConfig({
  plugins: [
    tailwindcss(),
    ...(paraglideFreshForVitest() ? [] : [paraglideVitePlugin(paraglideOptions)]),
    sveltekit({
      // Every component of the app compiles in runes mode, so legacy syntax
      // (`export let`, `$:`, `on:click`, `<slot>`) fails. svelte-check reads
      // only `compilerOptions`, so runes are switched on there for the gate;
      // `dynamicCompileOptions` then hands components from node_modules back
      // their own mode (runes undefined: Svelte decides per component).
      compilerOptions: { runes: true },
      dynamicCompileOptions({ filename }) {
        return filename.startsWith(SRC) ? { runes: true } : { runes: undefined };
      },
      adapter: adapter({
        pages: "build",
        assets: "build",
        fallback: "index.html",
        precompress: true,
        strict: true,
      }),
    }),
  ],
  server: {
    // The Station API: the `api` service of a running stack publishes port
    // 8000 on the loopback address. SILVASONIC_API_ORIGIN names another one.
    proxy: { "/api": process.env.SILVASONIC_API_ORIGIN ?? "http://127.0.0.1:8000" },
  },
  preview: {
    // The browser tests answer /api themselves (e2e/api.ts); nothing is proxied.
    port: 4173,
    strictPort: true,
  },
  test: {
    include: ["src/**/*.test.ts", "scripts/**/*.test.mjs"],
    environment: "node",
  },
});
