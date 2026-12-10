// Compiles the Paraglide messages into src/lib/paraglide without a Vite run,
// with the same options as the Vite plugin (paraglide.config.ts).
//
// It compiles only when neither the inputs nor the compiled output have drifted:
// the compile takes about 3.5 s and `check` / `gate` runs it before svelte-check.
// Both the inputs (message files, inlang settings, compiler options, these
// scripts, and the pinned compiler versions) and the compiled output under
// `src/lib/paraglide/` are hashed and stored under `.svelte-kit/` (outside
// `src/lib/paraglide/` so Vite/Paraglide cleanups do not erase the stamp).
// A missing output, a changed input, or an output compiled from another tree
// triggers a recompile. `--force` compiles regardless.
import { compile } from "@inlang/paraglide-js";
import { paraglideOptions } from "../paraglide.config.ts";
import {
  inputDigest,
  outputDigest,
  readParaglideStamp,
  writeParaglideStamp,
} from "./i18n-stamp.ts";

const rootDir = process.cwd();
const wantedInputs = inputDigest(rootDir);
const stamp = readParaglideStamp(rootDir);
const currentOutput = outputDigest(rootDir);

if (
  !process.argv.includes("--force") &&
  stamp !== null &&
  stamp.inputs === wantedInputs &&
  currentOutput !== null &&
  stamp.output === currentOutput
) {
  console.log("messages unchanged since the last compile");
} else {
  await compile(paraglideOptions);
  const compiledOutput = outputDigest(rootDir);
  if (compiledOutput === null) {
    throw new Error(`Paraglide compile did not produce ${paraglideOptions.outdir}/messages.js`);
  }
  writeParaglideStamp(rootDir, wantedInputs, compiledOutput);
}
