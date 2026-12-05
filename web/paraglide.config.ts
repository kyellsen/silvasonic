// The one set of Paraglide compiler options, read by the Vite plugin
// (vite.config.ts) and by scripts/compile-i18n.mjs, which `check` runs before
// svelte-check so a clean checkout type-checks without a build first.
//
// The locale comes from one custom strategy, `custom-silvasonic`, defined in
// src/lib/i18n/locale.svelte.ts: localStorage `silvasonic.locale`, then the
// browser's first `en` or `de` language, then `en`. Paraglide's own
// localStorage strategy is not used: it writes the detected locale back on the
// first read, and `silvasonic.locale` must hold only a choice made in the menu.
import type { CompilerOptions } from "@inlang/paraglide-js";

export const paraglideOptions: CompilerOptions = {
  project: "./project.inlang",
  outdir: "./src/lib/paraglide",
  strategy: ["custom-silvasonic", "baseLocale"],
  emitTsDeclarations: true,
  emitReadme: false,
  emitPrettierIgnore: false,
  includeEslintDisableComment: false,
};
