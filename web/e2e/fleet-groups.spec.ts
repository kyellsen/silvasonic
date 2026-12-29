// Fleet Console: groups heard on the station page (bn3 — R5, R6, D5, D6).
// Covers:
// - Groups heard summary over the days shown (detections only, never summed species)
// - Animals first, sound classes and human voices separated from animals
// - Unvalidated mark matching Station app (absent on birds, present on other groups)
// - Expanding/collapsing each day via pointer and keyboard (Enter/Space) with aria-expanded/controls
// - Unknown open-enum categories shown with neutral sign and raw name
// - Older station without groups (plain sentence, no empty section)
// - Station with empty categories [] (nothing heard, distinct from unreported)
// - Mixed timeline (older days without groups + newer days with groups -> "from <date>")
// - German and English via Paraglide
// - 375 px phone width (no horizontal overflow, >= 44 px touch targets)
// - Light and dark colour schemes (WCAG 2.1 text contrast >= 4.5:1)
import { expect, type Page, test } from "@playwright/test";
import type { components } from "../src/lib/api/fleet-schema.d.ts";
import { clock, playBack } from "./api.ts";
import { fleet, healthy, retiredStation } from "./fleet.ts";

type FleetSchemas = components["schemas"];

const NOW = Date.parse(clock.now);
const DAY_MS = 24 * 3600 * 1000;

function dayIso(daysAgo: number): string {
  const date = new Date(NOW - daysAgo * DAY_MS);
  date.setUTCHours(0, 0, 0, 0);
  return date.toISOString();
}

const TIMELINE_WITH_GROUPS: FleetSchemas["DetectionTimeline"] = {
  bucket: "day",
  timezone: "UTC",
  items: [
    {
      start: dayIso(1),
      detection_count: 318,
      species_count: 14,
      categories: [
        { category: "bird", record_type: "species", detection_count: 280, species_count: 11 },
        { category: "bat", record_type: "species", detection_count: 22, species_count: 3 },
        { category: "human", record_type: "sound_class", detection_count: 4, species_count: 1 },
        {
          category: "environment",
          record_type: "sound_class",
          detection_count: 12,
          species_count: 2,
        },
      ],
    },
    {
      start: dayIso(0),
      detection_count: 47,
      species_count: 6,
      categories: [
        { category: "bird", record_type: "species", detection_count: 40, species_count: 5 },
        { category: "amphibian", record_type: "species", detection_count: 5, species_count: 1 },
        {
          category: "environment",
          record_type: "sound_class",
          detection_count: 2,
          species_count: 1,
        },
      ],
    },
  ],
};

const TIMELINE_WITHOUT_GROUPS: FleetSchemas["DetectionTimeline"] = {
  bucket: "day",
  timezone: "UTC",
  items: [
    { start: dayIso(1), detection_count: 318, species_count: 14 },
    { start: dayIso(0), detection_count: 47, species_count: 6 },
  ],
};

const TIMELINE_MIXED: FleetSchemas["DetectionTimeline"] = {
  bucket: "day",
  timezone: "UTC",
  items: [
    { start: dayIso(2), detection_count: 210, species_count: 10 },
    {
      start: dayIso(1),
      detection_count: 95,
      species_count: 8,
      categories: [
        { category: "bird", record_type: "species", detection_count: 90, species_count: 8 },
        { category: "human", record_type: "sound_class", detection_count: 5, species_count: 1 },
      ],
    },
    {
      start: dayIso(0),
      detection_count: 30,
      species_count: 4,
      categories: [
        { category: "bird", record_type: "species", detection_count: 30, species_count: 4 },
      ],
    },
  ],
};

const TIMELINE_EMPTY_HEARD: FleetSchemas["DetectionTimeline"] = {
  bucket: "day",
  timezone: "UTC",
  items: [
    { start: dayIso(1), detection_count: 0, species_count: 0, categories: [] },
    { start: dayIso(0), detection_count: 0, species_count: 0, categories: [] },
  ],
};

const TIMELINE_UNKNOWN_CATEGORY: FleetSchemas["DetectionTimeline"] = {
  bucket: "day",
  timezone: "UTC",
  items: [
    {
      start: dayIso(0),
      detection_count: 18,
      species_count: 3,
      categories: [
        { category: "bird", record_type: "species", detection_count: 10, species_count: 2 },
        {
          category: "crustacean" as FleetSchemas["SpeciesCategory"],
          record_type: "species",
          detection_count: 8,
          species_count: 1,
        },
      ],
    },
  ],
};

async function mountWithTimeline(
  page: Page,
  timeline: FleetSchemas["DetectionTimeline"],
): Promise<void> {
  await playBack(page, {
    ...fleet,
    [`/stations/${healthy.id}/stats/detections/timeline`]: timeline,
  });
}

async function auditContrastIn(page: Page, testId: string): Promise<string[]> {
  return page.evaluate((id) => {
    const root = document.querySelector(`[data-testid="${id}"]`);
    if (!root) return [`missing [data-testid="${id}"]`];
    const findings: string[] = [];
    const canvas = document.createElement("canvas");
    canvas.width = 1;
    canvas.height = 1;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return findings;

    const chan = (v: number): number => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
    };
    const relLum = (r: number, g: number, b: number): number =>
      0.2126 * chan(r) + 0.7152 * chan(g) + 0.0722 * chan(b);

    const compositeBg = (el: Element): [number, number, number] => {
      const chain: string[] = [];
      let cur: Element | null = el;
      while (cur) {
        const bg = getComputedStyle(cur).backgroundColor;
        if (bg && bg !== "transparent" && bg !== "rgba(0, 0, 0, 0)") chain.push(bg);
        cur = cur.parentElement;
      }
      ctx.clearRect(0, 0, 1, 1);
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, 1, 1);
      for (let i = chain.length - 1; i >= 0; i -= 1) {
        ctx.fillStyle = chain[i] ?? "transparent";
        ctx.fillRect(0, 0, 1, 1);
      }
      const [r = 255, g = 255, b = 255] = ctx.getImageData(0, 0, 1, 1).data;
      return [r, g, b];
    };

    const compositeFg = (fg: string, bg: [number, number, number]): [number, number, number] => {
      ctx.clearRect(0, 0, 1, 1);
      ctx.fillStyle = `rgb(${bg[0]}, ${bg[1]}, ${bg[2]})`;
      ctx.fillRect(0, 0, 1, 1);
      ctx.fillStyle = fg;
      ctx.fillRect(0, 0, 1, 1);
      const [r = 0, g = 0, b = 0] = ctx.getImageData(0, 0, 1, 1).data;
      return [r, g, b];
    };

    const seen = new Set<Element>();
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let node = walker.nextNode();
    while (node) {
      if ((node.textContent ?? "").trim().length > 0 && node.parentElement) {
        const el = node.parentElement;
        if (!seen.has(el) && !el.closest("svg, canvas, .sr-only")) {
          seen.add(el);
          const st = getComputedStyle(el);
          const rect = el.getBoundingClientRect();
          if (
            st.display !== "none" &&
            st.visibility !== "hidden" &&
            rect.width > 0 &&
            rect.height > 0
          ) {
            const bg = compositeBg(el);
            const fg = compositeFg(st.color, bg);
            const l1 = relLum(fg[0], fg[1], fg[2]);
            const l2 = relLum(bg[0], bg[1], bg[2]);
            const contrast = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
            if (contrast < 4.5) {
              const snippet = (el.textContent ?? "").trim().replace(/\s+/g, " ").slice(0, 32);
              findings.push(`low contrast ${contrast.toFixed(2)}:1 on "${snippet}"`);
            }
          }
        }
      }
      node = walker.nextNode();
    }
    return findings;
  }, testId);
}

test("R5: station page shows groups heard with animals apart from sound classes, unvalidated marks, and expandable days", async ({
  page,
}) => {
  await mountWithTimeline(page, TIMELINE_WITH_GROUPS);
  await page.goto(`/stations/${healthy.id}`);

  const section = page.getByTestId("fleet-groups-heard");
  await expect(section).toBeVisible();
  await expect(section.getByRole("heading", { name: "Groups heard" })).toBeVisible();

  // Animals appear in their own list in contract order (bird, bat, amphibian), detections only (D6).
  const animals = section.getByTestId("fleet-groups-animals");
  await expect(animals.locator("li")).toHaveCount(3);
  await expect(animals.locator("li").nth(0)).toHaveAttribute("data-group", "bird");
  await expect(animals.locator("li").nth(0)).toContainText("Birds");
  await expect(animals.locator("li").nth(0)).toContainText("320 detections");
  await expect(animals.locator("li").nth(0)).not.toContainText("species");
  await expect(animals.locator("li").nth(0).getByTestId("group-unvalidated")).toHaveCount(0);

  await expect(animals.locator("li").nth(1)).toHaveAttribute("data-group", "bat");
  await expect(animals.locator("li").nth(1)).toContainText("Bats");
  await expect(animals.locator("li").nth(1)).toContainText("22 detections");
  await expect(animals.locator("li").nth(1).getByTestId("group-unvalidated")).toHaveText(
    "Unvalidated",
  );

  await expect(animals.locator("li").nth(2)).toHaveAttribute("data-group", "amphibian");
  await expect(animals.locator("li").nth(2)).toContainText("Amphibians");
  await expect(animals.locator("li").nth(2)).toContainText("5 detections");
  await expect(animals.locator("li").nth(2).getByTestId("group-unvalidated")).toHaveText(
    "Unvalidated",
  );

  // Sound classes & human voices stand in their own separated subgroup after animals.
  const soundClasses = section.getByTestId("fleet-groups-sound-classes");
  await expect(soundClasses).toBeVisible();
  await expect(soundClasses).toContainText("Sound classes");
  await expect(soundClasses.locator("li")).toHaveCount(2);
  await expect(soundClasses.locator("li").nth(0)).toHaveAttribute("data-group", "human");
  await expect(soundClasses.locator("li").nth(0)).toContainText("Human sounds");
  await expect(soundClasses.locator("li").nth(0)).toContainText("4 detections");
  await expect(soundClasses.locator("li").nth(0).getByTestId("group-unvalidated")).toHaveText(
    "Unvalidated",
  );
  await expect(soundClasses.locator("li").nth(1)).toHaveAttribute("data-group", "environment");
  await expect(soundClasses.locator("li").nth(1)).toContainText("Environmental sounds");
  await expect(soundClasses.locator("li").nth(1)).toContainText("14 detections");

  // Days list: newest day first, expandable by keyboard and pointer to show detections + species.
  const days = page.getByTestId("fleet-timeline-days");
  const toggles = days.getByTestId("fleet-day-toggle");
  await expect(toggles).toHaveCount(2);
  await expect(toggles.first()).toHaveAttribute("aria-expanded", "false");

  await toggles.first().focus();
  await page.keyboard.press("Enter");
  await expect(toggles.first()).toHaveAttribute("aria-expanded", "true");
  const panelId = await toggles.first().getAttribute("aria-controls");
  expect(panelId).toBeTruthy();
  const firstPanel = page.locator(`#${panelId}`);
  await expect(firstPanel).toBeVisible();
  await expect(firstPanel).toContainText("Birds");
  await expect(firstPanel).toContainText("40 detections");
  await expect(firstPanel).toContainText("5 species");
  await expect(firstPanel).toContainText("Amphibians");
  await expect(firstPanel).toContainText("5 detections");
  await expect(firstPanel).toContainText("1 species");
  await expect(firstPanel).toContainText("Environmental sounds");
  await expect(firstPanel).toContainText("2 detections");
  await expect(firstPanel).toContainText("1 class");
  await expect(firstPanel).not.toContainText("1 classes");

  // Second day has 2 environmental sound classes (plural).
  await toggles.nth(1).click();
  await expect(days).toContainText("2 classes");

  // Space closes the first day again.
  await toggles.first().focus();
  await page.keyboard.press("Space");
  await expect(toggles.first()).toHaveAttribute("aria-expanded", "false");
  await expect(firstPanel).toHaveCount(0);
});

test("R5: station without groups shows a plain sentence, not an empty section; empty [] shows nothing heard", async ({
  page,
}) => {
  await mountWithTimeline(page, TIMELINE_WITHOUT_GROUPS);
  await page.goto(`/stations/${healthy.id}`);
  await expect(page.getByTestId("fleet-groups-heard")).toHaveCount(0);
  await expect(page.getByTestId("fleet-groups-unreported")).toHaveText(
    "This station does not report detections per group yet.",
  );
  await expect(page.getByTestId("fleet-day-toggle")).toHaveCount(0);

  await page.unrouteAll();
  await mountWithTimeline(page, TIMELINE_EMPTY_HEARD);
  await page.reload();
  await expect(page.getByTestId("fleet-groups-unreported")).toHaveCount(0);
  await expect(page.getByTestId("fleet-groups-heard")).toBeVisible();
  await expect(page.getByTestId("fleet-groups-empty")).toHaveText(
    "Nothing heard in the days shown.",
  );
});

test("R5: mixed days say from when groups count and unknown open-enum categories show raw name with neutral sign", async ({
  page,
}) => {
  await mountWithTimeline(page, TIMELINE_MIXED);
  await page.goto(`/stations/${healthy.id}`);
  const section = page.getByTestId("fleet-groups-heard");
  await expect(section.getByTestId("fleet-groups-since")).toContainText("Groups counted from");
  await expect(section.getByTestId("fleet-groups-animals")).toContainText("120 detections");
  // Two days with categories have toggles; the older day without categories stays plain.
  await expect(page.getByTestId("fleet-day-toggle")).toHaveCount(2);

  // Downgraded station ([with, without, without]): must not falsely claim "from <date>".
  await page.unrouteAll();
  await mountWithTimeline(page, {
    bucket: "day",
    timezone: "UTC",
    items: [
      {
        start: dayIso(2),
        detection_count: 10,
        species_count: 3,
        categories: [
          { category: "bird", record_type: "species", detection_count: 10, species_count: 3 },
        ],
      },
      { start: dayIso(1), detection_count: 500, species_count: 18 },
      { start: dayIso(0), detection_count: 600, species_count: 20 },
    ],
  });
  await page.reload();
  await expect(page.getByTestId("fleet-groups-since")).toHaveCount(0);
  await expect(page.getByTestId("fleet-groups-until")).toContainText("Groups counted only up to");
  await expect(page.getByTestId("fleet-groups-until")).toContainText("1 of 3 days");

  // Gapped station ([with, without, with]): states how many days are counted.
  await page.unrouteAll();
  await mountWithTimeline(page, {
    bucket: "day",
    timezone: "UTC",
    items: [
      {
        start: dayIso(2),
        detection_count: 10,
        species_count: 3,
        categories: [
          { category: "bird", record_type: "species", detection_count: 10, species_count: 3 },
        ],
      },
      { start: dayIso(1), detection_count: 500, species_count: 18 },
      {
        start: dayIso(0),
        detection_count: 20,
        species_count: 4,
        categories: [
          { category: "bird", record_type: "species", detection_count: 20, species_count: 4 },
        ],
      },
    ],
  });
  await page.reload();
  await expect(page.getByTestId("fleet-groups-since")).toHaveCount(0);
  await expect(page.getByTestId("fleet-groups-gaps")).toHaveText("Groups counted for 2 of 3 days.");

  await page.unrouteAll();
  await mountWithTimeline(page, TIMELINE_UNKNOWN_CATEGORY);
  await page.reload();
  const unknownRow = page.getByTestId("fleet-groups-animals").locator('[data-group="crustacean"]');
  await expect(unknownRow).toBeVisible();
  await expect(unknownRow).toContainText("crustacean");
  await expect(unknownRow).toContainText("8 detections");
  await expect(unknownRow.locator("svg")).toHaveCount(1);
  await expect(unknownRow.getByTestId("group-unvalidated")).toHaveText("Unvalidated");

  // Unknown categories named like Object.prototype members render without error.
  await page.unrouteAll();
  await mountWithTimeline(page, {
    bucket: "day",
    timezone: "UTC",
    items: [
      {
        start: dayIso(0),
        detection_count: 15,
        species_count: 5,
        categories: [
          {
            category: "constructor" as FleetSchemas["SpeciesCategory"],
            record_type: "species",
            detection_count: 3,
            species_count: 1,
          },
          {
            category: "valueOf" as FleetSchemas["SpeciesCategory"],
            record_type: "species",
            detection_count: 4,
            species_count: 1,
          },
          {
            category: "hasOwnProperty" as FleetSchemas["SpeciesCategory"],
            record_type: "species",
            detection_count: 2,
            species_count: 1,
          },
          {
            category: "toString" as FleetSchemas["SpeciesCategory"],
            record_type: "species",
            detection_count: 1,
            species_count: 1,
          },
          {
            category: "bird",
            record_type: "species",
            detection_count: 5,
            species_count: 1,
          },
        ],
      },
    ],
  });
  await page.reload();
  const protoAnimals = page.getByTestId("fleet-groups-animals");
  await expect(protoAnimals.locator("li")).toHaveCount(5);
  for (const name of ["constructor", "hasOwnProperty", "toString", "valueOf"]) {
    const row = protoAnimals.locator(`[data-group="${name}"]`);
    await expect(row).toBeVisible();
    await expect(row).toContainText(name);
    await expect(row.locator("svg")).toHaveCount(1);
    await expect(row.getByTestId("group-unvalidated")).toHaveText("Unvalidated");
  }
});

test.describe("in German", () => {
  test.use({ locale: "de-DE" });

  test("R5: groups heard, unvalidated mark, day breakdown, and notices speak German", async ({
    page,
  }) => {
    await mountWithTimeline(page, TIMELINE_WITH_GROUPS);
    await page.goto(`/stations/${healthy.id}`);
    const section = page.getByTestId("fleet-groups-heard");
    await expect(section.getByRole("heading", { name: "Gehörte Gruppen" })).toBeVisible();
    await expect(section).toContainText("Vögel");
    await expect(section).toContainText("Fledermäuse");
    await expect(section).toContainText("Unvalidiert");
    await expect(section).toContainText("Geräuschklassen");
    await expect(section).toContainText("Menschliche Geräusche");

    await page.getByTestId("fleet-day-toggle").first().click();
    await expect(page.getByTestId("fleet-timeline-days")).toContainText("5 Arten");
    await expect(page.getByTestId("fleet-timeline-days")).toContainText("1 Klasse");
    await expect(page.getByTestId("fleet-timeline-days")).not.toContainText("1 Klassen");
    await page.getByTestId("fleet-day-toggle").nth(1).click();
    await expect(page.getByTestId("fleet-timeline-days")).toContainText("2 Klassen");

    await page.unrouteAll();
    await mountWithTimeline(page, TIMELINE_MIXED);
    await page.reload();
    await expect(page.getByTestId("fleet-groups-since")).toContainText("Gruppen gezählt ab");

    await page.unrouteAll();
    await mountWithTimeline(page, TIMELINE_WITHOUT_GROUPS);
    await page.reload();
    await expect(page.getByTestId("fleet-groups-unreported")).toHaveText(
      "Diese Station meldet noch keine Erkennungen pro Gruppe.",
    );
  });
});

test("R6: phone width 375 px has no horizontal overflow, >= 44 px day toggles, and passes light and dark contrast", async ({
  browser,
}, testInfo) => {
  for (const scheme of ["light", "dark"] as const) {
    const context = await browser.newContext({
      viewport: { width: 375, height: 812 },
      hasTouch: true,
      isMobile: true,
      colorScheme: scheme,
      locale: "de-DE",
      timezoneId: "UTC",
      baseURL: testInfo.project.use.baseURL,
    });
    const page = await context.newPage();
    try {
      await mountWithTimeline(page, TIMELINE_WITH_GROUPS);
      await page.goto(`/stations/${healthy.id}`);
      await expect(page.getByTestId("fleet-groups-heard")).toBeVisible();
      await page.getByTestId("fleet-day-toggle").first().click();

      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
      );
      expect(overflow, `${scheme} @ 375px horizontal overflow`).toBeLessThanOrEqual(0);

      for (const toggle of await page.getByTestId("fleet-day-toggle").all()) {
        const box = await toggle.boundingBox();
        expect(box?.width ?? 0).toBeGreaterThanOrEqual(43.5);
        expect(box?.height ?? 0).toBeGreaterThanOrEqual(43.5);
      }

      const contrastIssues = await auditContrastIn(page, "fleet-detail-timeline");
      expect(contrastIssues, `${scheme} contrast issues`).toEqual([]);
    } finally {
      await context.close();
    }
  }
});

test("R5: retired station keeps unvalidated labels muted without warning alarm colours", async ({
  page,
}) => {
  await playBack(page, {
    ...fleet,
    [`/stations/${retiredStation.id}`]: retiredStation,
    [`/stations/${retiredStation.id}/stats/detections/timeline`]: TIMELINE_WITH_GROUPS,
  });
  await page.goto(`/stations/${retiredStation.id}`);
  const section = page.getByTestId("fleet-groups-heard");
  await expect(section).toBeVisible();
  await expect(section.getByTestId("group-unvalidated")).toHaveCount(4);
  await expect(section.locator(".bg-warning-soft")).toHaveCount(0);

  await page.getByTestId("fleet-day-toggle").first().click();
  await expect(page.getByTestId("fleet-timeline-days").locator(".bg-warning-soft")).toHaveCount(0);
});
