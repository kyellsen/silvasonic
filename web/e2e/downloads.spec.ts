// Audio downloads for recordings (page and inspector) and detection clips
// (inspector): one control per available stream, absent when deleted or never
// recorded, HEAD-checked before starting the browser's own download so 404/5xx
// answers show inline without starting a broken file, and accessible to viewers.
import { expect, type Page, test } from "@playwright/test";
import { onPhone, playBack, recorded, type Schemas } from "./api.ts";

const DUAL_STREAM = recorded.recordings.today.items.find(
  (item) =>
    item.raw.available &&
    item.processed?.available &&
    recorded.detections.today.items.some((detection) => detection.recording_id === item.id),
) as Schemas["Recording"];
const RAW_ONLY = recorded.recordings.today.items.find(
  (item) => item.raw.available && item.processed === null,
) as Schemas["Recording"];
const DETECTION = recorded.detections.today.items.find((item) =>
  Boolean(item.clip_url),
) as Schemas["Detection"];

if (!DUAL_STREAM || !RAW_ONLY || !DETECTION) {
  throw new Error("the recorded answers lack the recordings or detection these specs need");
}

const VIEWER_SESSION: Schemas["Session"] = {
  id: "00000000-0000-4000-8000-000000000101",
  user: {
    id: "00000000-0000-4000-8000-000000000011",
    username: "viewer",
    display_name: "Station Viewer",
    role: "viewer",
    active: true,
    language: "en",
    totp_enabled: false,
    created_at: "2026-12-02T10:00:00Z",
    last_login_at: null,
  },
  auth_method: "password",
  created_at: "2026-12-09T09:00:00Z",
  last_used_at: "2026-12-09T11:30:00Z",
  expires_at: "2026-12-23T09:00:00Z",
  current: true,
  client: { user_agent: "Test Browser", ip: "198.51.100.10" },
};

function details(page: Page, phone: boolean) {
  return page.getByTestId(phone ? "inspector-sheet" : "inspector");
}

/** A tiny valid WAV header + silence for mocked media routes. */
function silentWav(): Buffer {
  const data = Buffer.alloc(160);
  const head = Buffer.alloc(44);
  head.write("RIFF", 0);
  head.writeUInt32LE(36 + data.length, 4);
  head.write("WAVEfmt ", 8);
  head.writeUInt32LE(16, 16);
  head.writeUInt16LE(1, 20);
  head.writeUInt16LE(1, 22);
  head.writeUInt32LE(8_000, 24);
  head.writeUInt32LE(16_000, 28);
  head.writeUInt16LE(2, 32);
  head.writeUInt16LE(16, 34);
  head.write("data", 36);
  head.writeUInt32LE(data.length, 40);
  return Buffer.concat([head, data]);
}

const TINY_WAV = silentWav();

test("recording page probes HEAD, shows busy state, and downloads each available stream", async ({
  page,
}) => {
  let releaseHead = () => {};
  const holdHead = new Promise<void>((resolve) => {
    releaseHead = resolve;
  });
  const headStreams: string[] = [];

  await playBack(page, {
    [`/recordings/${DUAL_STREAM.id}`]: DUAL_STREAM,
    "/detections": { items: [DETECTION], next_cursor: null },
  });
  // Mirrors the Station API's real Content-Disposition headers (recordings.py):
  // `inline; filename="{recording_id}_{stream}{ext}"`. Browser downloads bypass
  // `page.route` against `vite preview` (as in export.spec.ts), so Chromium's
  // Content-Disposition precedence over `<a download>` cannot be tested here;
  // this spec asserts the HEAD probe, busy state, download URL, and preserved
  // extension instead of claiming Chromium overrides the API's id header.
  await page.route(`**/api/v1/recordings/${DUAL_STREAM.id}/audio*`, async (route) => {
    const url = new URL(route.request().url());
    const stream = url.searchParams.get("stream") ?? "processed";
    const isRaw = stream === "raw";
    const ext = isRaw ? ".flac" : ".wav";
    const contentType = isRaw ? "audio/flac" : "audio/wav";
    const headers = {
      "Content-Disposition": `inline; filename="${DUAL_STREAM.id}_${stream}${ext}"`,
    };
    if (route.request().method() === "HEAD") {
      headStreams.push(stream);
      if (isRaw) await holdHead;
      await route.fulfill({ status: 200, contentType, headers });
      return;
    }
    await route.fulfill({ status: 200, contentType, headers, body: TINY_WAV });
  });

  await page.goto(`/timeline/recordings/${DUAL_STREAM.id}`);
  const rawLink = page.getByRole("link", { name: "Download raw audio" });
  const processedLink = page.getByRole("link", { name: "Download processed audio" });
  await expect(rawLink).toBeVisible();
  await expect(processedLink).toBeVisible();
  expect(await rawLink.getAttribute("download")).not.toContain(DUAL_STREAM.id);
  expect(await processedLink.getAttribute("download")).not.toContain(DUAL_STREAM.id);

  const rawDownload = page.waitForEvent("download");
  await rawLink.click();
  await expect(rawLink).toHaveAttribute("aria-busy", "true");
  const status = page.getByTestId("recording-download-status");
  await expect(status).toHaveAttribute("role", "status");
  await expect(status).toContainText("Preparing download");

  releaseHead();
  const savedRaw = await rawDownload;
  expect(new URL(savedRaw.url()).pathname).toBe(`/api/v1/recordings/${DUAL_STREAM.id}/audio`);
  expect(new URL(savedRaw.url()).searchParams.get("stream")).toBe("raw");
  expect(savedRaw.suggestedFilename()).toMatch(/_raw\.flac$/);
  await expect(rawLink).not.toHaveAttribute("aria-busy", "true");
  await expect(status).toHaveCount(0);

  const processedDownload = page.waitForEvent("download");
  await processedLink.click();
  const savedProcessed = await processedDownload;
  expect(new URL(savedProcessed.url()).pathname).toBe(`/api/v1/recordings/${DUAL_STREAM.id}/audio`);
  expect(new URL(savedProcessed.url()).searchParams.get("stream")).toBe("processed");
  expect(savedProcessed.suggestedFilename()).toMatch(/_processed\.wav$/);
  expect(headStreams).toEqual(["raw", "processed"]);
});

test("recording page omits unavailable streams and shows 404/500 errors inline without downloading", async ({
  page,
}) => {
  await playBack(page, {
    [`/recordings/${RAW_ONLY.id}`]: RAW_ONLY,
    "/detections": { items: [], next_cursor: null },
  });
  let headStatus = 404;
  await page.route(`**/api/v1/recordings/${RAW_ONLY.id}/audio*`, async (route) => {
    if (route.request().method() === "HEAD") {
      await route.fulfill({
        status: headStatus,
        contentType: "application/problem+json",
      });
      return;
    }
    await route.fulfill({ status: 200, contentType: "audio/wav", body: TINY_WAV });
  });

  await page.goto(`/timeline/recordings/${RAW_ONLY.id}`);
  const rawLink = page.getByRole("link", { name: "Download raw audio" });
  await expect(rawLink).toBeVisible();
  await expect(page.getByRole("link", { name: "Download processed audio" })).toHaveCount(0);

  let downloads = 0;
  page.on("download", () => {
    downloads += 1;
  });

  await rawLink.click();
  const alert = page.getByTestId("recording-download-error");
  await expect(alert).toBeVisible();
  await expect(alert).toHaveAttribute("role", "alert");
  await expect(alert).toContainText("The station does not have this.");
  expect(downloads).toBe(0);

  headStatus = 500;
  await rawLink.click();
  await expect(alert).toContainText("The station ran into an internal error.");
  expect(downloads).toBe(0);
});

test("deleted recording shows no download controls on its page", async ({ page }) => {
  const deleted: Schemas["Recording"] = {
    ...DUAL_STREAM,
    raw: { ...DUAL_STREAM.raw, available: false, audio_url: null },
    processed: DUAL_STREAM.processed
      ? { ...DUAL_STREAM.processed, available: false, audio_url: null }
      : null,
    deleted_at: "2026-12-06T08:00:00Z",
    deletion_reason: "retention",
  };
  await playBack(page, {
    [`/recordings/${deleted.id}`]: deleted,
    "/detections": { items: [], next_cursor: null },
  });
  await page.goto(`/timeline/recordings/${deleted.id}`);
  await expect(page.getByTestId("recording-page")).toContainText("Audio deleted");
  await expect(page.getByRole("link", { name: "Download raw audio" })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Download processed audio" })).toHaveCount(0);
});

test("recording inspector offers available stream downloads and is keyboard reachable", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page);
  await page.route("**/api/v1/recordings/*/audio*", async (route) => {
    const url = new URL(route.request().url());
    const id = url.pathname.split("/")[4] ?? "recording";
    const stream = url.searchParams.get("stream") ?? "processed";
    await route.fulfill({
      status: 200,
      contentType: "audio/wav",
      headers: { "Content-Disposition": `inline; filename="${id}_${stream}.wav"` },
      body: route.request().method() === "HEAD" ? undefined : TINY_WAV,
    });
  });

  await page.goto("/timeline");
  const rows = page.getByTestId("timeline-recordings").getByRole("button");
  await rows.nth(recorded.recordings.today.items.indexOf(DUAL_STREAM)).click();

  const shown = details(page, phone).getByTestId("recording-details");
  const rawLink = shown.getByRole("link", { name: "Download raw audio" });
  const processedLink = shown.getByRole("link", { name: "Download processed audio" });
  await expect(rawLink).toBeVisible();
  await expect(processedLink).toBeVisible();

  const download = page.waitForEvent("download");
  if (phone) {
    await rawLink.click();
  } else {
    await rawLink.focus();
    await expect(rawLink).toBeFocused();
    await page.keyboard.press("Enter");
  }
  const saved = await download;
  expect(new URL(saved.url()).pathname).toBe(`/api/v1/recordings/${DUAL_STREAM.id}/audio`);
  expect(new URL(saved.url()).searchParams.get("stream")).toBe("raw");
  expect(saved.suggestedFilename()).toMatch(/_raw\.wav$/);

  if (phone) {
    await details(page, true).getByRole("button", { name: "Close" }).click();
    await expect(details(page, true)).toHaveCount(0);
  }
  await rows.nth(recorded.recordings.today.items.indexOf(RAW_ONLY)).click();
  await expect(shown.getByRole("link", { name: "Download raw audio" })).toBeVisible();
  await expect(shown.getByRole("link", { name: "Download processed audio" })).toHaveCount(0);
});

test("detection inspector downloads the clip, omits absent clips, and shows errors inline", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const withoutClip: Schemas["Detection"] = {
    ...DETECTION,
    id: "01a2474d-2dff-7f46-9f1c-a94fdfad4298",
    clip_url: null,
  };
  let clipStatus = 200;
  await playBack(page, {
    "/detections": { items: [DETECTION, withoutClip], next_cursor: null },
  });
  await page.route(`**/api/v1/detections/${DETECTION.id}/clip`, async (route) => {
    if (clipStatus !== 200) {
      await route.fulfill({ status: clipStatus, contentType: "application/problem+json" });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "audio/flac",
      headers: { "Content-Disposition": `inline; filename="${DETECTION.id}.flac"` },
      body: route.request().method() === "HEAD" ? undefined : TINY_WAV,
    });
  });

  await page.goto("/discover");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await rows.first().click();

  const shown = details(page, phone).getByTestId("detection-details");
  const clipLink = shown.getByRole("link", { name: "Download clip" });
  await expect(clipLink).toBeVisible();
  expect(await clipLink.getAttribute("download")).not.toContain(DETECTION.id);

  const download = page.waitForEvent("download");
  await clipLink.click();
  const saved = await download;
  expect(new URL(saved.url()).pathname).toBe(`/api/v1/detections/${DETECTION.id}/clip`);
  expect(saved.suggestedFilename()).toMatch(/\.flac$/);

  let extraDownloads = 0;
  page.on("download", () => {
    extraDownloads += 1;
  });
  clipStatus = 500;
  await clipLink.click();
  const alert = shown.getByTestId("detection-download-error");
  await expect(alert).toBeVisible();
  await expect(alert).toHaveAttribute("role", "alert");
  await expect(alert).toContainText("The station ran into an internal error.");
  expect(extraDownloads).toBe(0);

  if (phone) {
    await details(page, true).getByRole("button", { name: "Close" }).click();
    await expect(details(page, true)).toHaveCount(0);
  }
  await rows.nth(1).click();
  await expect(shown.getByText("Clip not available")).toBeVisible();
  await expect(shown.getByRole("link", { name: "Download clip" })).toHaveCount(0);
});

test("a signed-in viewer on a read-only station may download recording audio and clips", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page, {
    "/info": {
      ...recorded.info,
      setup_required: false,
      auth_methods: ["password"],
      writes_enabled: false,
    },
    "/auth/session": VIEWER_SESSION,
    [`/recordings/${DUAL_STREAM.id}`]: DUAL_STREAM,
    "/detections": { items: [DETECTION], next_cursor: null },
  });
  await page.route("**/api/v1/recordings/*/audio*", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "audio/wav",
      body: route.request().method() === "HEAD" ? undefined : TINY_WAV,
    });
  });
  await page.route("**/api/v1/detections/*/clip", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "audio/wav",
      body: route.request().method() === "HEAD" ? undefined : TINY_WAV,
    });
  });

  await page.goto(`/timeline/recordings/${DUAL_STREAM.id}`);
  const recDownload = page.waitForEvent("download");
  await page.getByRole("link", { name: "Download raw audio" }).click();
  expect(new URL((await recDownload).url()).pathname).toBe(
    `/api/v1/recordings/${DUAL_STREAM.id}/audio`,
  );

  await page.getByTestId("recording-page-detections").getByRole("button").first().click();
  const clipDownload = page.waitForEvent("download");
  await details(page, phone).getByRole("link", { name: "Download clip" }).click();
  expect(new URL((await clipDownload).url()).pathname).toBe(
    `/api/v1/detections/${DETECTION.id}/clip`,
  );
});
