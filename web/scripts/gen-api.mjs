// Generates the TypeScript types of the API clients from the contracts
// (ADR-0032, ADR-0047): the Station API into src/lib/api/schema.d.ts and the
// Fleet API into src/lib/api/fleet-schema.d.ts.
//
//   node scripts/gen-api.mjs           write both
//   node scripts/gen-api.mjs --check   regenerate into a temp dir, fail on a diff
//
// The documents are ../docs/api/openapi.yaml and ../docs/api/fleet-openapi.yaml;
// the variable SILVASONIC_OPENAPI names another Station API document. The
// Fleet API refers to the station's schemas (`openapi.yaml#/...`), and its
// types carry them as their own: the same shapes, so a reported document
// fits wherever the station's does.
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join, resolve } from "node:path";

const web = resolve(import.meta.dirname, "..");
const check = process.argv.includes("--check");

const TARGETS = [
  {
    input: resolve(web, process.env.SILVASONIC_OPENAPI ?? "../docs/api/openapi.yaml"),
    target: join(web, "src/lib/api/schema.d.ts"),
  },
  {
    input: resolve(web, "../docs/api/fleet-openapi.yaml"),
    target: join(web, "src/lib/api/fleet-schema.d.ts"),
  },
];

function generate(input, out) {
  const bin = join(web, "node_modules/.bin/openapi-typescript");
  execFileSync(bin, [input, "--output", out], { stdio: ["ignore", "ignore", "inherit"] });
}

let failed = false;
const dir = check ? mkdtempSync(join(tmpdir(), "silvasonic-gen-api-")) : null;
try {
  for (const { input, target } of TARGETS) {
    if (!existsSync(input)) {
      console.error(`gen-api: no OpenAPI document at ${input}`);
      failed = true;
      continue;
    }
    if (dir === null) {
      generate(input, target);
      console.log(`gen-api: wrote ${target} from ${input}`);
      continue;
    }
    const fresh = join(dir, basename(target));
    generate(input, fresh);
    const committed = existsSync(target) ? readFileSync(target, "utf8") : "";
    if (readFileSync(fresh, "utf8") !== committed) {
      console.error(
        `gen-api: ${target} is out of date with ${input}; run \`pnpm run gen:api\` and commit it`,
      );
      failed = true;
    } else {
      console.log(`gen-api: ${basename(target)} matches the OpenAPI document`);
    }
  }
} finally {
  if (dir !== null) rmSync(dir, { recursive: true, force: true });
}
if (failed) process.exit(1);
