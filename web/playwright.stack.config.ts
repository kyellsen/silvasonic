// The browser tests on the real stack: the Station app as the gateway image
// serves it, its Station API on a seeded station (tests/e2e/_seed.py). The
// pytest stage `e2e` starts the stack and runs this file inside the pinned
// Playwright image (tests/e2e/_browser.py), on the stack's network; it sets
// every SILVASONIC_E2E_* variable below. Nothing here starts a server, and
// playwright.config.ts (recorded answers, `vite preview`) never sees e2e-stack/.
import { defineConfig, devices } from "@playwright/test";

const baseURL = process.env.SILVASONIC_E2E_BASE_URL;
if (!baseURL) {
  throw new Error("SILVASONIC_E2E_BASE_URL is unset: run these specs through `pytest -m e2e`");
}

export default defineConfig({
  testDir: "e2e-stack",
  // The test's own directory, mounted into the container: the tree stays read-only.
  outputDir: process.env.SILVASONIC_E2E_RESULTS ?? "test-results",
  fullyParallel: true,
  // At most four browsers at once: the browser container has 2 GiB
  // (tests/e2e/_browser.py, MEMORY_LIMIT), and Playwright's default, half the
  // host's cores, was 8 on a developer machine, where 8 specs took 1.27 GB at
  // their peak (run 34; 6 specs 0.79 GB, run 31). The memory grows with every
  // spec, and a browser killed for it is a red run with no fault in the code.
  workers: 4,
  // No retries: a retry hides a flake instead of reporting it.
  retries: 0,
  forbidOnly: true,
  reporter: [["list"]],
  timeout: 30_000,
  expect: { timeout: 5_000 },
  use: {
    baseURL,
    // The gateway's test login (tests: silvasonic.test_utils.stack).
    httpCredentials: {
      username: process.env.SILVASONIC_E2E_USER ?? "",
      password: process.env.SILVASONIC_E2E_PASSWORD ?? "",
      // At once, not after a 401: `page` and the `request` fixture alike.
      send: "always",
    },
    ...(process.env.SILVASONIC_E2E_SESSION_TOKEN
      ? {
          extraHTTPHeaders: {
            Cookie: `silvasonic_session=${process.env.SILVASONIC_E2E_SESSION_TOKEN}`,
          },
        }
      : {}),
    locale: "en-US",
    timezoneId: "Europe/Berlin",
    colorScheme: "light",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [
    {
      name: "desktop",
      use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } },
    },
  ],
});
