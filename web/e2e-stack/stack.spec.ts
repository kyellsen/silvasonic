// Placeholder of the stack scaffold (tests/e2e): the app loads through the
// gateway and the seeded station answers. The Station app's own specs on the
// stack go into this directory; this file may go once they cover it.
//
// SILVASONIC_E2E_SEED holds the ids the seed wrote: `recording` (raw 384 kHz
// and processed 48 kHz, 4 s), `detection` (its clip on disk) and
// `missing_recording` (its files gone, `deletion_reason: missing`).
import { expect, test } from "@playwright/test";

const seed = JSON.parse(process.env.SILVASONIC_E2E_SEED ?? "{}") as Record<string, string>;

test("the app and the seeded station answer through the gateway", async ({ page, request }) => {
  expect((await request.get("/api/v1/station")).status()).toBe(200);
  const audio = await request.get(`/api/v1/recordings/${seed.recording}/audio?stream=processed`, {
    headers: { Range: "bytes=0-1023" },
  });
  expect(audio.status()).toBe(206);
  const gone = await request.get(`/api/v1/recordings/${seed.missing_recording}/audio?stream=raw`);
  expect(gone.status()).toBe(410);

  await page.goto("/");
  await expect(page.locator("body")).not.toBeEmpty();
});
