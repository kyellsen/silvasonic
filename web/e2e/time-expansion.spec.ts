// Time expansion for ultrasonic audio (> 96 kHz): 10x slower playback in both
// the detection inspector and the recording inspector, Range windowing on long
// recordings, single active sound across the app, stop on leaving the page,
// keyboard/screen-reader names, German/English wording, and 44 px phone targets.
import { expect, type Page, type Route, test } from "@playwright/test";
import { onPhone, playBack, recorded, type Schemas } from "./api.ts";

const MIN_HIT_PX = 44;

const ULTRASONIC_REC = recorded.recordings.today.items.find(
  (item) => item.sample_rate_hz > 96_000 && item.raw.available,
) as Schemas["Recording"];

const AUDIBLE_REC = recorded.recordings.today.items.find(
  (item) => item.sample_rate_hz <= 96_000 && item.raw.available,
) as Schemas["Recording"];

const BASE_DET = recorded.detections.season.items[0] as Schemas["Detection"];

const BAT_DET: Schemas["Detection"] = {
  ...BASE_DET,
  id: "01a2474d-2dff-7f46-9f1c-a94fdfad9901",
  recording_id: ULTRASONIC_REC.id,
  microphone_id: ULTRASONIC_REC.microphone_id,
  analyzer: "bats",
  species_id: "pipistrellus-pipistrellus",
  scientific_name: "Pipistrellus pipistrellus",
  common_name: "Common Pipistrelle",
  started_at: "2026-12-05T17:38:46Z",
  ended_at: "2026-12-05T17:38:49Z",
  offset_s: 2,
  clip_url: "/api/v1/detections/01a2474d-2dff-7f46-9f1c-a94fdfad9901/clip",
  details: {
    clip_start_s: 1,
    clip_end_s: 4,
    window_count: 3,
    mean_confidence: 0.91,
  },
};

const BIRD_DET: Schemas["Detection"] = {
  ...BASE_DET,
  id: "01a2474d-2dff-7f46-9f1c-a94fdfad9902",
  recording_id: AUDIBLE_REC.id,
  microphone_id: AUDIBLE_REC.microphone_id,
  analyzer: "birdnet",
  species_id: "turdus-merula",
  scientific_name: "Turdus merula",
  common_name: "Eurasian Blackbird",
  started_at: "2026-12-05T17:38:40Z",
  ended_at: "2026-12-05T17:38:43Z",
  offset_s: 0,
  clip_url: "/api/v1/detections/01a2474d-2dff-7f46-9f1c-a94fdfad9902/clip",
};

const LONG_ULTRASONIC_REC: Schemas["Recording"] = {
  ...ULTRASONIC_REC,
  id: "01a2474f-03b2-71dd-8c1c-f1dcb80fa999",
  duration_s: 60,
  detection_count: 1,
  raw: {
    ...ULTRASONIC_REC.raw,
    available: true,
    sample_rate_hz: 384_000,
    size_bytes: 44 + 60 * 384_000 * 2,
    audio_url: "/api/v1/recordings/01a2474f-03b2-71dd-8c1c-f1dcb80fa999/audio?stream=raw",
  },
  processed: {
    available: true,
    sample_rate_hz: 48_000,
    size_bytes: 44 + 60 * 48_000 * 2,
    audio_url: "/api/v1/recordings/01a2474f-03b2-71dd-8c1c-f1dcb80fa999/audio?stream=processed",
  },
};

const LONG_REC_BAT_DET: Schemas["Detection"] = {
  ...BAT_DET,
  id: "01a2474d-2dff-7f46-9f1c-a94fdfad9903",
  recording_id: LONG_ULTRASONIC_REC.id,
  offset_s: 24,
  started_at: new Date(Date.parse(LONG_ULTRASONIC_REC.started_at) + 24_000).toISOString(),
  ended_at: new Date(Date.parse(LONG_ULTRASONIC_REC.started_at) + 26_000).toISOString(),
};

/** Builds a valid 16-bit mono WAV header for `durationS` at `sampleRateHz`. */
function makeWavHeader(durationS: number, sampleRateHz: number): Buffer {
  const frames = Math.round(durationS * sampleRateHz);
  const dataSize = frames * 2;
  const head = Buffer.alloc(44);
  head.write("RIFF", 0);
  head.writeUInt32LE(36 + dataSize, 4);
  head.write("WAVEfmt ", 8);
  head.writeUInt32LE(16, 16);
  head.writeUInt16LE(1, 20);
  head.writeUInt16LE(1, 22);
  head.writeUInt32LE(sampleRateHz, 24);
  head.writeUInt32LE(sampleRateHz * 2, 28);
  head.writeUInt16LE(2, 32);
  head.writeUInt16LE(16, 34);
  head.write("data", 36);
  head.writeUInt32LE(dataSize, 40);
  return head;
}

/** Serves a virtual WAV of arbitrary duration with RFC 9110 Range responses. */
async function fulfillVirtualWav(
  route: Route,
  durationS: number,
  sampleRateHz: number,
  trace?: { ranges: string[]; bytesServed: number },
): Promise<void> {
  const head = makeWavHeader(durationS, sampleRateHz);
  const totalBytes = 44 + Math.round(durationS * sampleRateHz) * 2;
  const rangeHeader = route.request().headers().range;
  if (rangeHeader && trace) trace.ranges.push(rangeHeader);
  if (rangeHeader) {
    const match = /^bytes=(\d+)-(\d*)$/.exec(rangeHeader);
    if (match?.[1]) {
      const start = Number(match[1]);
      const end = match[2] ? Math.min(Number(match[2]), totalBytes - 1) : totalBytes - 1;
      const length = end - start + 1;
      if (trace) trace.bytesServed += length;
      const body = Buffer.alloc(length);
      if (start < 44) {
        const copyLen = Math.min(44 - start, length);
        head.copy(body, 0, start, start + copyLen);
      }
      await route.fulfill({
        status: 206,
        contentType: "audio/wav",
        headers: {
          "Accept-Ranges": "bytes",
          "Content-Range": `bytes ${start}-${end}/${totalBytes}`,
          "Content-Length": String(length),
        },
        body,
      });
      return;
    }
  }
  if (trace) trace.bytesServed += totalBytes;
  const body = Buffer.alloc(totalBytes);
  head.copy(body, 0);
  await route.fulfill({
    status: 200,
    contentType: "audio/wav",
    headers: { "Accept-Ranges": "bytes", "Content-Length": String(totalBytes) },
    body,
  });
}

interface AudioProbeState {
  activeContexts: number;
  activeSources: number;
  totalStarts: number;
  totalStops: number;
  totalCloses: number;
}

/**
 * Wraps Web Audio so tests verify real AudioContext/source teardown, not only UI state.
 *
 * The function runs in the page as text, without the helpers Playwright's compiler adds to this
 * file, so it uses no class fields: they compile into calls to those helpers. The probe is
 * published last, so that a wrapper that failed to install is reported instead of counting zero.
 */
async function installAudioProbe(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const probe: AudioProbeState = {
      activeContexts: 0,
      activeSources: 0,
      totalStarts: 0,
      totalStops: 0,
      totalCloses: 0,
    };
    const closed = new WeakSet<AudioContext>();
    const OrigCtx = window.AudioContext;
    if (typeof OrigCtx !== "function") return;
    class TrackedAudioContext extends OrigCtx {
      constructor(options?: AudioContextOptions) {
        super(options);
        probe.activeContexts += 1;
      }
      override createBufferSource(): AudioBufferSourceNode {
        const source = super.createBufferSource();
        let active = false;
        const origStart = source.start.bind(source);
        const origStop = source.stop.bind(source);
        source.start = (...args: Parameters<AudioBufferSourceNode["start"]>) => {
          if (!active) {
            active = true;
            probe.activeSources += 1;
            probe.totalStarts += 1;
          }
          return origStart(...args);
        };
        source.stop = (...args: Parameters<AudioBufferSourceNode["stop"]>) => {
          if (active) {
            active = false;
            probe.activeSources = Math.max(0, probe.activeSources - 1);
            probe.totalStops += 1;
          }
          return origStop(...args);
        };
        source.addEventListener("ended", () => {
          if (active) {
            active = false;
            probe.activeSources = Math.max(0, probe.activeSources - 1);
          }
        });
        return source;
      }
      override close(): Promise<void> {
        if (!closed.has(this)) {
          closed.add(this);
          probe.activeContexts = Math.max(0, probe.activeContexts - 1);
          probe.totalCloses += 1;
        }
        return super.close();
      }
    }
    window.AudioContext = TrackedAudioContext as unknown as typeof AudioContext;
    (window as unknown as { __audioProbe?: AudioProbeState }).__audioProbe = probe;
  });
}

function readAudioProbe(page: Page): Promise<AudioProbeState> {
  return page.evaluate(() => {
    const state = (window as unknown as { __audioProbe?: AudioProbeState }).__audioProbe;
    if (!state) throw new Error("audio probe was not installed");
    return { ...state };
  });
}

function inspector(page: Page, phone: boolean) {
  return page.getByTestId(phone ? "inspector-sheet" : "inspector");
}

async function expectPhoneTouchTargets(page: Page, containerSelector: string): Promise<void> {
  const report = await page.evaluate((selector) => {
    const root = document.querySelector(selector);
    if (!root) return { missing: true, controls: [], overflow: 0 };
    const controls = [
      ...root.querySelectorAll<HTMLElement>("button, input[type='range'], a[href]"),
    ].map((el) => {
      const rect = el.getBoundingClientRect();
      return {
        label:
          el.getAttribute("aria-label") ??
          (el.textContent ?? "").trim() ??
          el.getAttribute("data-testid") ??
          el.tagName,
        width: Math.round(rect.width * 10) / 10,
        height: Math.round(rect.height * 10) / 10,
      };
    });
    const doc = document.documentElement;
    return {
      missing: false,
      controls,
      overflow: doc.scrollWidth - doc.clientWidth,
    };
  }, containerSelector);

  expect(report.missing).toBe(false);
  expect(report.overflow).toBeLessThanOrEqual(0);
  expect(report.controls.length).toBeGreaterThan(0);
  for (const control of report.controls) {
    expect(
      control.width,
      `control "${control.label}" width ${control.width}px < ${MIN_HIT_PX}px`,
    ).toBeGreaterThanOrEqual(MIN_HIT_PX);
    expect(
      control.height,
      `control "${control.label}" height ${control.height}px < ${MIN_HIT_PX}px`,
    ).toBeGreaterThanOrEqual(MIN_HIT_PX);
  }
}

test("detection inspector offers 10x time expansion only above 96 kHz, enforces one sound at a time, and stops on leaving the page", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await installAudioProbe(page);
  await playBack(page, {
    "/detections": { items: [BAT_DET, BIRD_DET], next_cursor: null },
  });
  await page.route(`**/api/v1/detections/${BAT_DET.id}/clip`, (route) =>
    fulfillVirtualWav(route, 3, 384_000),
  );
  await page.route(`**/api/v1/detections/${BIRD_DET.id}/clip`, (route) =>
    fulfillVirtualWav(route, 3, 48_000),
  );

  await page.goto("/discover?range=season");
  const rows = page.getByTestId("discover-detections").getByRole("button");

  // 48 kHz detection: below 96 kHz nothing changes.
  await rows.nth(1).click();
  const detInspector = inspector(page, phone).getByTestId("detection-details");
  await expect(detInspector.getByRole("button", { name: "Play clip" })).toBeVisible();
  await expect(detInspector.getByTestId("time-expansion")).toHaveCount(0);

  if (phone) {
    await inspector(page, true).getByRole("button", { name: "Close" }).click();
    await expect(inspector(page, true)).toHaveCount(0);
  }

  // 384 kHz bat detection: 10x slower control appears beside the normal player.
  await rows.nth(0).click();
  const te = detInspector.getByTestId("time-expansion");
  await expect(te).toBeVisible();
  await expect(te.getByTestId("time-expansion-window")).toContainText("3 s, played as 30 s");

  const playButton = te.getByRole("button", { name: "Play 10× slower" });
  await expect(playButton).toBeVisible();
  await playButton.click();

  // Playing state: Pause button, Stop button, accessible position slider, and live AudioContext.
  const pauseButton = te.getByRole("button", { name: "Pause 10× slower" });
  await expect(pauseButton).toBeVisible();
  expect(await readAudioProbe(page)).toMatchObject({ activeContexts: 1, activeSources: 1 });
  const position = te.getByTestId("time-expansion-position");
  await expect(position).toBeVisible();
  await expect(position).toHaveAttribute("aria-label", "Time-expanded playback position");
  await expect(position).toHaveAttribute("aria-valuetext", /of 30 s/);
  const stopButton = te.getByRole("button", { name: "Stop 10× slower" });
  await expect(stopButton).toBeVisible();

  if (phone) {
    await expectPhoneTouchTargets(page, '[data-testid="time-expansion"]');
  }

  // Keyboard seeking moves the playback position.
  await position.focus();
  await page.keyboard.press("ArrowRight");
  await expect(position).not.toHaveValue("0");

  // Pause stops the active AudioBufferSourceNode; resume starts a new one.
  await pauseButton.click();
  await expect(te.getByRole("button", { name: "Play 10× slower" })).toBeVisible();
  expect(await readAudioProbe(page)).toMatchObject({ activeSources: 0 });
  await te.getByRole("button", { name: "Play 10× slower" }).click();
  await expect(pauseButton).toBeVisible();
  expect(await readAudioProbe(page)).toMatchObject({ activeSources: 1 });

  // One sound at a time: starting the normal player stops time expansion and closes its AudioContext.
  await detInspector.getByRole("button", { name: "Play clip" }).click();
  await expect(page.getByTestId("player-bar")).toBeVisible();
  await expect(te.getByRole("button", { name: "Play 10× slower" })).toBeVisible();
  await expect(te.getByTestId("time-expansion-position")).toHaveCount(0);
  expect(await readAudioProbe(page)).toMatchObject({ activeContexts: 0, activeSources: 0 });
  expect((await readAudioProbe(page)).totalCloses).toBeGreaterThanOrEqual(1);

  // Starting time expansion stops the normal player bar and opens a live AudioContext again.
  await te.getByRole("button", { name: "Play 10× slower" }).click();
  await expect(page.getByTestId("player-bar")).toHaveCount(0);
  await expect(pauseButton).toBeVisible();
  expect(await readAudioProbe(page)).toMatchObject({ activeContexts: 1, activeSources: 1 });
  const closesBeforeLeave = (await readAudioProbe(page)).totalCloses;

  // Leaving the page stops playback, closes the AudioContext, and closes the inspector cleanly.
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  if (phone) {
    await inspector(page, true).getByRole("button", { name: "Close" }).click();
    await expect(inspector(page, true)).toHaveCount(0);
  }
  const nav = page.getByTestId(phone ? "tab-bar" : "menu");
  await nav.getByRole("link", { name: "Station" }).click();
  await expect(page).toHaveURL(/\/station/);
  await expect(page.getByTestId("time-expansion")).toHaveCount(0);
  const afterLeave = await readAudioProbe(page);
  expect(afterLeave.activeContexts).toBe(0);
  expect(afterLeave.activeSources).toBe(0);
  expect(afterLeave.totalCloses).toBeGreaterThan(closesBeforeLeave);
  expect(errors).toEqual([]);
});

test("a bat BirdNET heard at 48 kHz plays as a normal clip and follows BirdNET's confidence floor", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const birdnetBat: Schemas["Detection"] = {
    ...BIRD_DET,
    id: "01a2474d-2dff-7f46-9f1c-a94fdfad9904",
    species_id: "myotis-myotis",
    scientific_name: "Myotis myotis",
    common_name: "Greater Mouse-eared Bat",
    clip_url: "/api/v1/detections/01a2474d-2dff-7f46-9f1c-a94fdfad9904/clip",
  };
  await playBack(page, { "/detections": { items: [birdnetBat], next_cursor: null } });
  let clipRequests = 0;
  await page.route(`**/api/v1/detections/${birdnetBat.id}/clip`, async (route) => {
    await fulfillVirtualWav(route, 3, 48_000);
    clipRequests += 1;
  });

  // The group holds both analyzers' bats: the lower floor, until one analyzer is chosen.
  const slider = page.getByTestId("filter-confidence");
  await page.goto("/discover?range=season&group=bat");
  await expect(slider).toHaveAttribute("min", String(recorded.settings.bats?.min_confidence));
  await page.goto("/discover?range=season&group=bat&analyzer=birdnet");
  await expect(slider).toHaveAttribute("min", String(recorded.settings.birdnet?.min_confidence));

  await page.getByTestId("discover-detections").getByRole("button").first().click();
  const details = inspector(page, phone).getByTestId("detection-details");
  await expect(details).toContainText("Greater Mouse-eared Bat");
  await expect(details.getByRole("button", { name: "Play clip" })).toBeVisible();
  // The sample rate decides, and it is known only once the clip's header was read.
  await expect.poll(() => clipRequests).toBeGreaterThan(0);
  await expect(details.getByTestId("time-expansion")).toHaveCount(0);
});

test("recording inspector plays a 10 s Range window around the detection on long > 96 kHz recordings and hides below 96 kHz", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const rawTrace = { ranges: [] as string[], bytesServed: 0 };

  await installAudioProbe(page);
  await playBack(page, {
    "/recordings": { items: [LONG_ULTRASONIC_REC, AUDIBLE_REC], next_cursor: null },
    "/detections": { items: [LONG_REC_BAT_DET], next_cursor: null },
  });
  await page.route(`**/api/v1/recordings/${LONG_ULTRASONIC_REC.id}/audio*`, (route) => {
    const stream = new URL(route.request().url()).searchParams.get("stream");
    if (stream === "raw") {
      return fulfillVirtualWav(route, 60, 384_000, rawTrace);
    }
    return fulfillVirtualWav(route, 60, 48_000);
  });

  await page.goto("/timeline");
  const rows = page.getByTestId("timeline-recordings").getByRole("button");

  // 48 kHz recording: no time expansion control.
  await rows.nth(1).click();
  const recInspector = inspector(page, phone).getByTestId("recording-details");
  await expect(recInspector.getByRole("button", { name: "Listen" })).toBeVisible();
  await expect(recInspector.getByTestId("time-expansion")).toHaveCount(0);

  if (phone) {
    await inspector(page, true).getByRole("button", { name: "Close" }).click();
    await expect(inspector(page, true)).toHaveCount(0);
  }

  // 60 s 384 kHz recording: 10 s window around the bat detection (20–30 s).
  await rows.nth(0).click();
  const te = recInspector.getByTestId("time-expansion");
  await expect(te).toBeVisible();
  await expect(te.getByTestId("time-expansion-window")).toContainText("10 s, played as 100 s");
  await expect(te.getByTestId("time-expansion-window")).toContainText("20–30 s");

  // Window slider lets keyboard/pointer users move the 10 s window.
  const windowSlider = te.getByTestId("time-expansion-window-slider");
  await expect(windowSlider).toBeVisible();

  await te.getByRole("button", { name: "Play 10× slower" }).click();
  await expect(te.getByRole("button", { name: "Pause 10× slower" })).toBeVisible();
  expect(await readAudioProbe(page)).toMatchObject({ activeContexts: 1, activeSources: 1 });
  // Exact HTTP Range requests: header prefix + [20 s, 30 s) PCM slice (never the full 46 MB WAV).
  const expectedStart = 44 + 20 * 384_000 * 2;
  const expectedEnd = 44 + 30 * 384_000 * 2 - 1;
  expect(rawTrace.ranges).toHaveLength(2);
  expect(rawTrace.ranges[0]).toMatch(/^bytes=0-/);
  expect(rawTrace.ranges[1]).toBe(`bytes=${expectedStart}-${expectedEnd}`);
  expect(rawTrace.bytesServed).toBeLessThan(8_000_000);

  if (phone) {
    await expectPhoneTouchTargets(page, '[data-testid="time-expansion"]');
  }

  // Stop button resets playback and closes the AudioContext.
  await te.getByRole("button", { name: "Stop 10× slower" }).click();
  await expect(te.getByRole("button", { name: "Play 10× slower" })).toBeVisible();
  expect(await readAudioProbe(page)).toMatchObject({ activeContexts: 0, activeSources: 0 });
});

test.describe("German wording (de-DE)", () => {
  test.use({ locale: "de-DE" });

  test("shows German labels and window text for ultrasonic clips", async ({ page }, testInfo) => {
    const phone = onPhone(testInfo.project.name);
    await playBack(page, {
      "/detections": { items: [BAT_DET], next_cursor: null },
    });
    await page.route(`**/api/v1/detections/${BAT_DET.id}/clip`, (route) =>
      fulfillVirtualWav(route, 3, 384_000),
    );

    await page.goto("/discover?range=season");
    await page.getByTestId("discover-detections").getByRole("button").first().click();

    const te = inspector(page, phone)
      .getByTestId("detection-details")
      .getByTestId("time-expansion");
    await expect(te).toBeVisible();
    await expect(te.getByTestId("time-expansion-window")).toContainText("3 s, abgespielt als 30 s");
    await expect(te.getByRole("button", { name: "10× langsamer abspielen" })).toBeVisible();
  });
});
