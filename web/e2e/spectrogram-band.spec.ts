// Spectrogram frequency band (R2): sample-rate presets, free kHz bounds,
// axis labels, clipped/hidden detection overlays, and inline refusal of invalid
// ranges without sending a request — on both the recording page and the
// recording inspector panel.
import { expect, type Page, test } from "@playwright/test";
import { onPhone, playBack, recorded, type Schemas } from "./api.ts";

const ULTRASONIC = recorded.recordings.today.items.find(
  (item) => item.sample_rate_hz > 300_000 && item.raw.available,
) as Schemas["Recording"];

// Real payload shape produced by every current analyzer (no per-detection
// frequency bounds in `details`): drawn as a top-edge time-span marker.
const BIRD_DET: Schemas["Detection"] = {
  ...(recorded.detections.today.items[0] as Schemas["Detection"]),
  id: "01a2474d-2dff-7f46-9f1c-a94fdfad4297",
  recording_id: ULTRASONIC.id,
  analyzer: "birdnet",
  offset_s: 2,
  started_at: new Date(Date.parse(ULTRASONIC.started_at) + 2_000).toISOString(),
  ended_at: new Date(Date.parse(ULTRASONIC.started_at) + 5_000).toISOString(),
  details: {},
};

// Future payload shape once an analyzer reports per-detection frequency bounds
// (`min_frequency_hz`/`max_frequency_hz`): no current analyzer writes these
// keys, so this fixture exercises the bounded frequency-box rendering, clipping
// and out-of-band hiding.
const BAT_DET: Schemas["Detection"] = {
  ...BIRD_DET,
  id: "01a2474d-2dff-7f46-9f1c-a94fdfad4298",
  analyzer: "bats",
  species_id: "pipistrellus-pipistrellus",
  scientific_name: "Pipistrellus pipistrellus",
  common_name: "Common Pipistrelle",
  offset_s: 6,
  started_at: new Date(Date.parse(ULTRASONIC.started_at) + 6_000).toISOString(),
  ended_at: new Date(Date.parse(ULTRASONIC.started_at) + 8_000).toISOString(),
  details: { min_frequency_hz: 40_000, max_frequency_hz: 80_000 },
};

function makeWav(seconds: number, rate = 8_000): Buffer {
  const samples = Math.round(seconds * rate);
  const data = Buffer.alloc(samples * 2);
  const head = Buffer.alloc(44);
  head.write("RIFF", 0);
  head.writeUInt32LE(36 + data.length, 4);
  head.write("WAVEfmt ", 8);
  head.writeUInt32LE(16, 16);
  head.writeUInt16LE(1, 20);
  head.writeUInt16LE(1, 22);
  head.writeUInt32LE(rate, 24);
  head.writeUInt32LE(rate * 2, 28);
  head.writeUInt16LE(2, 32);
  head.writeUInt16LE(16, 34);
  head.write("data", 36);
  head.writeUInt32LE(data.length, 40);
  return Buffer.concat([head, data]);
}

const WAV_AUDIO = makeWav(ULTRASONIC.duration_s);

function details(page: Page, phone: boolean) {
  return page.getByTestId(phone ? "inspector-sheet" : "inspector");
}

function waitSpectrogram(
  page: Page,
  recordingId: string,
  expected: { min: string | null; max: string | null },
) {
  return page.waitForResponse((response) => {
    const url = new URL(response.url());
    return (
      url.pathname === `/api/v1/recordings/${recordingId}/spectrogram` &&
      url.searchParams.get("min_frequency_hz") === expected.min &&
      url.searchParams.get("max_frequency_hz") === expected.max
    );
  });
}

test("recording page changes spectrogram band via presets and free values, updates axis and detections, and refuses invalid input", async ({
  page,
}) => {
  const requests: URL[] = [];
  await playBack(page, {
    [`/recordings/${ULTRASONIC.id}`]: { ...ULTRASONIC, detection_count: 2 },
    "/detections": { items: [BIRD_DET, BAT_DET], next_cursor: null },
  });
  await page.route("**/api/v1/recordings/*/audio*", (route) =>
    route.fulfill({ status: 200, contentType: "audio/wav", body: WAV_AUDIO }),
  );
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname === `/api/v1/recordings/${ULTRASONIC.id}/spectrogram`) {
      requests.push(url);
    }
  });

  await page.goto(`/timeline/recordings/${ULTRASONIC.id}`);
  const spectrogram = page.getByTestId("spectrogram");
  await expect(spectrogram).toHaveAttribute("data-state", "ok");
  // Default 384 kHz recording starts at 0-150 kHz: unbounded detection is a
  // top-edge time marker, bounded detection is a frequency box.
  await expect(spectrogram.getByTestId("spectrogram-preset-full")).toBeVisible();
  await expect(spectrogram.getByTestId("spectrogram-preset-ultrasonic")).toBeVisible();
  await expect(spectrogram.getByTestId("spectrogram-preset-audible")).toBeVisible();
  await expect(spectrogram.getByTestId("spectrogram-detection")).toHaveCount(2);
  await expect(spectrogram.locator(`[data-detection-id="${BIRD_DET.id}"]`)).toHaveAttribute(
    "data-shape",
    "marker",
  );
  await expect(spectrogram.locator(`[data-detection-id="${BAT_DET.id}"]`)).toHaveAttribute(
    "data-shape",
    "box",
  );

  // Ultrasonic preset (9-150 kHz): updates request and axis ticks; unbounded
  // detection remains a top-edge time marker (never falsely clipped to a band).
  const ultrasonicRes = waitSpectrogram(page, ULTRASONIC.id, { min: "9000", max: "150000" });
  await spectrogram.getByTestId("spectrogram-preset-ultrasonic").click();
  await ultrasonicRes;
  await expect(spectrogram).toHaveAttribute("data-state", "ok");
  await expect(spectrogram.getByTestId("spectrogram-preset-ultrasonic")).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect(spectrogram.getByTestId("spectrogram-freq-axis").locator("span")).toHaveText([
    "150",
    "103",
    "56",
    "9",
  ]);
  const birdMarker = spectrogram.locator(`[data-detection-id="${BIRD_DET.id}"]`);
  await expect(birdMarker).toHaveAttribute("data-shape", "marker");
  await expect(birdMarker).not.toHaveAttribute("data-clipped-bottom", "true");

  // Free values (30-120 kHz): unbounded detection stays a top-edge time marker;
  // bounded bat detection maps accurately inside [30, 120] kHz (40-80 kHz -> top 44.44%, height 44.44%).
  const customRes = waitSpectrogram(page, ULTRASONIC.id, { min: "30000", max: "120000" });
  await spectrogram.getByTestId("spectrogram-min-freq").fill("30");
  await spectrogram.getByTestId("spectrogram-max-freq").fill("120");
  await spectrogram.getByTestId("spectrogram-band-apply").click();
  await customRes;
  await expect(spectrogram).toHaveAttribute("data-state", "ok");
  await expect(spectrogram.getByTestId("spectrogram-detection")).toHaveCount(2);
  await expect(birdMarker).toHaveAttribute("data-shape", "marker");
  const batBox = spectrogram.locator(`[data-detection-id="${BAT_DET.id}"]`);
  await expect(batBox).toHaveAttribute("data-shape", "box");
  const batGeometry = await batBox.evaluate((el) => ({
    top: Number.parseFloat(el.style.top),
    height: Number.parseFloat(el.style.height),
  }));
  expect(batGeometry.top).toBeCloseTo((40 / 90) * 100, 1);
  expect(batGeometry.height).toBeCloseTo((40 / 90) * 100, 1);

  // Audible preset (0-24 kHz): hides the bounded bat detection (40-80 kHz)
  // completely while keeping the unbounded top-edge time marker visible.
  const audibleRes = waitSpectrogram(page, ULTRASONIC.id, { min: null, max: "24000" });
  await spectrogram.getByTestId("spectrogram-preset-audible").click();
  await audibleRes;
  await expect(spectrogram).toHaveAttribute("data-state", "ok");
  await expect(spectrogram.locator(`[data-detection-id="${BAT_DET.id}"]`)).toHaveCount(0);
  await expect(birdMarker).toHaveAttribute("data-shape", "marker");

  // Full band preset (0-192 kHz): omits both defaults, axis runs from 192 down to 0.
  const fullRes = waitSpectrogram(page, ULTRASONIC.id, { min: null, max: null });
  await spectrogram.getByTestId("spectrogram-preset-full").click();
  await fullRes;
  await expect(spectrogram).toHaveAttribute("data-state", "ok");
  await expect(spectrogram.getByTestId("spectrogram-freq-axis").locator("span").first()).toHaveText(
    "192",
  );

  // Invalid inputs: lower >= upper and above Nyquist are refused with reason and send no request.
  const countBefore = requests.length;
  await spectrogram.getByTestId("spectrogram-min-freq").fill("80");
  await spectrogram.getByTestId("spectrogram-max-freq").fill("20");
  await spectrogram.getByTestId("spectrogram-band-apply").click();
  await expect(spectrogram.getByTestId("spectrogram-band-error")).toContainText(
    "Lower frequency must be below upper frequency",
  );
  await expect(spectrogram.getByTestId("spectrogram-min-freq")).toHaveAttribute(
    "aria-invalid",
    "true",
  );
  expect(requests.length).toBe(countBefore);

  await spectrogram.getByTestId("spectrogram-min-freq").fill("0");
  await spectrogram.getByTestId("spectrogram-max-freq").fill("250");
  await spectrogram.getByTestId("spectrogram-band-apply").click();
  await expect(spectrogram.getByTestId("spectrogram-band-error")).toContainText("192 kHz");
  await expect(spectrogram.getByTestId("spectrogram-max-freq")).toHaveAttribute(
    "aria-invalid",
    "true",
  );
  expect(requests.length).toBe(countBefore);
});

test("a 48 kHz recording offers only full band preset and refuses values above 24 kHz Nyquist", async ({
  page,
}) => {
  const audibleOnly: Schemas["Recording"] = {
    ...ULTRASONIC,
    sample_rate_hz: 48_000,
    raw: { ...ULTRASONIC.raw, sample_rate_hz: 48_000 },
  };
  const requests: URL[] = [];
  await playBack(page, {
    [`/recordings/${audibleOnly.id}`]: audibleOnly,
    "/detections": { items: [], next_cursor: null },
  });
  await page.route("**/api/v1/recordings/*/audio*", (route) =>
    route.fulfill({ status: 200, contentType: "audio/wav", body: WAV_AUDIO }),
  );
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname === `/api/v1/recordings/${audibleOnly.id}/spectrogram`) {
      requests.push(url);
    }
  });

  await page.goto(`/timeline/recordings/${audibleOnly.id}`);
  const spectrogram = page.getByTestId("spectrogram");
  await expect(spectrogram).toHaveAttribute("data-state", "ok");
  await expect(spectrogram.getByTestId("spectrogram-preset-full")).toBeVisible();
  await expect(spectrogram.getByTestId("spectrogram-preset-ultrasonic")).toHaveCount(0);

  const countBefore = requests.length;
  await spectrogram.getByTestId("spectrogram-max-freq").fill("30");
  await spectrogram.getByTestId("spectrogram-band-apply").click();
  await expect(spectrogram.getByTestId("spectrogram-band-error")).toContainText("24 kHz");
  expect(requests.length).toBe(countBefore);
});

test("the recording inspector panel offers the same frequency band controls", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page);

  await page.goto("/timeline");
  const index = recorded.recordings.today.items.indexOf(ULTRASONIC);
  await page.getByTestId("timeline-recordings").getByRole("button").nth(index).click();

  const inspector = details(page, phone).getByTestId("recording-details");
  const spectrogram = inspector.getByTestId("spectrogram");
  await expect(spectrogram).toHaveAttribute("data-state", "ok");

  const ultrasonicRes = waitSpectrogram(page, ULTRASONIC.id, { min: "9000", max: "150000" });
  await spectrogram.getByTestId("spectrogram-preset-ultrasonic").click();
  await ultrasonicRes;
  await expect(spectrogram).toHaveAttribute("data-state", "ok");
  await expect(spectrogram.getByTestId("spectrogram-preset-ultrasonic")).toHaveAttribute(
    "aria-pressed",
    "true",
  );
});

test("the recording inspector pages detections up to 1000 and notes when more exist", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const twoPageRec: Schemas["Recording"] = {
    ...ULTRASONIC,
    id: "01a24749-990a-7177-9f28-40a4b03d1aa1",
    detection_count: 150,
  };
  const cappedRec: Schemas["Recording"] = {
    ...ULTRASONIC,
    id: "01a24749-990a-7177-9f28-40a4b03d1aa2",
    started_at: new Date(Date.parse(ULTRASONIC.started_at) - 60_000).toISOString(),
    detection_count: 1200,
  };

  function makeBatch(recording: Schemas["Recording"], count: number, offset: number) {
    const startMs = Date.parse(recording.started_at);
    return Array.from({ length: count }, (_, idx) => {
      const n = offset + idx;
      const sec = (n % 90) * 0.1;
      return {
        ...BIRD_DET,
        id: `${recording.id.slice(0, 8)}-0000-7000-8000-${String(n).padStart(12, "0")}`,
        recording_id: recording.id,
        offset_s: sec,
        started_at: new Date(startMs + Math.round(sec * 1000)).toISOString(),
        ended_at: new Date(startMs + Math.round((sec + 0.1) * 1000)).toISOString(),
        details: {},
      };
    });
  }

  const cursorsSeen: Array<string | null> = [];
  await playBack(page, {
    "/recordings": { items: [twoPageRec, cappedRec], next_cursor: null },
  });
  await page.route("**/api/v1/detections?*", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname !== "/api/v1/detections") {
      await route.fallback();
      return;
    }
    const recId = url.searchParams.get("recording_id");
    const cursor = url.searchParams.get("cursor");
    cursorsSeen.push(cursor);
    if (recId === twoPageRec.id) {
      const body =
        cursor === null
          ? { items: makeBatch(twoPageRec, 100, 0), next_cursor: "p2" }
          : { items: makeBatch(twoPageRec, 50, 100), next_cursor: null };
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(body),
      });
      return;
    }
    if (recId === cappedRec.id) {
      const body =
        cursor === null
          ? { items: makeBatch(cappedRec, 500, 0), next_cursor: "c2" }
          : { items: makeBatch(cappedRec, 500, 500), next_cursor: "c3" };
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(body),
      });
      return;
    }
    await route.fallback();
  });

  await page.goto("/timeline");
  const rows = page.getByTestId("timeline-recordings").getByRole("button");

  // 150 detections across two pages: every marker is shown and no cap notice appears.
  await rows.nth(0).click();
  const inspector = details(page, phone).getByTestId("recording-details");
  const spectrogram = inspector.getByTestId("spectrogram");
  await expect(spectrogram).toHaveAttribute("data-state", "ok");
  await expect(spectrogram.getByTestId("spectrogram-detection")).toHaveCount(150);
  await expect(inspector.getByTestId("recording-detections-capped")).toHaveCount(0);

  if (phone) {
    await details(page, true).getByRole("button", { name: "Close" }).click();
    await expect(details(page, true)).toHaveCount(0);
  }

  // >1000 detections: stops after two 500-item pages (never requests cursor "c3") and notes the cap.
  await rows.nth(1).click();
  await expect(spectrogram).toHaveAttribute("data-state", "ok");
  await expect(spectrogram.getByTestId("spectrogram-detection")).toHaveCount(1000);
  await expect(inspector.getByTestId("recording-detections-capped")).toContainText("1,000");
  expect(cursorsSeen).not.toContain("c3");
});
