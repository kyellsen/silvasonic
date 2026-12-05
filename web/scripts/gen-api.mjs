// Generates the TypeScript types of the API client from the Station API
// contract (ADR-0032) into src/lib/api/schema.d.ts.
//
//   node scripts/gen-api.mjs           write src/lib/api/schema.d.ts
//   node scripts/gen-api.mjs --check   regenerate into a temp file, fail on a diff
//
// The document is ../docs/api/openapi.yaml; the variable SILVASONIC_OPENAPI
// names another one.
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

const web = resolve(import.meta.dirname, "..");
const input = resolve(web, process.env.SILVASONIC_OPENAPI ?? "../docs/api/openapi.yaml");
const target = join(web, "src/lib/api/schema.d.ts");
const check = process.argv.includes("--check");

if (!existsSync(input)) {
  console.error(`gen-api: no OpenAPI document at ${input}`);
  process.exit(1);
}

function generate(out) {
  const bin = join(web, "node_modules/.bin/openapi-typescript");
  execFileSync(bin, [input, "--output", out], { stdio: ["ignore", "ignore", "inherit"] });
}

if (!check) {
  generate(target);
  console.log(`gen-api: wrote ${target} from ${input}`);
} else {
  const dir = mkdtempSync(join(tmpdir(), "silvasonic-gen-api-"));
  try {
    const fresh = join(dir, "schema.d.ts");
    generate(fresh);
    const committed = existsSync(target) ? readFileSync(target, "utf8") : "";
    if (readFileSync(fresh, "utf8") !== committed) {
      console.error(
        `gen-api: ${target} is out of date with ${input}; run \`pnpm run gen:api\` and commit it`,
      );
      process.exit(1);
    }
    console.log("gen-api: schema.d.ts matches the OpenAPI document");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
