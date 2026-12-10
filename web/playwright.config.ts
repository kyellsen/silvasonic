// The browser tests: the built app (`vite preview`) in Chromium, against the
// recorded answers of a real Station API (e2e/api.ts), once in the wide shell
// and once in the phone shell. No station and no stack is needed. Browsers
// are not installed on the host: `pnpm run test:e2e:container` and the pytest
// stage `e2e` (tests/e2e/test_app_recorded.py) run this inside the official
// Playwright image without network (README.md).
import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "e2e",
  // Traces and screenshots of a failure; SILVASONIC_E2E_RESULTS redirects them
  // into the pytest test's own directory, else .gitignore ignores test-results/.
  outputDir: process.env.SILVASONIC_E2E_RESULTS ?? "test-results",
  fullyParallel: true,
  // At most four browsers at once: the browser container has 2 GiB
  // (tests/e2e/_browser.py, MEMORY_LIMIT), matching playwright.stack.config.ts.
  workers: 4,
  // No retries: a retry hides a flake instead of reporting it.
  retries: 0,
  forbidOnly: true,
  reporter: [["list"]],
  timeout: 30_000,
  expect: { timeout: 5_000 },
  use: {
    baseURL: "http://127.0.0.1:4173",
    locale: "en-US",
    timezoneId: "Europe/Berlin",
    colorScheme: "light",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  webServer: {
    // Vite by its file, not through pnpm: the Playwright image has Node only.
    command: "node node_modules/vite/bin/vite.js preview --host 127.0.0.1",
    url: "http://127.0.0.1:4173",
    reuseExistingServer: false,
  },
  projects: [
    {
      // The wide shell with the inspector as a column (from 1280 px).
      name: "desktop",
      use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } },
    },
    {
      // The phone shell: a touch device under 768 px.
      name: "phone",
      use: { ...devices["Pixel 7"] },
    },
  ],
});
