// Detection review (WP-G1): single review actions (confirm, reject, correct
// with species picker, note, set back) across Discover, recording page and
// species page; Discover's default hiding of rejected detections and URL
// filter; sequential bulk review with ConfirmDialog and mid-run failure
// handling; role/read-only gating; German locale and dark theme.
import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { expect, type Page, type TestInfo, test } from "@playwright/test";
import { onPhone, playBack, recorded, type Schemas } from "./api.ts";

const SCREENS_DIR = process.env.SILVASONIC_REVIEW_SCREENS_DIR ?? "";

const VIEWER_USER: Schemas["User"] = {
  id: "00000000-0000-4000-8000-000000000011",
  username: "viewer",
  display_name: "Station Viewer",
  role: "viewer",
  active: true,
  language: "en",
  totp_enabled: false,
  created_at: "2026-12-02T10:00:00Z",
  last_login_at: "2026-12-09T09:00:00Z",
};

const VIEWER_SESSION: Schemas["Session"] = {
  id: "00000000-0000-4000-8000-000000000100",
  user: VIEWER_USER,
  auth_method: "password",
  created_at: "2026-12-09T09:00:00Z",
  last_used_at: "2026-12-09T11:30:00Z",
  expires_at: "2026-12-23T09:00:00Z",
  current: true,
  client: { user_agent: "Chromium", ip: "198.51.100.10" },
};

const RECORDING = recorded.recordings.today.items.find((item) =>
  recorded.detections.today.items.some((detection) => detection.recording_id === item.id),
) as Schemas["Recording"];

interface RecordedPatch {
  id: string;
  contentType: string;
  csrf: string;
  body: Schemas["DetectionUpdate"];
}

interface ReviewApiOptions {
  writesEnabled?: boolean;
  authMethods?: string[];
  session?: Schemas["Session"] | null;
  items?: Schemas["Detection"][];
  delayMs?: number;
  waitForPatch?: (id: string, body: Schemas["DetectionUpdate"], attempt: number) => Promise<void>;
  onPatch?: (
    id: string,
    body: Schemas["DetectionUpdate"],
    attempt: number,
  ) => { status: number; code: string; title: string } | null;
}

function cloneDetections(source: Schemas["Detection"][]): Schemas["Detection"][] {
  return source.map((item) => ({
    ...item,
    review: { ...item.review },
  }));
}

function detailsPanel(page: Page, phone: boolean) {
  return page.getByTestId(phone ? "inspector-sheet" : "inspector").getByTestId("detection-details");
}

function listParam(url: URL, name: string): string[] | null {
  const values = url.searchParams
    .getAll(name)
    .flatMap((value) => value.split(","))
    .filter((value) => value !== "");
  return values.length > 0 ? values : null;
}

async function capture(page: Page, testInfo: TestInfo, name: string): Promise<void> {
  if (!SCREENS_DIR) return;
  mkdirSync(SCREENS_DIR, { recursive: true });
  await page.evaluate(() =>
    Promise.all(document.getAnimations().map((anim) => anim.finished.catch(() => {}))),
  );
  await page.screenshot({
    path: join(SCREENS_DIR, `${testInfo.project.name}-${name}.png`),
    fullPage: false,
  });
}

async function setupReviewApi(page: Page, options: ReviewApiOptions = {}) {
  const store = cloneDetections(options.items ?? recorded.detections.season.items);
  const byId = new Map(store.map((item) => [item.id, item]));
  const patches: RecordedPatch[] = [];
  const detectionRequests: URL[] = [];
  let inFlight = 0;
  let maxConcurrent = 0;
  let tick = 0;

  await playBack(page, {
    "/info": {
      ...recorded.info,
      setup_required: false,
      auth_methods: options.authMethods ?? [],
      writes_enabled: options.writesEnabled ?? true,
    },
    ...(RECORDING ? { [`/recordings/${RECORDING.id}`]: RECORDING } : {}),
  });

  if ((options.authMethods ?? []).length > 0) {
    await page.route("**/api/v1/auth/session", async (route) => {
      if (!options.session) {
        await route.fulfill({
          status: 401,
          contentType: "application/problem+json",
          body: JSON.stringify({
            type: "https://docs.silvasonic.de/api/problems#unauthenticated",
            title: "Unauthenticated",
            status: 401,
            code: "unauthenticated",
          }),
        });
        return;
      }
      await route.fulfill({ status: 200, json: options.session });
    });
  }

  await page.route("**/api/v1/detections?*", async (route) => {
    const url = new URL(route.request().url());
    detectionRequests.push(url);
    if (url.searchParams.has("cursor")) {
      await route.fulfill({ status: 200, json: { items: [], next_cursor: null } });
      return;
    }
    const reviewStates = listParam(url, "review_state");
    const species = listParam(url, "species_id");
    const recordingId = url.searchParams.get("recording_id");
    const items = store.filter(
      (item) =>
        (!reviewStates || reviewStates.includes(item.review.state)) &&
        (!species || species.includes(item.species_id)) &&
        (!recordingId || item.recording_id === recordingId),
    );
    await route.fulfill({ status: 200, json: { items, next_cursor: null } });
  });

  await page.route("**/api/v1/detections/*", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const segments = url.pathname.split("/");
    const id = segments.at(-1) ?? "";
    if (segments.at(-2) !== "detections") {
      await route.fallback();
      return;
    }

    const existing = byId.get(id);
    if (!existing) {
      await route.fulfill({
        status: 404,
        contentType: "application/problem+json",
        body: JSON.stringify({
          type: "https://docs.silvasonic.de/api/problems#not_found",
          title: "Not Found",
          status: 404,
          code: "not_found",
        }),
      });
      return;
    }

    if (request.method() === "GET") {
      await route.fulfill({ status: 200, json: existing });
      return;
    }

    if (request.method() !== "PATCH") {
      await route.fallback();
      return;
    }

    inFlight += 1;
    if (inFlight > maxConcurrent) maxConcurrent = inFlight;
    try {
      if (options.delayMs) {
        await new Promise((resolve) => setTimeout(resolve, options.delayMs));
      }
      const body = request.postDataJSON() as Schemas["DetectionUpdate"];
      const headers = request.headers();
      patches.push({
        id,
        contentType: headers["content-type"] ?? "",
        csrf: headers["x-silvasonic-csrf"] ?? "",
        body,
      });
      if (options.waitForPatch) {
        await options.waitForPatch(id, body, patches.length);
      }

      const refusal = options.onPatch?.(id, body, patches.length) ?? null;
      if (refusal) {
        await route.fulfill({
          status: refusal.status,
          contentType: "application/problem+json",
          body: JSON.stringify({
            type: `https://docs.silvasonic.de/api/problems#${refusal.code}`,
            title: refusal.title,
            status: refusal.status,
            code: refusal.code,
          }),
        });
        return;
      }

      const incoming = body.review ?? {};
      const nextState = incoming.state ?? existing.review.state;
      let nextReview: Schemas["DetectionReview"];
      if (nextState === "unreviewed") {
        nextReview = {
          state: "unreviewed",
          corrected_species_id: null,
          note: null,
          reviewed_at: null,
          reviewed_by: null,
        };
      } else {
        tick += 1;
        nextReview = {
          state: nextState,
          corrected_species_id:
            incoming.corrected_species_id !== undefined
              ? incoming.corrected_species_id
              : existing.review.corrected_species_id,
          note: incoming.note !== undefined ? incoming.note : existing.review.note,
          reviewed_at: `2026-12-05T18:50:${String(tick).padStart(2, "0")}Z`,
          reviewed_by: options.session?.user.id ?? null,
        };
      }

      const updated: Schemas["Detection"] = { ...existing, review: nextReview };
      byId.set(id, updated);
      const index = store.findIndex((item) => item.id === id);
      if (index !== -1) store[index] = updated;

      await route.fulfill({ status: 200, json: updated });
    } finally {
      inFlight -= 1;
    }
  });

  return {
    store,
    patches,
    detectionRequests,
    maxConcurrent: () => maxConcurrent,
  };
}

test("confirm, reject, correct with a species, and set back update the row from the server", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const apiState = await setupReviewApi(page, { writesEnabled: true });

  await page.goto("/discover?range=season");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await expect(rows).toHaveCount(apiState.store.length);

  // Open the first detection in the details panel / phone sheet.
  await rows.first().click();
  const details = detailsPanel(page, phone);
  await expect(details.getByTestId("detection-review-panel")).toBeVisible();
  await expect(details.getByTestId("review-badge")).toHaveText("Not reviewed");

  // Confirm with a note.
  await details.getByTestId("review-note").fill("Clear song in morning chorus");
  await details.getByTestId("review-confirm").click();
  await expect(details.getByTestId("review-badge")).toHaveText("Confirmed");
  await expect(details.getByTestId("review-reviewed-at")).toBeVisible();
  await expect(rows.first().getByTestId("review-badge")).toHaveText("Confirmed");
  expect(apiState.patches[0]).toEqual({
    id: apiState.store[0]?.id,
    contentType: "application/merge-patch+json",
    csrf: "1",
    body: {
      review: {
        state: "confirmed",
        corrected_species_id: null,
        note: "Clear song in morning chorus",
      },
    },
  });
  await capture(page, testInfo, "discover-review");

  // Reject the same detection.
  await details.getByTestId("review-reject").click();
  await expect(details.getByTestId("review-badge")).toHaveText("Rejected");
  await expect(rows.first().getByTestId("review-badge")).toHaveText("Rejected");
  expect(apiState.patches[1]?.body).toEqual({
    review: {
      state: "rejected",
      corrected_species_id: null,
      note: "Clear song in morning chorus",
    },
  });

  // Correct with a searched species from the station's species list.
  await details.getByTestId("review-correct").click();
  await expect(details.getByTestId("review-correct-panel")).toBeVisible();
  const search = details.getByTestId("review-species-search");
  await search.fill("black");
  await expect(details.getByRole("option")).toHaveCount(2);
  const blackbirdOption = details.getByRole("option", { name: /Eurasian Blackbird/ });
  await expect(blackbirdOption).toBeVisible();
  await expect(blackbirdOption).toHaveAttribute("data-species-id", "turdus-merula");
  if (phone) {
    await details.getByTestId("review-correct-submit").scrollIntoViewIfNeeded();
  }
  await capture(page, testInfo, "correct-picker");
  await blackbirdOption.click();
  await details.getByTestId("review-correct-submit").click();
  await expect(details.getByTestId("review-correct-panel")).toHaveCount(0);
  await expect(details.getByTestId("review-corrected-display")).toContainText("Eurasian Blackbird");
  await expect(details.getByTestId("review-corrected-display")).toContainText("Turdus merula");
  await expect(rows.first().getByTestId("review-badge")).toHaveText("Corrected");
  expect(apiState.patches[2]?.body).toEqual({
    review: {
      state: "rejected",
      corrected_species_id: "turdus-merula",
      note: "Clear song in morning chorus",
    },
  });

  // Set back to unreviewed clears badge, corrected species, note, and reviewed_at.
  await details.getByTestId("review-reset").click();
  await expect(details.getByTestId("review-badge")).toHaveText("Not reviewed");
  await expect(details.getByTestId("review-corrected-display")).toHaveCount(0);
  await expect(details.getByTestId("review-reviewed-at")).toHaveCount(0);
  await expect(details.getByTestId("review-note")).toHaveValue("");
  await expect(rows.first().getByTestId("review-badge")).toHaveCount(0);
  expect(apiState.patches[3]?.body).toEqual({
    review: {
      state: "unreviewed",
    },
  });
});

test("discover hides rejected detections by default, removes the filter in one tap, and keeps review filter in URL", async ({
  page,
}) => {
  const seeded = cloneDetections(recorded.detections.season.items);
  if (seeded.length < 4 || !seeded[0] || !seeded[1] || !seeded[2]) {
    throw new Error("expected at least 4 recorded detections");
  }
  seeded[0].review = {
    state: "confirmed",
    corrected_species_id: null,
    note: null,
    reviewed_at: "2026-12-05T18:00:00Z",
    reviewed_by: null,
  };
  seeded[1].review = {
    state: "rejected",
    corrected_species_id: null,
    note: "Power supply hum",
    reviewed_at: "2026-12-05T18:05:00Z",
    reviewed_by: null,
  };
  seeded[2].review = {
    state: "rejected",
    corrected_species_id: "turdus-merula",
    note: null,
    reviewed_at: "2026-12-05T18:10:00Z",
    reviewed_by: null,
  };

  const apiState = await setupReviewApi(page, { writesEnabled: true, items: seeded });
  await page.goto("/discover?range=season");

  const rows = page.getByTestId("discover-detections").getByRole("button");
  await expect(rows).toHaveCount(seeded.length - 2);
  await expect(page.getByTestId("rejected-hidden-chip")).toBeVisible();
  await expect(rows.first().getByTestId("review-badge")).toHaveText("Confirmed");
  expect(apiState.detectionRequests[0]?.searchParams.get("review_state")).toBe(
    "unreviewed,confirmed",
  );

  // One tap reveals rejected detections and stores review=all in the URL.
  await page.getByTestId("show-rejected-button").click();
  await expect(page).toHaveURL(/[?&]review=all\b/);
  await expect(page.getByTestId("rejected-hidden-chip")).toHaveCount(0);
  await expect(rows).toHaveCount(seeded.length);
  await expect(rows.nth(1).getByTestId("review-badge")).toHaveText("Rejected");

  // Filtering to rejected lives in the URL and survives a reload.
  await page.getByTestId("filter-review").selectOption("rejected");
  await expect(page).toHaveURL(/[?&]review=rejected\b/);
  await expect(rows).toHaveCount(2);

  await page.reload();
  await expect(page.getByTestId("filter-review")).toHaveValue("rejected");
  await expect(rows).toHaveCount(2);
});

test("review actions work on the recording page and the species page", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const portrait = recorded.portrait;
  const recordingDet = recorded.detections.today.items.find(
    (item) => item.recording_id === RECORDING.id,
  );
  if (!recordingDet) throw new Error("expected a detection for the recording");

  const firstSeason = recorded.detections.season.items[0];
  if (!firstSeason) throw new Error("expected a recorded season detection");
  const speciesDet: Schemas["Detection"] = {
    ...firstSeason,
    id: "01a2474d-2dff-7f46-9f1c-a94fdfad9999",
    recording_id: "01a24749-990a-7177-9f28-000000000000",
    species_id: portrait.id,
    common_name: portrait.common_name,
    scientific_name: portrait.scientific_name,
    review: {
      state: "unreviewed",
      corrected_species_id: null,
      note: null,
      reviewed_at: null,
      reviewed_by: null,
    },
  };

  await setupReviewApi(page, {
    writesEnabled: true,
    items: [recordingDet, speciesDet],
  });

  // Recording page: confirm a detection and see the row badge update from the server.
  await page.goto(`/timeline/recordings/${RECORDING.id}`);
  const recRows = page.getByTestId("recording-page-detections").getByRole("button");
  await expect(recRows).toHaveCount(1);
  await recRows.first().click();
  const details = detailsPanel(page, phone);
  await details.getByTestId("review-confirm").click();
  await expect(details.getByTestId("review-badge")).toHaveText("Confirmed");
  await expect(recRows.first().getByTestId("review-badge")).toHaveText("Confirmed");

  // Species page: correct a detection and see the row badge & corrected species update.
  await page.goto(`/discover/species/${portrait.id}?range=season`);
  const speciesRows = page.getByTestId("species-detections").getByRole("button");
  await expect(speciesRows).toHaveCount(1);
  await speciesRows.first().click();
  await details.getByTestId("review-correct").click();
  const speciesSearch = details.getByTestId("review-species-search");
  await speciesSearch.fill("blackbird");
  await expect(details.getByRole("option")).toHaveCount(1);
  await expect(details.getByRole("option", { name: /Eurasian Blackbird/ })).toBeVisible();
  await speciesSearch.press("ArrowDown");
  await speciesSearch.press("Enter");
  await details.getByTestId("review-correct-submit").click();
  await expect(details.getByTestId("review-corrected-display")).toContainText("Eurasian Blackbird");
  await expect(speciesRows.first().getByTestId("review-badge")).toHaveText("Corrected");
});

test("bulk reject asks first with ConfirmDialog and names the number; bulk confirm runs sequentially", async ({
  page,
}, testInfo) => {
  const gates = new Map<number, { arrived: Promise<void>; release: () => void }>();
  const resolvers = new Map<number, { arrive: () => void; hold: Promise<void> }>();
  for (const step of [1, 2]) {
    let arrive = () => {};
    let release = () => {};
    const arrived = new Promise<void>((resolve) => {
      arrive = resolve;
    });
    const hold = new Promise<void>((resolve) => {
      release = resolve;
    });
    gates.set(step, { arrived, release });
    resolvers.set(step, { arrive, hold });
  }

  const apiState = await setupReviewApi(page, {
    writesEnabled: true,
    waitForPatch: async (_id, _body, attempt) => {
      const gate = resolvers.get(attempt);
      if (!gate) return;
      gate.arrive();
      await gate.hold;
    },
  });
  await page.goto("/discover?range=season");

  const checkboxes = page.getByTestId("select-detection");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await expect(rows).toHaveCount(apiState.store.length);

  // Select all loaded rows, then clear.
  await page.getByTestId("select-all-detections").check();
  await expect(page.getByTestId("bulk-confirm")).toContainText(String(apiState.store.length));
  await page.getByTestId("bulk-clear").click();
  await expect(page.getByTestId("bulk-confirm")).toHaveCount(0);

  // Select 3 rows and click bulk reject -> ConfirmDialog asks first and names 3.
  await checkboxes.nth(0).check();
  await checkboxes.nth(1).check();
  await checkboxes.nth(2).check();
  await page.getByTestId("bulk-reject").click();

  const dialog = page.getByTestId("confirm");
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("Reject 3 detections?");
  await expect(dialog).toContainText("3 detections");
  await expect(page.getByTestId("confirm-action")).toBeEnabled();
  await capture(page, testInfo, "bulk-confirm-dialog");

  // Cancel sends nothing and leaves selection intact.
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toHaveCount(0);
  expect(apiState.patches).toHaveLength(0);

  // Open again, wait for arming delay, and confirm bulk reject.
  await page.getByTestId("bulk-reject").click();
  const confirmButton = page.getByTestId("confirm-action");
  await expect(confirmButton).toBeEnabled();
  await confirmButton.click();

  // Progress line counts sequentially as each PATCH finishes.
  const progress = page.getByTestId("bulk-review-progress");
  await gates.get(1)?.arrived;
  await expect(progress).toHaveText("Updating 0 of 3…");
  gates.get(1)?.release();

  await gates.get(2)?.arrived;
  await expect(progress).toHaveText("Updating 1 of 3…");
  gates.get(2)?.release();

  await expect(progress).toHaveCount(0);
  await expect(page.getByTestId("bulk-review-status")).toHaveText("Rejected 3 of 3.");
  expect(apiState.patches).toHaveLength(3);
  expect(apiState.maxConcurrent()).toBe(1);
  for (let i = 0; i < 3; i += 1) {
    await expect(rows.nth(i).getByTestId("review-badge")).toHaveText("Rejected");
  }

  // Bulk confirm 2 rows runs immediately without ConfirmDialog.
  await checkboxes.nth(0).check();
  await checkboxes.nth(1).check();
  await page.getByTestId("bulk-confirm").click();
  await expect(page.getByTestId("confirm")).toHaveCount(0);
  await expect(page.getByTestId("bulk-review-status")).toHaveText("Confirmed 2 of 2.");
  expect(apiState.patches).toHaveLength(5);
  expect(apiState.maxConcurrent()).toBe(1);
  await expect(rows.nth(0).getByTestId("review-badge")).toHaveText("Confirmed");
  await expect(rows.nth(1).getByTestId("review-badge")).toHaveText("Confirmed");
});

test("bulk run stops on the first failure and reports how many were done and left unchanged", async ({
  page,
}, testInfo) => {
  const apiState = await setupReviewApi(page, {
    writesEnabled: true,
    delayMs: 20,
    onPatch: (_id, _body, attempt) =>
      attempt === 3 ? { status: 503, code: "database_busy", title: "Database busy" } : null,
  });

  await page.goto("/discover?range=season");
  const checkboxes = page.getByTestId("select-detection");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await expect(rows).toHaveCount(apiState.store.length);

  await checkboxes.nth(0).check();
  await checkboxes.nth(1).check();
  await checkboxes.nth(2).check();
  await checkboxes.nth(3).check();
  await page.getByTestId("bulk-confirm").click();

  const status = page.getByTestId("bulk-review-status");
  await expect(status).toBeVisible();
  await expect(status).toHaveAttribute("role", "alert");
  await expect(status).toContainText("Stopped after 2 of 4:");
  await expect(status).toContainText("The remaining 2 are unchanged.");

  // 4th request was never sent; requests ran strictly one after another.
  expect(apiState.patches).toHaveLength(3);
  expect(apiState.maxConcurrent()).toBe(1);

  // First two succeeded and were unchecked; last two stayed unreviewed and checked.
  await expect(rows.nth(0).getByTestId("review-badge")).toHaveText("Confirmed");
  await expect(rows.nth(1).getByTestId("review-badge")).toHaveText("Confirmed");
  await expect(rows.nth(2).getByTestId("review-badge")).toHaveCount(0);
  await expect(rows.nth(3).getByTestId("review-badge")).toHaveCount(0);
  await expect(checkboxes.nth(0)).not.toBeChecked();
  await expect(checkboxes.nth(1)).not.toBeChecked();
  await expect(checkboxes.nth(2)).toBeChecked();
  await expect(checkboxes.nth(3)).toBeChecked();

  await capture(page, testInfo, "bulk-failed");
});

test("viewer and read-only station see review badges and details without review actions or checkboxes", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const seeded = cloneDetections(recorded.detections.season.items);
  if (!seeded[0] || !seeded[1]) throw new Error("expected recorded detections");
  seeded[0].review = {
    state: "rejected",
    corrected_species_id: "turdus-merula",
    note: "Actually blackbird call",
    reviewed_at: "2026-12-05T18:10:00Z",
    reviewed_by: "00000000-0000-4000-8000-000000000099",
  };
  seeded[1].review = {
    state: "confirmed",
    corrected_species_id: null,
    note: null,
    reviewed_at: "2026-12-05T18:12:00Z",
    reviewed_by: "00000000-0000-4000-8000-000000000099",
  };

  // Signed-in viewer with writes enabled on the station.
  await setupReviewApi(page, {
    writesEnabled: true,
    authMethods: ["password"],
    session: VIEWER_SESSION,
    items: seeded,
  });

  await page.goto("/discover?range=season&review=all");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await expect(rows).toHaveCount(seeded.length);
  await expect(rows.nth(0).getByTestId("review-badge")).toHaveText("Corrected");
  await expect(rows.nth(1).getByTestId("review-badge")).toHaveText("Confirmed");
  await expect(page.getByTestId("bulk-review-bar")).toHaveCount(0);
  await expect(page.getByTestId("select-detection")).toHaveCount(0);

  await rows.nth(0).click();
  const details = detailsPanel(page, phone);
  await expect(details.getByTestId("review-badge")).toHaveText("Corrected");
  await expect(details.getByTestId("review-corrected-display")).toContainText("Eurasian Blackbird");
  await expect(details.getByTestId("review-note-readonly")).toContainText(
    "Actually blackbird call",
  );
  await expect(details.getByTestId("review-reviewed-at")).toBeVisible();
  await expect(details.getByTestId("review-actions")).toHaveCount(0);
  await capture(page, testInfo, "viewer-readonly");
});

test("read-only station without auth hides review actions and checkboxes while showing badges", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const seeded = cloneDetections(recorded.detections.season.items);
  if (!seeded[0]) throw new Error("expected recorded detections");
  seeded[0].review = {
    state: "confirmed",
    corrected_species_id: null,
    note: "Verified call",
    reviewed_at: "2026-12-05T18:12:00Z",
    reviewed_by: null,
  };

  await setupReviewApi(page, {
    writesEnabled: false,
    authMethods: [],
    items: seeded,
  });

  await page.goto("/discover?range=season");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await expect(rows.first().getByTestId("review-badge")).toHaveText("Confirmed");
  await expect(page.getByTestId("bulk-review-bar")).toHaveCount(0);
  await expect(page.getByTestId("select-detection")).toHaveCount(0);

  await rows.first().click();
  const details = detailsPanel(page, phone);
  await expect(details.getByTestId("review-badge")).toHaveText("Confirmed");
  await expect(details.getByTestId("review-note-readonly")).toContainText("Verified call");
  await expect(details.getByTestId("review-actions")).toHaveCount(0);
});

test("German locale and dark theme render review controls cleanly", async ({ page }, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await page.emulateMedia({ colorScheme: "dark" });
  await page.addInitScript(() => {
    localStorage.setItem("silvasonic.locale", "de");
  });

  await setupReviewApi(page, { writesEnabled: true });
  await page.goto("/discover?range=season");

  await expect(page.locator("html")).toHaveAttribute("lang", "de");
  await expect(page.getByTestId("rejected-hidden-chip")).toContainText(
    "Verworfene Erkennungen sind ausgeblendet.",
  );
  await expect(page.getByTestId("show-rejected-button")).toContainText("Verworfene anzeigen");

  const rows = page.getByTestId("discover-detections").getByRole("button");
  await rows.first().click();
  const details = detailsPanel(page, phone);
  await details.getByTestId("review-confirm").click();
  await expect(details.getByTestId("review-badge")).toHaveText("Bestätigt");
  await expect(details.getByTestId("review-reset")).toContainText("Auf ungeprüft zurücksetzen");

  await capture(page, testInfo, "dark-de");
});

test("switching detections while a review PATCH is in flight keeps the newly selected detection intact", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  let releasePatch: (() => void) | null = null;
  let notifyArrived: (() => void) | null = null;

  function armGate(): { arrived: Promise<void>; release: () => void } {
    const arrived = new Promise<void>((resolve) => {
      notifyArrived = resolve;
    });
    const hold = new Promise<void>((resolve) => {
      releasePatch = resolve;
    });
    currentHold = hold;
    return {
      arrived,
      release: () => {
        releasePatch?.();
        releasePatch = null;
      },
    };
  }
  let currentHold: Promise<void> = Promise.resolve();

  await setupReviewApi(page, {
    writesEnabled: true,
    waitForPatch: async () => {
      notifyArrived?.();
      notifyArrived = null;
      await currentHold;
    },
    onPatch: (_id, _body, attempt) =>
      attempt === 2 ? { status: 503, code: "database_busy", title: "Database busy" } : null,
  });

  await page.goto("/discover?range=season");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await expect(rows).toHaveCount(recorded.detections.season.items.length);

  // Start rejecting detection A with a note, held in flight.
  const firstGate = armGate();
  await rows.nth(0).click();
  const details = detailsPanel(page, phone);
  await details.getByTestId("review-note").fill("Power supply hum");
  await details.getByTestId("review-reject").click();
  await firstGate.arrived;

  // Switch to detection B before A's PATCH resolves.
  if (phone) {
    await page.getByTestId("inspector-sheet").getByRole("button", { name: "Close" }).click();
  }
  await rows.nth(1).click();
  await expect(details.getByTestId("review-note")).toHaveValue("");
  await expect(details.getByTestId("review-confirm")).toBeEnabled();

  // Release A's PATCH (200 OK): A's row updates, while B's draft & state stay untouched.
  firstGate.release();
  await expect(rows.nth(0).getByTestId("review-badge")).toHaveText("Rejected");
  await expect(details.getByTestId("review-note")).toHaveValue("");
  await expect(details.getByTestId("review-badge")).toHaveText("Not reviewed");
  await expect(details.getByTestId("review-notice")).toHaveCount(0);

  // Repeat with a failing PATCH (503) for detection A: switching to B must not show A's error on B.
  const failGate = armGate();
  if (phone) {
    await page.getByTestId("inspector-sheet").getByRole("button", { name: "Close" }).click();
  }
  await rows.nth(0).click();
  const failResponse = page.waitForResponse(
    (response) =>
      response.request().method() === "PATCH" &&
      response.url().includes("/api/v1/detections/") &&
      response.status() === 503,
  );
  await details.getByTestId("review-confirm").click();
  await failGate.arrived;

  if (phone) {
    await page.getByTestId("inspector-sheet").getByRole("button", { name: "Close" }).click();
  }
  await rows.nth(1).click();
  await expect(details.getByTestId("review-confirm")).toBeEnabled();
  failGate.release();
  await failResponse;
  await page.waitForTimeout(100);
  await expect(details.getByTestId("review-notice")).toHaveCount(0);
  await expect(details.getByTestId("review-note")).toHaveValue("");
});

test("typing in SpeciesPicker while a species search is in flight does not flash an unreachable alert", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await setupReviewApi(page, { writesEnabled: true });

  let notifyInitialStarted: (() => void) | null = null;
  const initialStarted = new Promise<void>((resolve) => {
    notifyInitialStarted = resolve;
  });

  await page.route("**/api/v1/species?*", async (route) => {
    const url = new URL(route.request().url());
    if (url.searchParams.get("detected") !== "false") {
      await route.fallback();
      return;
    }
    const q = url.searchParams.get("q")?.toLowerCase() ?? "";
    if (q === "") {
      notifyInitialStarted?.();
      notifyInitialStarted = null;
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
    const items = recorded.species.season.items
      .filter(
        (item) =>
          q === "" ||
          item.common_name.toLowerCase().includes(q) ||
          item.scientific_name.toLowerCase().includes(q),
      )
      .sort((a, b) => a.common_name.localeCompare(b.common_name, "en"));
    await route.fulfill({ status: 200, json: { items, next_cursor: null } });
  });

  await page.goto("/discover?range=season");
  await page.evaluate(() => {
    const seen: string[] = [];
    (window as unknown as { __pickerAlerts: string[] }).__pickerAlerts = seen;
    const observer = new MutationObserver(() => {
      const picker = document.querySelector('[data-testid="species-picker"]');
      if (!picker) return;
      for (const alert of picker.querySelectorAll('[role="alert"]')) {
        const text = alert.textContent?.trim() ?? "";
        if (text && !seen.includes(text)) seen.push(text);
      }
    });
    observer.observe(document.body, { childList: true, subtree: true, characterData: true });
  });

  const rows = page.getByTestId("discover-detections").getByRole("button");
  await rows.first().click();
  const details = detailsPanel(page, phone);
  await details.getByTestId("review-correct").click();
  await initialStarted;

  // Type while the initial /species request is still in flight; aborting it must not flash an alert.
  await details.getByTestId("review-species-search").fill("black");
  await expect(details.getByRole("option")).toHaveCount(2);

  const alerts = await page.evaluate(
    () => (window as unknown as { __pickerAlerts: string[] }).__pickerAlerts,
  );
  expect(alerts).toEqual([]);
});

test("SpeciesPicker keeps ARIA attributes accurate when empty and scrolls keyboard highlight into view", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await setupReviewApi(page, { writesEnabled: true });

  const template = recorded.species.season.items[0];
  if (!template) throw new Error("expected recorded species");
  const manySpecies: Schemas["Species"][] = Array.from({ length: 15 }, (_, index) => ({
    ...template,
    id: `species-${String(index + 1).padStart(2, "0")}`,
    common_name: `Test Bird ${String(index + 1).padStart(2, "0")}`,
    scientific_name: `Avis testus ${String(index + 1).padStart(2, "0")}`,
  }));

  await page.route("**/api/v1/species?*", async (route) => {
    const url = new URL(route.request().url());
    if (url.searchParams.get("detected") !== "false") {
      await route.fallback();
      return;
    }
    const q = url.searchParams.get("q")?.toLowerCase() ?? "";
    const items = manySpecies.filter(
      (item) =>
        q === "" ||
        item.common_name.toLowerCase().includes(q) ||
        item.scientific_name.toLowerCase().includes(q),
    );
    await route.fulfill({ status: 200, json: { items, next_cursor: null } });
  });

  await page.goto("/discover?range=season");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await rows.first().click();
  const details = detailsPanel(page, phone);
  await details.getByTestId("review-correct").click();

  const search = details.getByTestId("review-species-search");
  const options = details.getByRole("option");
  await expect(options).toHaveCount(15);
  await expect(search).toHaveAttribute("aria-expanded", "true");
  await expect(search).toHaveAttribute("aria-controls", "review-species-listbox");

  // Move keyboard highlight to the last item; the scroll box must keep it in view.
  await search.focus();
  for (let step = 0; step < 14; step += 1) {
    await search.press("ArrowDown");
  }
  const inView = await details.getByTestId("review-species-options").evaluate((listbox) => {
    const items = listbox.querySelectorAll('[data-testid="review-species-option"]');
    const last = items.item(items.length - 1);
    if (!last) return false;
    const box = listbox.getBoundingClientRect();
    const item = last.getBoundingClientRect();
    return item.top >= box.top - 1 && item.bottom <= box.bottom + 1;
  });
  expect(inView).toBe(true);

  // Empty search results unmount the listbox: aria-expanded becomes false with no dangling aria-controls.
  await search.fill("no-matching-species");
  await expect(details.getByTestId("review-species-none")).toBeVisible();
  await expect(search).toHaveAttribute("aria-expanded", "false");
  await expect(search).not.toHaveAttribute("aria-controls", /.+/);
});

/** Minimal valid mono 16-bit PCM WAV buffer for clip playback tests. */
function silentWav(seconds = 1, rate = 8_000): Buffer {
  const data = Buffer.alloc(Math.round(seconds * rate) * 2);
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

test("reopening a reviewed detection from PlayerBar shows its updated review state", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const first = recorded.detections.season.items[0];
  if (!first) throw new Error("expected a recorded detection");

  await setupReviewApi(page, { writesEnabled: true });
  await page.route("**/api/v1/detections/*/clip*", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "audio/wav",
      body: silentWav(),
    });
  });

  await page.goto("/discover?range=season");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await rows.nth(0).click();

  const details = detailsPanel(page, phone);
  await details.getByRole("button", { name: "Play clip" }).click();
  const bar = page.getByTestId("player-bar");
  await expect(bar).toBeVisible();

  // Review Detection A with a note and corrected species while its clip is loaded in PlayerBar.
  await details.getByTestId("review-note").fill("Verified song");
  await details.getByTestId("review-correct").click();
  await details.getByTestId("review-species-search").fill("blackbird");
  await expect(details.getByRole("option")).toHaveCount(1);
  await details.getByRole("option", { name: /Eurasian Blackbird/ }).click();
  await details.getByTestId("review-correct-submit").click();
  await expect(details.getByTestId("review-badge")).toHaveText("Corrected");
  await expect(details.getByTestId("review-corrected-display")).toContainText("Eurasian Blackbird");

  // Switch away to Detection B, then return to Detection A via PlayerBar.
  if (phone) {
    await page.getByTestId("inspector-sheet").getByRole("button", { name: "Close" }).click();
  }
  await rows.nth(1).click();
  await expect(details.getByTestId("review-badge")).toHaveText("Not reviewed");
  if (phone) {
    await page.getByTestId("inspector-sheet").getByRole("button", { name: "Close" }).click();
  }

  await bar.getByRole("button", { name: new RegExp(first.common_name) }).click();
  await expect(details.getByTestId("review-badge")).toHaveText("Corrected");
  await expect(details.getByTestId("review-corrected-display")).toContainText("Eurasian Blackbird");
  await expect(details.getByTestId("review-note")).toHaveValue("Verified song");
});

test("bulk review keeps its failure notice visible when 403 writes_disabled flips the station read-only", async ({
  page,
}) => {
  let writesEnabled = true;
  await setupReviewApi(page, {
    writesEnabled: true,
    onPatch: (_id, _body, attempt) => {
      if (attempt === 3) {
        writesEnabled = false;
        return { status: 403, code: "writes_disabled", title: "Writes disabled" };
      }
      return null;
    },
  });
  await page.route("**/api/v1/info", async (route) => {
    await route.fulfill({
      status: 200,
      json: {
        ...recorded.info,
        setup_required: false,
        auth_methods: [],
        writes_enabled: writesEnabled,
      },
    });
  });

  await page.goto("/discover?range=season");
  const checkboxes = page.getByTestId("select-detection");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await expect(rows).toHaveCount(recorded.detections.season.items.length);

  await checkboxes.nth(0).check();
  await checkboxes.nth(1).check();
  await checkboxes.nth(2).check();
  await checkboxes.nth(3).check();
  await page.getByTestId("bulk-confirm").click();

  // Wait for /info reload to hide the now-disallowed bulk controls.
  await expect(page.getByTestId("bulk-review-bar")).toHaveCount(0);
  await expect(page.getByTestId("select-detection")).toHaveCount(0);

  // The status line telling how many succeeded and remain unchanged must stay visible.
  const status = page.getByTestId("bulk-review-status");
  await expect(status).toBeVisible();
  await expect(status).toHaveAttribute("role", "alert");
  await expect(status).toContainText("Stopped after 2 of 4:");
  await expect(status).toContainText("The remaining 2 are unchanged.");
  await expect(rows.nth(0).getByTestId("review-badge")).toHaveText("Confirmed");
  await expect(rows.nth(1).getByTestId("review-badge")).toHaveText("Confirmed");
  await expect(rows.nth(2).getByTestId("review-badge")).toHaveCount(0);
});

test("single review keeps its calm notice visible when 403 writes_disabled flips the station read-only", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  let writesEnabled = true;
  await setupReviewApi(page, {
    writesEnabled: true,
    onPatch: () => {
      writesEnabled = false;
      return { status: 403, code: "writes_disabled", title: "Writes disabled" };
    },
  });
  await page.route("**/api/v1/info", async (route) => {
    await route.fulfill({
      status: 200,
      json: {
        ...recorded.info,
        setup_required: false,
        auth_methods: [],
        writes_enabled: writesEnabled,
      },
    });
  });

  await page.goto("/discover?range=season");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await rows.first().click();

  const details = detailsPanel(page, phone);
  await details.getByTestId("review-confirm").click();

  // Wait for /info reload to hide review action buttons.
  await expect(details.getByTestId("review-actions")).toHaveCount(0);

  // The calm writes-disabled notice must remain visible in the review panel.
  const notice = details.getByTestId("review-notice");
  await expect(notice).toBeVisible();
  await expect(notice).toHaveAttribute("role", "status");
});

test("SpeciesPicker shows the selected species when the search changes and caps search length at 100", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const seeded = cloneDetections(recorded.detections.season.items);
  if (!seeded[0] || !seeded[1]) throw new Error("expected at least two recorded detections");
  // Detection 1 already carries a correction that will not appear in the initial page of /species.
  seeded[1].review = {
    state: "rejected",
    corrected_species_id: "turdus-merula",
    note: null,
    reviewed_at: "2026-12-05T18:15:00Z",
    reviewed_by: null,
  };

  await setupReviewApi(page, { writesEnabled: true, items: seeded });

  const blackbird = recorded.species.season.items.find((item) => item.id === "turdus-merula");
  if (!blackbird) throw new Error("expected turdus-merula in recorded species");
  const otherSpecies = recorded.species.season.items.filter((item) => item.id !== "turdus-merula");

  await page.route("**/api/v1/species?*", async (route) => {
    const url = new URL(route.request().url());
    if (url.searchParams.get("detected") !== "false") {
      await route.fallback();
      return;
    }
    const q = url.searchParams.get("q")?.toLowerCase() ?? "";
    const pool = q === "" ? otherSpecies : recorded.species.season.items;
    const items = pool.filter(
      (item) =>
        q === "" ||
        item.common_name.toLowerCase().includes(q) ||
        item.scientific_name.toLowerCase().includes(q),
    );
    await route.fulfill({ status: 200, json: { items, next_cursor: null } });
  });

  await page.goto("/discover?range=season&review=all");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await rows.nth(0).click();

  const details = detailsPanel(page, phone);
  await details.getByTestId("review-correct").click();
  const search = details.getByTestId("review-species-search");

  // Search input enforces the API's Query(max_length=100) bound.
  await expect(search).toHaveAttribute("maxlength", "100");

  // Pick Eurasian Blackbird, then change the search so it leaves the visible options.
  await search.fill("blackbird");
  await expect(details.getByRole("option")).toHaveCount(1);
  await details.getByRole("option", { name: /Eurasian Blackbird/ }).click();

  const selected = details.getByTestId("review-species-selected");
  await expect(selected).toBeVisible();
  await expect(selected).toContainText("Eurasian Blackbird");
  await expect(selected).toContainText("Turdus merula");

  // Search for a different species (Blackbird disappears from listbox): selection stays visible.
  await search.fill("robin");
  await expect(details.getByRole("option", { name: /Eurasian Blackbird/ })).toHaveCount(0);
  await expect(selected).toBeVisible();
  await expect(selected).toContainText("Eurasian Blackbird");

  // Search yielding zero matches: selection still stays visibly named and clearable.
  await search.fill("zzz-no-match");
  await expect(details.getByTestId("review-species-none")).toBeVisible();
  await expect(selected).toBeVisible();
  await expect(selected).toContainText("Eurasian Blackbird");

  await details.getByTestId("review-species-clear").click();
  await expect(selected).toHaveCount(0);
  await expect(details.getByTestId("review-correct-submit")).toBeDisabled();

  // Reopening Correct on a detection whose correction is outside the first page still shows it.
  if (phone) {
    await page.getByTestId("inspector-sheet").getByRole("button", { name: "Close" }).click();
  }
  await rows.nth(1).click();
  await details.getByTestId("review-correct").click();
  await expect(details.getByRole("option", { name: /Eurasian Blackbird/ })).toHaveCount(0);
  await expect(selected).toBeVisible();
  await expect(selected).toContainText("Eurasian Blackbird");
  await expect(details.getByTestId("review-correct-submit")).toBeEnabled();
});
