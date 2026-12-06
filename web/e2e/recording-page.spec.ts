// The page of a recording (routes/(station)/timeline/recordings/[id]): its
// waveform with the detections as marked stretches, played through the app's
// one player, its spectrogram and its detections. The recorded answers hold
// one recording with a detection; the test adds a second one, and serves a
// WAV it writes itself as the recording's audio, since the recording carries
// none.
import { expect, type Page, test } from "@playwright/test";
import { onPhone, playBack, recorded, type Schemas } from "./api.ts";

const RECORDING = recorded.recordings.today.items.find((item) =>
  recorded.detections.today.items.some((detection) => detection.recording_id === item.id),
) as Schemas["Recording"];
const FIRST = recorded.detections.today.items.find(
  (detection) => detection.recording_id === RECORDING?.id,
) as Schemas["Detection"];
/** A second detection, later in the same recording. */
const SECOND: Schemas["Detection"] = {
  ...FIRST,
  id: "01a2474d-2dff-7f46-9f1c-a94fdfad4298",
  offset_s: 6.5,
  started_at: new Date(Date.parse(RECORDING.started_at) + 6_500).toISOString(),
  ended_at: new Date(Date.parse(RECORDING.started_at) + 8_000).toISOString(),
};

/** A mono 16-bit WAV of a 1 kHz tone that swells and fades, as long as the recording. */
function wav(seconds: number, rate = 8_000): Buffer {
  const samples = Math.round(seconds * rate);
  const data = Buffer.alloc(samples * 2);
  for (let index = 0; index < samples; index += 1) {
    const swell = 0.15 + 0.85 * Math.abs(Math.sin((Math.PI * index) / (rate * 2.5)));
    const tone = Math.sin((2 * Math.PI * 1_000 * index) / rate);
    data.writeInt16LE(Math.round(12_000 * swell * tone), index * 2);
  }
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

const AUDIO = wav(RECORDING.duration_s);

function details(page: Page, phone: boolean) {
  return page.getByTestId(phone ? "inspector-sheet" : "inspector");
}

/** Serves the recording, its detections and its audio; returns the audio requests seen. */
async function serve(
  page: Page,
  recording: Schemas["Recording"] = RECORDING,
  detections: Schemas["Detection"][] = [FIRST, SECOND],
): Promise<URL[]> {
  const asked: URL[] = [];
  await playBack(page, {
    [`/recordings/${recording.id}`]: recording,
    "/detections": { items: detections, next_cursor: null },
  });
  await page.route("**/api/v1/recordings/*/audio*", async (route) => {
    asked.push(new URL(route.request().url()));
    // As the station does: a byte range where one is asked for, which seeking needs.
    const range = /^bytes=(\d+)-(\d*)$/.exec(route.request().headers().range ?? "");
    if (!range) {
      await route.fulfill({
        status: 200,
        contentType: "audio/wav",
        headers: { "Accept-Ranges": "bytes" },
        body: AUDIO,
      });
      return;
    }
    const first = Number(range[1]);
    const last = range[2] ? Math.min(Number(range[2]), AUDIO.length - 1) : AUDIO.length - 1;
    await route.fulfill({
      status: 206,
      contentType: "audio/wav",
      headers: {
        "Accept-Ranges": "bytes",
        "Content-Range": `bytes ${first}-${last}/${AUDIO.length}`,
      },
      body: AUDIO.subarray(first, last + 1),
    });
  });
  return asked;
}

test("the waveform marks every detection, and a marked stretch opens it", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const asked = await serve(page);
  await page.goto(`/timeline/recordings/${RECORDING.id}`);
  const waveform = page.getByTestId("waveform");
  await expect(waveform).toHaveAttribute("data-state", "ok");
  // Drawn from the standard format, read once.
  expect(asked.map((url) => url.searchParams.get("stream"))).toEqual(["processed"]);
  const stretches = waveform.locator('[part~="region"]');
  await expect(stretches).toHaveCount(2);
  await expect(page.getByTestId("recording-page-detections").getByRole("button")).toHaveCount(2);
  await expect(page.getByTestId("spectrogram")).toHaveAttribute("data-state", "ok");

  await stretches.nth(1).click();
  await expect(details(page, phone).getByTestId("detection-details")).toBeVisible();
  // Picking a stretch plays nothing.
  await expect(page.getByTestId("player-bar")).toHaveCount(0);
});

test("a click on the waveform plays the recording from there", async ({ page }, testInfo) => {
  test.skip(onPhone(testInfo.project.name), "the phone's player bar has no position slider");
  await serve(page);
  await page.goto(`/timeline/recordings/${RECORDING.id}`);
  const waveform = page.getByTestId("waveform");
  await expect(waveform).toHaveAttribute("data-state", "ok");
  const box = await waveform.getByRole("img").boundingBox();
  if (!box) throw new Error("the waveform has no box");
  // At nine tenths: past both detections.
  await page.mouse.click(box.x + box.width * 0.9, box.y + box.height / 2);
  const bar = page.getByTestId("player-bar");
  await expect(bar.getByRole("button", { name: "Pause" })).toBeVisible();
  const position = bar.getByTestId("player-position");
  await expect.poll(async () => Number(await position.inputValue())).toBeGreaterThanOrEqual(0.85);
});

test("the inspector opens a recording's page", async ({ page }, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await serve(page);
  await page.goto("/timeline");
  await page.getByTestId("timeline-recordings").getByRole("button").first().waitFor();
  const row = page
    .getByTestId("timeline-recordings")
    .getByRole("button")
    .nth(recorded.recordings.today.items.indexOf(RECORDING));
  await row.click();
  await details(page, phone).getByRole("link", { name: "Open recording" }).click();
  await expect(page).toHaveURL(new RegExp(`/timeline/recordings/${RECORDING.id}`));
  await expect(page.getByTestId("recording-page")).toBeVisible();
});

test("a recording without audio says why, and still lists its detections", async ({ page }) => {
  const missing: Schemas["Recording"] = {
    ...RECORDING,
    raw: { ...RECORDING.raw, available: false, audio_url: null },
    processed: RECORDING.processed
      ? { ...RECORDING.processed, available: false, audio_url: null }
      : RECORDING.processed,
    deleted_at: RECORDING.started_at,
    deletion_reason: "missing",
  };
  const asked = await serve(page, missing);
  await page.goto(`/timeline/recordings/${RECORDING.id}`);
  await expect(page.getByTestId("recording-page")).toContainText("Audio missing");
  await expect(page.getByTestId("waveform")).toHaveCount(0);
  await expect(page.getByTestId("recording-page-detections").getByRole("button")).toHaveCount(2);
  expect(asked).toEqual([]);
});

test("an address of no recording says so", async ({ page }) => {
  await playBack(page);
  await page.goto("/timeline/recordings/01a24749-0000-7000-8000-000000000000");
  await expect(page.getByText("Recording not found")).toBeVisible();
});
