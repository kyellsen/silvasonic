// Runs the browser tests (playwright.config.ts) inside the official
// Playwright image, so no browser is installed on the host. The image is
// pinned by digest and must carry the Playwright version of package.json.
// The container has no network: the tests play recorded API answers back to
// the built app, which `vite preview` serves inside the container.
//
//   pnpm run build && pnpm run test:e2e:container [-- <playwright arguments>]
import { spawnSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const VERSION = "1.64.1";
const IMAGE = `mcr.microsoft.com/playwright:v${VERSION}-noble@sha256:2f05f8a734509a7b3f26a912639488ee08f58a7b292d14d62271bcff9038768f`;

const web = fileURLToPath(new URL("..", import.meta.url));
const manifest = JSON.parse(readFileSync(new URL("../package.json", import.meta.url), "utf8"));
const wanted = manifest.devDependencies["@playwright/test"];
if (wanted !== VERSION) {
  console.error(
    `e2e-container: package.json has @playwright/test ${wanted}, the image is ${VERSION}; pin both to the same version`,
  );
  process.exit(1);
}
if (!existsSync(new URL("../build/index.html", import.meta.url))) {
  console.error("e2e-container: no build/ to test; run `pnpm run build` first");
  process.exit(1);
}

const result = spawnSync(
  "podman",
  [
    "run",
    "--rm",
    "--network=none",
    "--shm-size=1g",
    // The source tree keeps its SELinux labels; the container reads it unconfined.
    "--security-opt=label=disable",
    `--volume=${web}:/work`,
    "--workdir=/work",
    "--env=CI=1",
    IMAGE,
    "node",
    "node_modules/@playwright/test/cli.js",
    "test",
    ...process.argv.slice(2),
  ],
  { stdio: "inherit" },
);
process.exit(result.status ?? 1);
