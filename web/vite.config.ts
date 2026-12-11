// The Station app (ADR-0036): SvelteKit as a pure single-page app. No server
// rendering and no Node at run time: adapter-static writes one fallback page,
// index.html, that the Gateway answers every unknown path with, plus the
// hashed files under /_app/, precompressed as .br and .gz.
// vitest reads its settings here too, and svelte-check its Svelte options.
import { paraglideVitePlugin } from "@inlang/paraglide-js";
import adapter from "@sveltejs/adapter-static";
import { sveltekit } from "@sveltejs/kit/vite";
import tailwindcss from "@tailwindcss/vite";
import { defineConfig } from "vitest/config";
import { paraglideOptions } from "./paraglide.config.ts";
import { invalidateParaglideStamp, paraglideFreshForVitest } from "./scripts/i18n-stamp.ts";

const SRC = `${import.meta.dirname}/src/`;

// Whenever paraglideVitePlugin runs (dev, build, or stale standalone vitest),
// drop the compile-i18n stamp so the next `compile-i18n` run cannot trust an
// older stamp against output compiled by Vite.
function invalidateI18nStampPlugin(rootDir: string) {
  const invalidate = () => invalidateParaglideStamp(rootDir);
  return {
    name: "silvasonic-invalidate-i18n-stamp",
    buildStart: invalidate,
    handleHotUpdate(ctx: { file: string }) {
      if (ctx.file.includes("/messages/") && ctx.file.endsWith(".json")) {
        invalidate();
      }
    },
  };
}

// During Vitest runs, skip paraglideVitePlugin when `compile-i18n.mjs` has
// already written matching output. This avoids a redundant ~3.5 s recompile and
// prevents Vitest from rewriting `src/lib/paraglide/` while `svelte-check`
// reads it concurrently during `pnpm run gate`.
export function buildVitePlugins(
  rootDir: string = import.meta.dirname,
  env: Record<string, string | undefined> = process.env,
) {
  return [
    tailwindcss(),
    ...(paraglideFreshForVitest(rootDir, env)
      ? []
      : [invalidateI18nStampPlugin(rootDir), paraglideVitePlugin(paraglideOptions)]),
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
  ];
}

export default defineConfig({
  plugins: buildVitePlugins(),
  server: {
    // The Station API: the `api` service of a running stack publishes port
    // 8000 on the loopback address. SILVASONIC_API_ORIGIN names another one.
    // Keep `changeOrigin: false` so `Host` stays identical to the browser's
    // `Origin` header and passes the API's CSRF Origin/Host check in `pnpm dev`.
    proxy: {
      "/api": {
        target: process.env.SILVASONIC_API_ORIGIN ?? "http://127.0.0.1:8000",
        changeOrigin: false,
      },
    },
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
