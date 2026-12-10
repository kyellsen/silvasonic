// Phone layout and touch-target invariants (WP-G3):
// T-1: no route scrolls sideways at 360, 390 or 412 CSS px.
// T-2: every visible interactive control has a >= 44 x 44 CSS px hit area on coarse pointers.
import { expect, type Page, test } from "@playwright/test";
import { onPhone, playBack, recorded } from "./api.ts";
import { fleet, healthy, silent as silentStation } from "./fleet.ts";
import {
  ACTIVE_ALERTS,
  ALL_ROUTES,
  MICS_WITH_CAPTURE,
  STATION_WITH_META,
} from "./phone-fixtures.ts";
import { reported } from "./reported.ts";

const PHONE_WIDTHS = [360, 390, 412] as const;
const MIN_HIT_PX = 43.5; // Allows 0.5 px subpixel rounding for a 44 CSS px target.

async function settleLayout(page: Page): Promise<void> {
  await page.evaluate(async () => {
    if (document.fonts) await document.fonts.ready;
    await new Promise<void>((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
    );
  });
}

async function auditTouchTargets(page: Page, minPx = MIN_HIT_PX): Promise<string[]> {
  return page.evaluate((threshold) => {
    const selector =
      'button, a[href], summary, input:not([type="hidden"]), select, textarea, [role="button"], [role="switch"], [role="tab"], [role="checkbox"], [role="radio"], [role="menuitem"], [role="menuitemcheckbox"], [role="menuitemradio"]';
    const findings: string[] = [];

    for (const el of document.querySelectorAll(selector)) {
      const style = getComputedStyle(el);
      if (
        style.display === "none" ||
        style.visibility === "hidden" ||
        Number.parseFloat(style.opacity) === 0
      ) {
        continue;
      }
      const srOnly = el.classList.contains("sr-only");
      const labelledInput =
        el instanceof HTMLInputElement &&
        (el.type === "checkbox" || el.type === "radio") &&
        el.labels !== null &&
        el.labels.length > 0;
      if (srOnly && !labelledInput) continue;

      const rect = el.getBoundingClientRect();
      if (!labelledInput && rect.width <= 2 && rect.height <= 2) continue;

      // Links inside running text are exempt.
      if (el.tagName === "A" && style.display === "inline" && el.parentElement) {
        const siblingText = [...el.parentElement.childNodes]
          .filter((node) => node !== el && node.nodeType === Node.TEXT_NODE)
          .map((node) => node.textContent ?? "")
          .join("")
          .trim();
        if (siblingText.length > 0) continue;
      }

      let effW = srOnly ? 0 : rect.width;
      let effH = srOnly ? 0 : rect.height;

      // Include expanded hit area from ::before / ::after pseudo-elements.
      if (!srOnly) {
        for (const pseudo of ["::after", "::before"] as const) {
          const ps = getComputedStyle(el, pseudo);
          if (ps.content && ps.content !== "none" && ps.pointerEvents !== "none") {
            const pw = Number.parseFloat(ps.width);
            const ph = Number.parseFloat(ps.height);
            if (!Number.isNaN(pw) && pw > effW) effW = pw;
            if (!Number.isNaN(ph) && ph > effH) effH = ph;
          }
        }
      }

      // Checkboxes and radios wrapped in a visible <label> share the label's hit area.
      if (labelledInput && el.labels) {
        let visibleLabel = false;
        for (const label of el.labels) {
          const ls = getComputedStyle(label);
          if (ls.display === "none" || ls.visibility === "hidden") continue;
          const lr = label.getBoundingClientRect();
          if (lr.width <= 0 || lr.height <= 0) continue;
          visibleLabel = true;
          if (lr.width > effW) effW = lr.width;
          if (lr.height > effH) effH = lr.height;
        }
        if (srOnly && !visibleLabel) continue;
      }

      if (effW < threshold || effH < threshold) {
        const tag = el.tagName.toLowerCase();
        const role = el.getAttribute("role");
        const testid = el.getAttribute("data-testid");
        const labelledBy = el.getAttribute("aria-labelledby");
        const labelText =
          labelledInput && el.labels
            ? [...el.labels].map((label) => label.textContent ?? "").join(" ")
            : "";
        const name = (
          el.getAttribute("aria-label") ||
          (labelledBy ? (document.getElementById(labelledBy)?.textContent ?? "") : "") ||
          labelText ||
          el.textContent ||
          ""
        )
          .trim()
          .replace(/\s+/g, " ")
          .slice(0, 40);
        const desc = `${tag}${role ? `[role=${role}]` : ""}${testid ? `[${testid}]` : ""} "${name}"`;
        findings.push(`${desc}: ${Math.round(effW * 10) / 10}x${Math.round(effH * 10) / 10}px`);
      }
    }

    return findings;
  }, minPx);
}

async function checkStorageThresholds(page: Page): Promise<{ checked: number; issues: string[] }> {
  return page.evaluate(() => {
    const usage = document.querySelector('[data-testid="storage-usage"]');
    if (!usage) return { checked: 0, issues: ["storage-usage missing"] };
    const p = [...usage.querySelectorAll("p")].find(
      (el) => /70\s*%/.test(el.textContent ?? "") && /90\s*%/.test(el.textContent ?? ""),
    );
    if (!p) return { checked: 0, issues: ["thresholds paragraph missing"] };

    // Flatten text nodes so Range spans across inline children if present.
    const textNodes: { node: Text; start: number; end: number }[] = [];
    const walker = document.createTreeWalker(p, NodeFilter.SHOW_TEXT);
    let full = "";
    let current = walker.nextNode();
    while (current) {
      const text = current.textContent ?? "";
      textNodes.push({
        node: current as Text,
        start: full.length,
        end: full.length + text.length,
      });
      full += text;
      current = walker.nextNode();
    }

    function locate(offset: number): { node: Text; offset: number } | null {
      for (const entry of textNodes) {
        if (offset >= entry.start && offset <= entry.end) {
          return { node: entry.node, offset: offset - entry.start };
        }
      }
      return null;
    }

    const issues: string[] = [];
    let checked = 0;
    const pattern = /(?:Warnung|Kritisch|Notfall|Warning|Critical|Emergency)\s+\d+\s*%/g;
    for (const match of full.matchAll(pattern)) {
      const startIdx = match.index;
      if (startIdx === undefined) continue;
      const startPos = locate(startIdx);
      const endPos = locate(startIdx + match[0].length);
      if (!startPos || !endPos) continue;
      checked += 1;
      const r = document.createRange();
      r.setStart(startPos.node, startPos.offset);
      r.setEnd(endPos.node, endPos.offset);
      const rects = [...r.getClientRects()].filter((rect) => rect.width > 0 && rect.height > 0);
      if (rects.length > 1) {
        const tops = rects.map((rect) => Math.round(rect.top));
        if (Math.max(...tops) - Math.min(...tops) > 4) {
          issues.push(`"${match[0]}" wrapped across lines (tops=${tops.join(",")})`);
        }
      }
    }
    return { checked, issues };
  });
}

test.describe("phone layout invariants (de)", () => {
  test.use({ locale: "de-DE" });

  test("T-1: no route overflows horizontally at 360, 390 or 412 px", async ({ page }, testInfo) => {
    test.skip(!onPhone(testInfo.project.name), "phone viewport check");
    test.setTimeout(90_000);

    const violations: string[] = [];

    for (const route of ALL_ROUTES) {
      await page.unrouteAll({ behavior: "ignoreErrors" });
      await route.setup(page);
      await page.setViewportSize({ width: PHONE_WIDTHS[0], height: 844 });
      await page.goto(route.url);
      await route.ready(page);

      for (const width of PHONE_WIDTHS) {
        await page.setViewportSize({ width, height: 844 });
        await settleLayout(page);

        const result = await page.evaluate(() => {
          const doc = document.documentElement;
          const main = document.querySelector("main");
          const docOver = doc.scrollWidth - doc.clientWidth;
          const mainOver = main ? main.scrollWidth - main.clientWidth : 0;
          const offenders: string[] = [];

          if (docOver > 0 || mainOver > 0) {
            const limit = main ? main.getBoundingClientRect().right : window.innerWidth;
            const root = main ?? document.body;
            for (const el of root.querySelectorAll("*")) {
              const st = getComputedStyle(el);
              if (st.display === "none" || st.visibility === "hidden") continue;
              let insideScroller = false;
              let parent = el.parentElement;
              while (parent && parent !== root && parent !== document.body) {
                const ps = getComputedStyle(parent);
                if (ps.overflowX === "auto" || ps.overflowX === "scroll") {
                  insideScroller = true;
                  break;
                }
                parent = parent.parentElement;
              }
              if (insideScroller) continue;
              const rect = el.getBoundingClientRect();
              if (rect.right > limit + 1) {
                const id = el.getAttribute("data-testid");
                const tag = el.tagName.toLowerCase();
                offenders.push(
                  `${tag}${id ? `[${id}]` : ""}(w=${Math.round(rect.width)},over=${Math.round(rect.right - limit)})`,
                );
                if (offenders.length >= 3) break;
              }
            }
          }

          return {
            docSW: doc.scrollWidth,
            docCW: doc.clientWidth,
            mainSW: main?.scrollWidth ?? 0,
            mainCW: main?.clientWidth ?? 0,
            docOver,
            mainOver,
            offenders,
          };
        });

        if (result.docOver > 0 || result.mainOver > 0) {
          violations.push(
            `${route.name} (${route.url}) @ ${width}px: doc ${result.docSW}/${result.docCW}, main ${result.mainSW}/${result.mainCW}${result.offenders.length > 0 ? ` [${result.offenders.join(", ")}]` : ""}`,
          );
        }
      }
    }

    expect(violations, `Horizontal overflow detected:\n${violations.join("\n")}`).toEqual([]);
  });

  test("T-2: every visible interactive control has a 44 x 44 px hit area on coarse pointers", async ({
    page,
  }, testInfo) => {
    test.skip(!onPhone(testInfo.project.name), "coarse-pointer phone check");
    test.setTimeout(90_000);

    const isCoarse = await page.evaluate(() => matchMedia("(pointer: coarse)").matches);
    expect(isCoarse, "phone project must match (pointer: coarse)").toBe(true);

    const violations: string[] = [];

    for (const route of ALL_ROUTES) {
      await page.unrouteAll({ behavior: "ignoreErrors" });
      await route.setup(page);
      await page.setViewportSize({ width: 360, height: 844 });
      await page.goto(route.url);
      await route.ready(page);

      for (const width of [360, 412] as const) {
        await page.setViewportSize({ width, height: 915 });
        await settleLayout(page);

        const small = await auditTouchTargets(page);
        for (const item of small) {
          violations.push(`${route.name} (${route.url}) @ ${width}px: ${item}`);
        }
      }

      // Real pointer hit-testing for pseudo-element expanded hit boxes.
      if (route.name === "station-modules") {
        const switchHits = await page.evaluate(() => {
          const switches = [...document.querySelectorAll<HTMLElement>('[role="switch"]')];
          return switches.map((el) => {
            el.scrollIntoView({ block: "center" });
            const r = el.getBoundingClientRect();
            const cx = r.left + r.width / 2;
            const cy = r.top + r.height / 2;
            const top = document.elementFromPoint(cx, cy - 20);
            const bottom = document.elementFromPoint(cx, cy + 20);
            return (top === el || el.contains(top)) && (bottom === el || el.contains(bottom));
          });
        });
        expect(switchHits.length).toBeGreaterThan(0);
        expect(
          switchHits.every(Boolean),
          "Switch ::after hit box must span +-20 px vertically",
        ).toBe(true);
      }
      if (route.name === "console-stations") {
        const headerHits = await page.evaluate(() => {
          const cards = [
            ...document.querySelectorAll<HTMLElement>('[data-testid="fleet-station"]'),
          ];
          return cards.map((card) => {
            const header = card.querySelector<HTMLElement>("header");
            const link = header?.querySelector<HTMLAnchorElement>("h2 a");
            if (!header || !link) return false;
            header.scrollIntoView({ block: "center" });
            const r = header.getBoundingClientRect();
            const cx = r.left + r.width / 2;
            const top = document.elementFromPoint(cx, r.top + 4);
            const bottom = document.elementFromPoint(cx, r.bottom - 4);
            return (
              (top === link || link.contains(top)) && (bottom === link || link.contains(bottom))
            );
          });
        });
        expect(headerHits.length).toBeGreaterThan(0);
        expect(
          headerHits.every(Boolean),
          "StationCard header ::after hit box must cover top and bottom edges of header",
        ).toBe(true);
      }
    }

    expect(
      violations,
      `Interactive elements below 44 x 44 px (${violations.length}):\n${violations.join("\n")}`,
    ).toEqual([]);
  });

  test("T-2: wide coarse-pointer shell keeps RangeControl, PlayerBar and CoverageCard targets >= 44 px", async ({
    page,
  }, testInfo) => {
    test.skip(!onPhone(testInfo.project.name), "coarse-pointer wide-shell check");
    await page.setViewportSize({ width: 1280, height: 800 });
    await playBack(page, {
      ...reported,
      "/stats/recordings/coverage": recorded.coverage.today,
    });
    await page.route("**/api/v1/recordings/*/audio*", (route) =>
      route.fulfill({ status: 200, contentType: "audio/wav", body: Buffer.alloc(44) }),
    );
    await page.goto("/timeline");
    await expect(page.getByTestId("range-control")).toBeVisible();
    await expect(page.getByTestId("coverage-grid")).toBeVisible();
    await page.getByTestId("timeline-recordings").getByRole("button").first().click();
    await expect(page.getByTestId("recording-details")).toBeVisible();
    await page.getByTestId("recording-details").getByRole("button").first().click();
    await expect(page.getByTestId("player-bar")).toBeVisible();
    await settleLayout(page);

    const check = await page.evaluate(() => {
      const isCoarse = matchMedia("(pointer: coarse)").matches;
      const shell = document.querySelector("[data-shell]")?.getAttribute("data-shell");
      const radios = [
        ...document.querySelectorAll<HTMLElement>('[data-testid="range-control"] [role="radio"]'),
      ].map((el) => {
        const r = el.getBoundingClientRect();
        let effW = r.width;
        let effH = r.height;
        const after = getComputedStyle(el, "::after");
        if (after.content && after.content !== "none" && after.pointerEvents !== "none") {
          const pw = Number.parseFloat(after.width);
          const ph = Number.parseFloat(after.height);
          if (!Number.isNaN(pw) && pw > effW) effW = pw;
          if (!Number.isNaN(ph) && ph > effH) effH = ph;
        }
        const cx = r.left + r.width / 2;
        const cy = r.top + r.height / 2;
        const topHit = document.elementFromPoint(cx, cy - 20);
        const bottomHit = document.elementFromPoint(cx, cy + 20);
        return {
          text: (el.textContent ?? "").trim(),
          effW: Math.round(effW * 10) / 10,
          effH: Math.round(effH * 10) / 10,
          hitSpanOk:
            (topHit === el || el.contains(topHit)) && (bottomHit === el || el.contains(bottomHit)),
        };
      });
      const slider = document.querySelector<HTMLElement>('[data-testid="player-position"]');
      const sliderRect = slider?.getBoundingClientRect() ?? null;
      return {
        isCoarse,
        shell,
        radios,
        sliderW: sliderRect ? Math.round(sliderRect.width * 10) / 10 : 0,
        sliderH: sliderRect ? Math.round(sliderRect.height * 10) / 10 : 0,
      };
    });

    expect(check.isCoarse).toBe(true);
    expect(check.shell).toBe("wide");
    expect(check.radios.length).toBeGreaterThanOrEqual(5);
    for (const radio of check.radios) {
      expect(
        radio.effW,
        `RangeControl radio "${radio.text}" width ${radio.effW}px < 44px`,
      ).toBeGreaterThanOrEqual(MIN_HIT_PX);
      expect(
        radio.effH,
        `RangeControl radio "${radio.text}" height ${radio.effH}px < 44px`,
      ).toBeGreaterThanOrEqual(MIN_HIT_PX);
      expect(
        radio.hitSpanOk,
        `RangeControl radio "${radio.text}" hit area does not span +-20px vertically`,
      ).toBe(true);
    }
    expect(check.sliderW).toBeGreaterThanOrEqual(MIN_HIT_PX);
    expect(check.sliderH).toBeGreaterThanOrEqual(MIN_HIT_PX);

    // Audit every interactive control on the page (including all CoverageCard cells)
    // across wide coarse-pointer tablet viewports for both today and season ranges.
    const violations: string[] = [];
    for (const vp of [
      { width: 1280, height: 800 },
      { width: 1024, height: 768 },
    ]) {
      await page.setViewportSize(vp);
      await settleLayout(page);
      for (const hit of await auditTouchTargets(page)) {
        violations.push(`/timeline (today) @ ${vp.width}x${vp.height}: ${hit}`);
      }
    }

    await page.unrouteAll({ behavior: "ignoreErrors" });
    await playBack(page, {
      ...reported,
      "/stats/recordings/coverage": recorded.coverage.season,
    });
    await page.setViewportSize({ width: 1280, height: 800 });
    await page.goto("/timeline?range=season");
    await expect(page.getByTestId("coverage-grid")).toBeVisible();
    for (const vp of [
      { width: 1280, height: 800 },
      { width: 1024, height: 768 },
    ]) {
      await page.setViewportSize(vp);
      await settleLayout(page);
      for (const hit of await auditTouchTargets(page)) {
        violations.push(`/timeline?range=season @ ${vp.width}x${vp.height}: ${hit}`);
      }
    }

    expect(
      violations,
      `Wide coarse-pointer targets below 44 x 44 px (${violations.length}):\n${violations.slice(0, 10).join("\n")}`,
    ).toEqual([]);
  });

  test("T-2: Discover head with a group selected keeps the phone menu and wide links >= 44 x 44 px in de and en", async ({
    browser,
  }, testInfo) => {
    test.skip(!onPhone(testInfo.project.name), "coarse-pointer Discover group check");
    const violations: string[] = [];

    for (const locale of ["de-DE", "en-US"] as const) {
      const context = await browser.newContext({
        viewport: { width: 360, height: 844 },
        hasTouch: true,
        isMobile: true,
        locale,
        timezoneId: "Europe/Berlin",
        baseURL: testInfo.project.use.baseURL,
      });
      const page = await context.newPage();
      try {
        await playBack(page, reported);
        await page.goto("/discover?group=birds&range=season");
        await expect(page.getByTestId("discover-groups")).toBeVisible();

        for (const vp of [
          { width: 360, height: 844 },
          { width: 412, height: 915 },
          { width: 1280, height: 800 },
        ]) {
          await page.setViewportSize(vp);
          await settleLayout(page);
          for (const hit of await auditTouchTargets(page)) {
            violations.push(`${locale} @ ${vp.width}x${vp.height}: ${hit}`);
          }
          if (vp.width < 1024) {
            await expect(page.getByTestId("discover-groups")).toHaveAttribute("data-mode", "menu");
            const overflow = await page.evaluate(
              () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
            );
            expect(overflow, `${locale} @ ${vp.width}px horizontal overflow`).toBeLessThanOrEqual(
              0,
            );
            await page.getByTestId("discover-groups-trigger").click();
            await expect(page.getByTestId("discover-groups-menu")).toBeVisible();
            await settleLayout(page);
            expect(
              await page.getByTestId("discover-groups-menu").getByRole("menuitemradio").count(),
            ).toBeGreaterThanOrEqual(6);
            for (const hit of await auditTouchTargets(page)) {
              violations.push(`${locale} @ ${vp.width}x${vp.height} (menu open): ${hit}`);
            }
            await page.keyboard.press("Escape");
            await expect(page.getByTestId("discover-groups-menu")).toHaveCount(0);
          } else {
            await expect(page.getByTestId("discover-groups")).toHaveAttribute("data-mode", "bar");
            const groupLinks = await page.evaluate(() =>
              [
                ...document.querySelectorAll<HTMLAnchorElement>(
                  '[data-testid="discover-groups"] a',
                ),
              ].map((a) => {
                const r = a.getBoundingClientRect();
                return {
                  text: (a.textContent ?? "").trim(),
                  width: Math.round(r.width * 10) / 10,
                  height: Math.round(r.height * 10) / 10,
                };
              }),
            );
            expect(groupLinks.length).toBeGreaterThanOrEqual(6);
            for (const link of groupLinks) {
              if (link.width < MIN_HIT_PX || link.height < MIN_HIT_PX) {
                violations.push(
                  `${locale} @ ${vp.width}x${vp.height} discover-groups "${link.text}": ${link.width}x${link.height}px`,
                );
              }
            }
          }
        }
      } finally {
        await context.close();
      }
    }

    expect(violations, `Discover group touch-target violations:\n${violations.join("\n")}`).toEqual(
      [],
    );
  });

  test("T-3: phone timeline hourly coverage scrolls inside its card with >= 28 px cells and opens on the current hour", async ({
    page,
  }, testInfo) => {
    const phone = onPhone(testInfo.project.name);
    await playBack(page, {
      ...reported,
      "/stats/recordings/coverage": recorded.coverage.today,
    });
    await page.goto("/timeline");
    await expect(page.getByTestId("coverage-grid")).toBeVisible();
    await settleLayout(page);

    const metrics = await page.evaluate(() => {
      const grid = document.querySelector<HTMLElement>('[data-testid="coverage-grid"]');
      const scroller = grid?.parentElement;
      if (!grid || !scroller) return null;
      const scrollerRect = scroller.getBoundingClientRect();
      const firstRow = grid.querySelector('[data-testid="coverage-row"]');
      const buttons = [...(firstRow?.querySelectorAll("button") ?? [])];
      const widths = buttons.map((b) => b.getBoundingClientRect().width);
      const heights = buttons.map((b) => b.getBoundingClientRect().height);

      // Clock is 2026-12-05T18:50:00Z = 19:50 Europe/Berlin -> hour index 19 (19:00-20:00).
      const currentCell = buttons[19]?.getBoundingClientRect() ?? null;
      const currentInView =
        currentCell !== null &&
        currentCell.left >= scrollerRect.left - 1 &&
        currentCell.right <= scrollerRect.right + 1;

      const hasCutCell = buttons.some((b) => {
        const r = b.getBoundingClientRect();
        return (
          (r.left < scrollerRect.left - 1 && r.right > scrollerRect.left + 1) ||
          (r.left < scrollerRect.right - 1 && r.right > scrollerRect.right + 1)
        );
      });
      const hasFadeCue =
        scroller.parentElement?.querySelector('[data-scroll-cue="visible"]') !== null;

      // Hour labels live inside the grid (same scroll container as the cells).
      const hasLabelsInScroller = grid.textContent?.includes("18:00") ?? false;
      const headingRect = firstRow?.querySelector("p")?.getBoundingClientRect() ?? null;
      const headingUnclipped =
        headingRect !== null &&
        headingRect.left >= scrollerRect.left - 1 &&
        headingRect.right <= scrollerRect.right + 1;

      return {
        cellCount: buttons.length,
        minWidth: Math.min(...widths),
        minHeight: Math.min(...heights),
        scrollWidth: scroller.scrollWidth,
        clientWidth: scroller.clientWidth,
        scrollLeft: scroller.scrollLeft,
        currentInView,
        hasCutCell,
        hasFadeCue,
        hasLabelsInScroller,
        headingUnclipped,
      };
    });

    expect(metrics).not.toBeNull();
    if (!metrics) return;

    expect(metrics.cellCount).toBe(24);
    expect(metrics.hasLabelsInScroller).toBe(true);
    expect(metrics.headingUnclipped).toBe(true);

    if (phone) {
      expect(metrics.minWidth).toBeGreaterThanOrEqual(28);
      expect(metrics.minHeight).toBeGreaterThanOrEqual(43.5);
      expect(metrics.scrollWidth).toBeGreaterThan(metrics.clientWidth);
      expect(metrics.scrollLeft).toBeGreaterThan(0);
      expect(metrics.currentInView).toBe(true);
      expect(metrics.hasCutCell || metrics.hasFadeCue).toBe(true);
    } else {
      // Desktop layout must not start scrolling horizontally for a 24-hour day.
      expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.clientWidth);
    }
  });

  test("T-3: phone timeline coverage preserves manual scroll across background polls and clock ticks", async ({
    page,
  }, testInfo) => {
    test.skip(!onPhone(testInfo.project.name), "phone timeline scroll preservation check");
    await playBack(
      page,
      {
        ...reported,
        "/stats/recordings/coverage": recorded.coverage.today,
      },
      { ticking: true },
    );
    await page.goto("/timeline");
    await expect(page.getByTestId("coverage-grid")).toBeVisible();
    await settleLayout(page);

    const readScrollLeft = () =>
      page.evaluate(() => {
        const grid = document.querySelector<HTMLElement>('[data-testid="coverage-grid"]');
        return Math.round(grid?.parentElement?.scrollLeft ?? -1);
      });

    const initialScroll = await readScrollLeft();
    expect(initialScroll).toBeGreaterThan(0);

    // User scrolls left to inspect morning hours; 30 s station refresh must not yank it back.
    await page.evaluate(() => {
      const scroller = document.querySelector<HTMLElement>(
        '[data-testid="coverage-grid"]',
      )?.parentElement;
      if (scroller) scroller.scrollLeft = 0;
    });
    expect(await readScrollLeft()).toBe(0);

    await page.clock.runFor(31_000);
    await settleLayout(page);
    expect(
      await readScrollLeft(),
      "30 s /microphones poll must not reset manual coverage scroll",
    ).toBe(0);

    // Freeze /microphones with 503 so only the 60 s range.tick() fires; scroll must still stay at 0.
    await page.route("**/api/v1/microphones*", (route) =>
      route.fulfill({
        status: 503,
        contentType: "application/problem+json",
        body: JSON.stringify({
          type: "about:blank",
          title: "Service Unavailable",
          status: 503,
          code: "unavailable",
        }),
      }),
    );
    await page.evaluate(() => {
      const scroller = document.querySelector<HTMLElement>(
        '[data-testid="coverage-grid"]',
      )?.parentElement;
      if (scroller) scroller.scrollLeft = 0;
    });

    await page.clock.runFor(35_000);
    await settleLayout(page);
    expect(await readScrollLeft(), "60 s range.tick() must not reset manual coverage scroll").toBe(
      0,
    );

    // Switching to another time range in-place (without remounting CoverageCard)
    // still applies initial scroll for the new range and again when switching back.
    await page.unroute("**/api/v1/microphones*");
    await page.route("**/api/v1/stats/recordings/coverage*", (route) => {
      const url = new URL(route.request().url());
      const body =
        url.searchParams.get("bucket") === "day"
          ? recorded.coverage.season
          : recorded.coverage.today;
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(body),
      });
    });

    await page.getByTestId("range-chip").click();
    await expect(page.getByTestId("range-panel")).toBeVisible();
    await page.getByTestId("range-panel").getByRole("radio").last().click();
    await expect(page).toHaveURL(/range=season/);
    await expect(
      page
        .getByTestId("coverage-grid")
        .locator('[data-testid="coverage-row"]')
        .first()
        .locator("button"),
    ).toHaveCount(280);
    await settleLayout(page);
    const seasonScroll = await readScrollLeft();
    expect(
      seasonScroll,
      "In-place switch to season should position initial scroll at its newest end",
    ).toBeGreaterThan(initialScroll);

    await page.getByTestId("range-chip").click();
    await expect(page.getByTestId("range-panel")).toBeVisible();
    await page.getByTestId("range-panel").getByRole("radio").first().click();
    await expect(
      page
        .getByTestId("coverage-grid")
        .locator('[data-testid="coverage-row"]')
        .first()
        .locator("button"),
    ).toHaveCount(24);
    await settleLayout(page);
    expect(
      await readScrollLeft(),
      "In-place switch back to today should restore initial scroll on the current hour",
    ).toBe(initialScroll);
  });

  test("T-3: desktop long-range timeline renders no phone scroll-fade overlays", async ({
    page,
  }, testInfo) => {
    test.skip(onPhone(testInfo.project.name), "desktop long-range timeline check");
    await playBack(page, {
      ...reported,
      "/stats/recordings/coverage": recorded.coverage.season,
    });
    await page.goto("/timeline?range=season");
    await expect(page.getByTestId("coverage-grid")).toBeVisible();
    await settleLayout(page);

    const state = await page.evaluate(() => {
      const grid = document.querySelector<HTMLElement>('[data-testid="coverage-grid"]');
      const scroller = grid?.parentElement;
      return {
        scrollWidth: scroller?.scrollWidth ?? 0,
        clientWidth: scroller?.clientWidth ?? 0,
        cues: grid?.querySelectorAll('[data-scroll-cue="visible"]').length ?? -1,
      };
    });

    expect(state.scrollWidth).toBeGreaterThan(state.clientWidth);
    expect(state.cues).toBe(0);
  });

  test("T-4: RecordingDetails action buttons stack in narrow containers with no text overflow", async ({
    page,
  }) => {
    await playBack(page, {
      ...reported,
      "/stats/recordings/coverage": recorded.coverage.today,
    });
    await page.goto("/timeline");
    await page.getByTestId("timeline-recordings").getByRole("button").first().click();
    await expect(page.getByTestId("recording-details")).toBeVisible();
    await settleLayout(page);

    const check = await page.evaluate(() => {
      const details = document.querySelector<HTMLElement>('[data-testid="recording-details"]');
      if (!details) return null;
      const detailsRect = details.getBoundingClientRect();
      const buttons = [...details.querySelectorAll<HTMLElement>('[data-slot="button"]')].map(
        (el) => {
          const r = el.getBoundingClientRect();
          const range = document.createRange();
          range.selectNodeContents(el);
          const contentRect = range.getBoundingClientRect();
          return {
            text: (el.textContent ?? "").trim(),
            scrollWidth: el.scrollWidth,
            clientWidth: el.clientWidth,
            left: Math.round(r.left),
            top: Math.round(r.top),
            bottom: Math.round(r.bottom),
            right: Math.round(r.right),
            contentLeft: Math.round(contentRect.left),
            contentRight: Math.round(contentRect.right),
          };
        },
      );
      return {
        containerWidth: Math.round(detailsRect.width),
        containerRight: Math.round(detailsRect.right),
        buttons,
      };
    });

    expect(check).not.toBeNull();
    if (!check) return;

    expect(check.buttons.length).toBeGreaterThanOrEqual(2);
    for (const btn of check.buttons) {
      expect(
        btn.scrollWidth,
        `Button "${btn.text}" overflows horizontally (${btn.scrollWidth} > ${btn.clientWidth})`,
      ).toBeLessThanOrEqual(btn.clientWidth + 1);
      expect(
        btn.contentLeft,
        `Button "${btn.text}" content leaves left border (${btn.contentLeft} < ${btn.left})`,
      ).toBeGreaterThanOrEqual(btn.left - 1);
      expect(
        btn.contentRight,
        `Button "${btn.text}" content leaves right border (${btn.contentRight} > ${btn.right})`,
      ).toBeLessThanOrEqual(btn.right + 1);
      expect(btn.right).toBeLessThanOrEqual(check.containerRight + 1);
    }
    if (check.containerWidth < 384) {
      const [first, second] = check.buttons;
      if (first && second) {
        expect(
          second.top,
          `Buttons should stack vertically inside ${check.containerWidth}px container`,
        ).toBeGreaterThanOrEqual(first.bottom - 1);
      }
    }
  });

  test("T-5: console station card microphone names get at least 60% of the row or their own line on phones", async ({
    browser,
  }, testInfo) => {
    test.skip(!onPhone(testInfo.project.name), "phone console card layout check");
    const baseMic = silentStation.report.microphones?.[0] ?? recorded.microphones.items[0];
    if (!baseMic) throw new Error("recorded fixtures hold no microphone");
    const longSilentStation = {
      ...silentStation,
      report: {
        ...silentStation.report,
        microphones: [
          ...(silentStation.report.microphones ?? []),
          {
            ...baseMic,
            id: "mic-long-failed",
            name: "UltraMic384K_EVO 16bit r0",
            recording: {
              state: "failed" as const,
              last_segment_at: silentStation.silent_since ?? silentStation.last_report_at,
              failure_reason: "device_busy",
            },
          },
        ],
      },
    };
    const stationsWithLongStatus = {
      ...fleet,
      "/stations": { items: [healthy, longSilentStation], next_cursor: null },
    };

    const violations: string[] = [];
    const viewports = [
      ...PHONE_WIDTHS.map((width) => ({ width, height: 844 })),
      { width: 600, height: 360 },
      { width: 667, height: 375 },
      { width: 740, height: 360 },
      { width: 768, height: 1024 },
      { width: 844, height: 390 },
      { width: 915, height: 412 },
      { width: 1024, height: 768 },
    ];

    for (const locale of ["de-DE", "en-US"] as const) {
      const context = await browser.newContext({
        viewport: { width: 360, height: 844 },
        hasTouch: true,
        isMobile: true,
        locale,
        timezoneId: "Europe/Berlin",
        baseURL: testInfo.project.use.baseURL,
      });
      const page = await context.newPage();
      try {
        await playBack(page, stationsWithLongStatus);
        await page.goto("/stations");
        await expect(page.getByTestId("fleet-station")).toHaveCount(2);

        for (const vp of viewports) {
          await page.setViewportSize(vp);
          await settleLayout(page);

          const rows = await page.evaluate(() => {
            const items = [
              ...document.querySelectorAll<HTMLLIElement>(
                '[data-testid="fleet-station-microphones"] li',
              ),
            ];
            return items.map((li) => {
              const rowRect = li.getBoundingClientRect();
              const nameEl = li.querySelector<HTMLElement>(".truncate");
              const statusEl = li.lastElementChild as HTMLElement | null;
              if (!nameEl || !statusEl) return null;
              const nameRect = nameEl.getBoundingClientRect();
              const statusRect = statusEl.getBoundingClientRect();
              const wrapped = statusRect.top >= nameRect.bottom - 1;
              const gapPx = Number.parseFloat(getComputedStyle(li).columnGap) || 0;
              const roomW = wrapped
                ? rowRect.width - (nameRect.left - rowRect.left)
                : Math.max(0, statusRect.left - nameRect.left - gapPx);
              const share = rowRect.width > 0 ? roomW / rowRect.width : 0;
              const truncated = nameEl.scrollWidth > nameEl.clientWidth + 1;
              return {
                name: (nameEl.textContent ?? "").trim(),
                rowW: Math.round(rowRect.width),
                roomW: Math.round(roomW),
                share: Math.round(share * 1000) / 10,
                wrapped,
                truncated,
              };
            });
          });

          expect(rows.length).toBeGreaterThanOrEqual(4);
          for (const row of rows) {
            if (!row) continue;
            // Readable means either status wrapped onto its own line below (so name has the full row)
            // or the name text itself keeps >= 60% of the row width without being crushed.
            if (!row.wrapped && row.share < 60) {
              violations.push(
                `${locale} @ ${vp.width}x${vp.height} "${row.name}": ${row.roomW}/${row.rowW}px (${row.share}% < 60%, truncated=${row.truncated})`,
              );
            }
          }
        }
      } finally {
        await context.close();
      }
    }

    expect(violations, `Crushed microphone names:\n${violations.join("\n")}`).toEqual([]);
  });

  test("T-5: failed microphone without last_segment_at keeps >= 60% name text room at 360 px", async ({
    browser,
  }, testInfo) => {
    test.skip(!onPhone(testInfo.project.name), "phone console card medium-status check");
    // Use en-US so "Recording failed" (~105 px) tests the borderline wrap threshold on 360 px.
    const context = await browser.newContext({
      viewport: { width: 360, height: 844 },
      hasTouch: true,
      isMobile: true,
      locale: "en-US",
      timezoneId: "Europe/Berlin",
      baseURL: testInfo.project.use.baseURL,
    });
    const page = await context.newPage();
    try {
      const baseMic = healthy.report.microphones?.[0] ?? recorded.microphones.items[0];
      if (!baseMic) throw new Error("recorded fixtures hold no microphone");
      const failedMic = {
        ...baseMic,
        name: "UltraMic384K_EVO 16bit r0",
        recording: {
          state: "failed" as const,
          last_segment_at: null,
          failure_reason: "device_busy",
        },
      };
      const stationWithFailed = {
        ...healthy,
        report: { ...healthy.report, microphones: [failedMic] },
      };
      await playBack(page, {
        ...fleet,
        "/stations": { items: [stationWithFailed, silentStation], next_cursor: null },
      });
      await page.goto("/stations");
      await expect(page.getByTestId("fleet-station")).toHaveCount(2);
      await settleLayout(page);

      const row = await page.evaluate(() => {
        const items = [
          ...document.querySelectorAll<HTMLLIElement>(
            '[data-testid="fleet-station-microphones"] li',
          ),
        ];
        const li = items.find((item) => item.textContent?.includes("UltraMic384K_EVO"));
        if (!li) return null;
        const rowRect = li.getBoundingClientRect();
        const nameEl = li.querySelector<HTMLElement>(".truncate");
        const statusEl = li.lastElementChild as HTMLElement | null;
        if (!nameEl || !statusEl) return null;
        const nameRect = nameEl.getBoundingClientRect();
        const statusRect = statusEl.getBoundingClientRect();
        const wrapped = statusRect.top >= nameRect.bottom - 1;
        const share = rowRect.width > 0 ? nameRect.width / rowRect.width : 0;
        return {
          rowW: Math.round(rowRect.width),
          nameW: Math.round(nameRect.width),
          share: Math.round(share * 100),
          wrapped,
          status: (statusEl.textContent ?? "").trim(),
        };
      });

      expect(row).not.toBeNull();
      if (!row) return;
      expect(
        row.wrapped || row.share >= 60,
        `Name "${row.nameW}/${row.rowW}px" (${row.share}%) beside "${row.status}" must wrap or keep >= 60%`,
      ).toBe(true);
    } finally {
      await context.close();
    }
  });

  test("T-6a: species sort select fits its chosen label without clipping", async ({ page }) => {
    await playBack(page, reported);
    await page.goto("/discover/species?range=season");
    await expect(page.getByTestId("species-grid")).toBeVisible();
    await settleLayout(page);

    const check = await page.evaluate(() => {
      const select = document.querySelector<HTMLSelectElement>('[data-testid="species-order"]');
      if (!select) return null;
      const option = select.selectedOptions[0];
      const text = (option?.textContent ?? "").trim();
      const style = getComputedStyle(select);
      const canvas = document.createElement("canvas");
      const ctx = canvas.getContext("2d");
      if (!ctx) return null;
      ctx.font = `${style.fontStyle} ${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
      const textWidth = ctx.measureText(text).width;
      const padLeft = Number.parseFloat(style.paddingLeft) || 0;
      const padRight = Number.parseFloat(style.paddingRight) || 0;
      // Reserve 24 px for the native select dropdown indicator.
      const neededWidth = Math.ceil(textWidth + padLeft + padRight + 24);
      return {
        text,
        clientWidth: select.clientWidth,
        neededWidth,
      };
    });

    expect(check).not.toBeNull();
    if (!check) return;
    expect(
      check.clientWidth,
      `Species sort select clips "${check.text}" (${check.clientWidth}px < ${check.neededWidth}px)`,
    ).toBeGreaterThanOrEqual(check.neededWidth);
  });

  test("T-6b: diagnostics wraps long service messages instead of truncating them", async ({
    page,
  }) => {
    await playBack(page, {
      ...reported,
      "/station": STATION_WITH_META,
      "/alerts": ACTIVE_ALERTS,
    });
    await page.route("**/api/v1/logs/stream*", () => undefined);
    await page.goto("/station/diagnostics");
    await expect(page.getByTestId("services")).toBeVisible();
    await settleLayout(page);

    const diag = await page.evaluate(() => {
      const services = document.querySelector('[data-testid="services"]');
      if (!services) return { checked: 0, issues: ["services list missing"] };
      const messages = [...services.querySelectorAll<HTMLElement>(".text-muted-foreground")];
      const issues: string[] = [];
      let checked = 0;
      for (const el of messages) {
        const text = (el.textContent ?? "").trim();
        if (text.length < 30) continue;
        checked += 1;
        const style = getComputedStyle(el);
        if (style.textOverflow === "ellipsis" || el.scrollWidth > el.clientWidth + 1) {
          issues.push(
            `"${text.slice(0, 50)}…" (scroll=${el.scrollWidth}, client=${el.clientWidth}, overflow=${style.textOverflow})`,
          );
        }
      }
      return { checked, issues };
    });

    expect(
      diag.checked,
      "Fixture must render at least one >= 30-char service message",
    ).toBeGreaterThan(0);
    expect(diag.issues, `Truncated diagnostics messages:\n${diag.issues.join("\n")}`).toEqual([]);
  });

  test("T-6c: station tab bar cues horizontal scrolling and reveals the active tab on phones", async ({
    page,
  }, testInfo) => {
    test.skip(!onPhone(testInfo.project.name), "phone station tab bar scroll check");
    await playBack(page, {
      ...reported,
      "/station": STATION_WITH_META,
      "/microphones": MICS_WITH_CAPTURE,
      "/modules": { items: [], next_cursor: null },
    });
    await page.goto("/station");
    await expect(page.getByTestId("microphone-card")).toHaveCount(2);
    await settleLayout(page);

    const firstTabState = await page.evaluate(() => {
      const nav = document.querySelector<HTMLElement>("main nav[aria-label]");
      if (!nav) return null;
      const cue = nav.parentElement?.querySelector('[data-scroll-cue="visible"]') ?? null;
      return {
        scrollWidth: nav.scrollWidth,
        clientWidth: nav.clientWidth,
        hasCue: cue !== null,
      };
    });

    expect(firstTabState).not.toBeNull();
    if (!firstTabState) return;
    expect(firstTabState.scrollWidth).toBeGreaterThan(firstTabState.clientWidth);
    expect(firstTabState.hasCue, "Station tab bar should display a visible scroll cue").toBe(true);

    // Navigate to the last tab (Modules) and ensure it is scrolled completely into view.
    await page.goto("/station/modules");
    await expect(page.getByTestId("modules-none")).toBeVisible();
    await settleLayout(page);

    const lastTabState = await page.evaluate(() => {
      const nav = document.querySelector<HTMLElement>("main nav[aria-label]");
      const active = nav?.querySelector<HTMLElement>('[aria-current="page"]');
      if (!nav || !active) return null;
      const navRect = nav.getBoundingClientRect();
      const tabRect = active.getBoundingClientRect();
      const cue = nav.parentElement?.querySelector('[data-scroll-cue="visible"]') ?? null;
      return {
        navLeft: Math.round(navRect.left),
        navRight: Math.round(navRect.right),
        tabLeft: Math.round(tabRect.left),
        tabRight: Math.round(tabRect.right),
        hasCue: cue !== null,
      };
    });

    expect(lastTabState).not.toBeNull();
    if (!lastTabState) return;
    expect(lastTabState.tabLeft).toBeGreaterThanOrEqual(lastTabState.navLeft - 1);
    expect(lastTabState.tabRight).toBeLessThanOrEqual(lastTabState.navRight + 1);
    expect(lastTabState.hasCue).toBe(true);
  });

  test("T-6d: storage card keeps each threshold label and its value on one line", async ({
    page,
  }, testInfo) => {
    test.skip(!onPhone(testInfo.project.name), "phone storage threshold wrap check");
    await playBack(page, { ...reported, "/station": STATION_WITH_META });
    await page.goto("/station/storage");
    await expect(page.getByTestId("storage-usage")).toBeVisible();

    const broken: string[] = [];
    for (const width of PHONE_WIDTHS) {
      await page.setViewportSize({ width, height: 844 });
      await settleLayout(page);

      const res = await checkStorageThresholds(page);
      expect(
        res.checked,
        `@ ${width}px must match all 3 storage threshold label/value pairs`,
      ).toBeGreaterThanOrEqual(3);
      for (const s of res.issues) {
        broken.push(`@ ${width}px: ${s}`);
      }
    }

    expect(broken, `Storage threshold label/value split:\n${broken.join("\n")}`).toEqual([]);
  });
});

test.describe("phone layout invariants (en dark)", () => {
  test.use({ locale: "en-US", colorScheme: "dark" });

  test("T-1..T-6 hold in English dark mode on changed views", async ({ page }, testInfo) => {
    test.setTimeout(60_000);
    const phone = onPhone(testInfo.project.name);
    const touchViolations: string[] = [];

    // T-2, T-3 & T-4 on /timeline
    await playBack(page, {
      ...reported,
      "/stats/recordings/coverage": recorded.coverage.today,
    });
    await page.goto("/timeline");
    await expect(page.getByTestId("coverage-grid")).toBeVisible();
    await settleLayout(page);

    const darkSurface = await page.evaluate(() => {
      const sampleLuminance = (color: string): number => {
        const canvas = document.createElement("canvas");
        canvas.width = 1;
        canvas.height = 1;
        const ctx = canvas.getContext("2d");
        if (!ctx) return 1;
        ctx.fillStyle = color;
        ctx.fillRect(0, 0, 1, 1);
        const [r = 255, g = 255, b = 255] = ctx.getImageData(0, 0, 1, 1).data;
        return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255;
      };
      const bodyBg = getComputedStyle(document.body).backgroundColor;
      const card = document
        .querySelector<HTMLElement>('[data-testid="coverage-grid"]')
        ?.closest("section");
      const cardBg = card ? getComputedStyle(card).backgroundColor : bodyBg;
      return {
        bodyBg,
        cardBg,
        bodyLum: sampleLuminance(bodyBg),
        cardLum: sampleLuminance(cardBg),
      };
    });
    expect(
      darkSurface.bodyLum,
      `Expected dark computed body surface (${darkSurface.bodyBg})`,
    ).toBeLessThan(0.25);
    expect(
      darkSurface.cardLum,
      `Expected dark computed card surface (${darkSurface.cardBg})`,
    ).toBeLessThan(0.3);

    if (phone) {
      const cov = await page.evaluate(() => {
        const grid = document.querySelector<HTMLElement>('[data-testid="coverage-grid"]');
        const scroller = grid?.parentElement;
        const row = grid?.querySelector('[data-testid="coverage-row"]');
        const buttons = [...(row?.querySelectorAll("button") ?? [])];
        if (!grid || !scroller || buttons.length === 0) return null;
        const scrollerRect = scroller.getBoundingClientRect();
        // Clock is 2026-12-05T18:50:00Z = 19:50 Europe/Berlin -> hour index 19 (19:00-20:00).
        const currentCell = buttons[19]?.getBoundingClientRect() ?? null;
        const currentInView =
          currentCell !== null &&
          currentCell.left >= scrollerRect.left - 1 &&
          currentCell.right <= scrollerRect.right + 1;
        const hasCutCell = buttons.some((b) => {
          const r = b.getBoundingClientRect();
          return (
            (r.left < scrollerRect.left - 1 && r.right > scrollerRect.left + 1) ||
            (r.left < scrollerRect.right - 1 && r.right > scrollerRect.right + 1)
          );
        });
        const hasFadeCue =
          scroller.parentElement?.querySelector('[data-scroll-cue="visible"]') !== null;
        const headingRect = row?.querySelector("p")?.getBoundingClientRect() ?? null;
        const headingUnclipped =
          headingRect !== null &&
          headingRect.left >= scrollerRect.left - 1 &&
          headingRect.right <= scrollerRect.right + 1;
        return {
          minWidth: Math.min(...buttons.map((b) => b.getBoundingClientRect().width)),
          minHeight: Math.min(...buttons.map((b) => b.getBoundingClientRect().height)),
          scrolls: scroller.scrollWidth > scroller.clientWidth,
          scrollLeft: scroller.scrollLeft,
          currentInView,
          hasCutCell,
          hasFadeCue,
          headingUnclipped,
        };
      });
      expect(cov).not.toBeNull();
      if (cov) {
        expect(cov.minWidth).toBeGreaterThanOrEqual(28);
        expect(cov.minHeight).toBeGreaterThanOrEqual(MIN_HIT_PX);
        expect(cov.scrolls).toBe(true);
        expect(cov.scrollLeft).toBeGreaterThan(0);
        expect(cov.currentInView).toBe(true);
        expect(cov.hasCutCell || cov.hasFadeCue).toBe(true);
        expect(cov.headingUnclipped).toBe(true);
      }

      for (const hit of await auditTouchTargets(page)) {
        touchViolations.push(`/timeline @ 412px: ${hit}`);
      }
    }

    await page.getByTestId("timeline-recordings").getByRole("button").first().click();
    await expect(page.getByTestId("recording-details")).toBeVisible();
    await settleLayout(page);
    const det = await page.evaluate(() => {
      const details = document.querySelector<HTMLElement>('[data-testid="recording-details"]');
      const buttons = [...(details?.querySelectorAll<HTMLElement>('[data-slot="button"]') ?? [])];
      return {
        containerW: details ? Math.round(details.getBoundingClientRect().width) : 0,
        tops: buttons.map((b) => Math.round(b.getBoundingClientRect().top)),
        bottoms: buttons.map((b) => Math.round(b.getBoundingClientRect().bottom)),
        overflowing: buttons.filter((b) => b.scrollWidth > b.clientWidth + 1).length,
      };
    });
    expect(det.overflowing).toBe(0);
    if (det.containerW < 384 && det.tops.length >= 2) {
      expect(det.tops[1]).toBeGreaterThanOrEqual((det.bottoms[0] ?? 0) - 1);
    }

    // T-2 on /discover (includes the short English "All" tab in DiscoverHead) & T-6a on /discover/species
    await page.unrouteAll({ behavior: "ignoreErrors" });
    await playBack(page, reported);
    if (phone) {
      await page.setViewportSize({ width: 360, height: 844 });
      await page.goto("/discover?range=season");
      await expect(page.getByTestId("discover-export")).toBeVisible();
      await settleLayout(page);
      for (const hit of await auditTouchTargets(page)) {
        touchViolations.push(`/discover?range=season @ 360px: ${hit}`);
      }
      await page.setViewportSize({ width: 412, height: 915 });
      await settleLayout(page);
      for (const hit of await auditTouchTargets(page)) {
        touchViolations.push(`/discover?range=season @ 412px: ${hit}`);
      }
    }

    await page.goto("/discover/species?range=season");
    await expect(page.getByTestId("species-grid")).toBeVisible();
    await settleLayout(page);
    const selectOk = await page.evaluate(() => {
      const select = document.querySelector<HTMLSelectElement>('[data-testid="species-order"]');
      if (!select) return false;
      const text = (select.selectedOptions[0]?.textContent ?? "").trim();
      const style = getComputedStyle(select);
      const ctx = document.createElement("canvas").getContext("2d");
      if (!ctx) return false;
      ctx.font = `${style.fontStyle} ${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
      const needed =
        ctx.measureText(text).width +
        (Number.parseFloat(style.paddingLeft) || 0) +
        (Number.parseFloat(style.paddingRight) || 0) +
        24;
      return select.clientWidth >= needed;
    });
    expect(selectOk).toBe(true);

    // T-1, T-2, T-6b, T-6c, T-6d on /station, /station/modules, /station/diagnostics, /station/storage
    await page.unrouteAll({ behavior: "ignoreErrors" });
    await playBack(page, {
      ...reported,
      "/info": { ...recorded.info, writes_enabled: true },
      "/station": STATION_WITH_META,
      "/microphones": MICS_WITH_CAPTURE,
      "/alerts": ACTIVE_ALERTS,
      "/modules": { items: [], next_cursor: null },
    });
    await page.route("**/api/v1/logs/stream*", () => undefined);

    if (phone) {
      await page.setViewportSize({ width: 360, height: 844 });
      await page.goto("/station");
      await expect(page.getByTestId("microphone-card")).toHaveCount(2);
      await settleLayout(page);
      const ov = await page.evaluate(() => {
        const main = document.querySelector("main");
        return {
          docOver: document.documentElement.scrollWidth - document.documentElement.clientWidth,
          mainOver: main ? main.scrollWidth - main.clientWidth : 0,
        };
      });
      expect(ov).toEqual({ docOver: 0, mainOver: 0 });
      for (const hit of await auditTouchTargets(page)) {
        touchViolations.push(`/station @ 360px: ${hit}`);
      }

      // T-6c: station tab bar cues horizontal scrolling and reveals active last tab in English.
      const firstTabState = await page.evaluate(() => {
        const nav = document.querySelector<HTMLElement>("main nav[aria-label]");
        if (!nav) return null;
        const cue = nav.parentElement?.querySelector('[data-scroll-cue="visible"]') ?? null;
        return {
          scrollWidth: nav.scrollWidth,
          clientWidth: nav.clientWidth,
          hasCue: cue !== null,
        };
      });
      expect(firstTabState).not.toBeNull();
      if (firstTabState) {
        expect(firstTabState.scrollWidth).toBeGreaterThan(firstTabState.clientWidth);
        expect(firstTabState.hasCue).toBe(true);
      }

      await page.goto("/station/modules");
      await expect(page.getByTestId("modules-none")).toBeVisible();
      await settleLayout(page);
      const lastTabState = await page.evaluate(() => {
        const nav = document.querySelector<HTMLElement>("main nav[aria-label]");
        const active = nav?.querySelector<HTMLElement>('[aria-current="page"]');
        if (!nav || !active) return null;
        const navRect = nav.getBoundingClientRect();
        const tabRect = active.getBoundingClientRect();
        const cue = nav.parentElement?.querySelector('[data-scroll-cue="visible"]') ?? null;
        return {
          navLeft: Math.round(navRect.left),
          navRight: Math.round(navRect.right),
          tabLeft: Math.round(tabRect.left),
          tabRight: Math.round(tabRect.right),
          hasCue: cue !== null,
        };
      });
      expect(lastTabState).not.toBeNull();
      if (lastTabState) {
        expect(lastTabState.tabLeft).toBeGreaterThanOrEqual(lastTabState.navLeft - 1);
        expect(lastTabState.tabRight).toBeLessThanOrEqual(lastTabState.navRight + 1);
        expect(lastTabState.hasCue).toBe(true);
      }
      for (const hit of await auditTouchTargets(page)) {
        touchViolations.push(`/station/modules @ 360px: ${hit}`);
      }
    }

    await page.goto("/station/diagnostics");
    await expect(page.getByTestId("services")).toBeVisible();
    await settleLayout(page);
    const diag = await page.evaluate(() => {
      const services = document.querySelector('[data-testid="services"]');
      const msgs = [...(services?.querySelectorAll<HTMLElement>(".text-muted-foreground") ?? [])];
      let checked = 0;
      let clipped = 0;
      for (const el of msgs) {
        if ((el.textContent ?? "").trim().length < 30) continue;
        checked += 1;
        if (
          getComputedStyle(el).textOverflow === "ellipsis" ||
          el.scrollWidth > el.clientWidth + 1
        ) {
          clipped += 1;
        }
      }
      return { checked, clipped };
    });
    expect(diag.checked).toBeGreaterThan(0);
    expect(diag.clipped).toBe(0);
    if (phone) {
      for (const hit of await auditTouchTargets(page)) {
        touchViolations.push(`/station/diagnostics @ 360px: ${hit}`);
      }

      // T-6d & T-2 on /station/storage across phone widths
      await page.goto("/station/storage");
      await expect(page.getByTestId("storage-usage")).toBeVisible();
      for (const width of PHONE_WIDTHS) {
        await page.setViewportSize({ width, height: 844 });
        await settleLayout(page);
        const res = await checkStorageThresholds(page);
        expect(res.checked).toBeGreaterThanOrEqual(3);
        expect(res.issues, `Storage threshold split @ ${width}px (en)`).toEqual([]);
      }
      for (const hit of await auditTouchTargets(page)) {
        touchViolations.push(`/station/storage @ 412px: ${hit}`);
      }

      // T-2 on /settings in English dark mode
      await page.setViewportSize({ width: 360, height: 844 });
      await page.goto("/settings");
      await expect(page.getByTestId("station-form")).toBeVisible();
      await expect(page.getByTestId("settings-edit-storage")).toBeVisible();
      await settleLayout(page);
      for (const hit of await auditTouchTargets(page)) {
        touchViolations.push(`/settings @ 360px: ${hit}`);
      }
    }

    // T-2 & T-5 on /stations (phone)
    if (phone) {
      await page.unrouteAll({ behavior: "ignoreErrors" });
      await playBack(page, fleet);
      await page.setViewportSize({ width: 360, height: 844 });
      await page.goto("/stations");
      await expect(page.getByTestId("fleet-station")).toHaveCount(2);
      await settleLayout(page);
      const t5 = await page.evaluate(() => {
        const items = [
          ...document.querySelectorAll<HTMLLIElement>(
            '[data-testid="fleet-station-microphones"] li',
          ),
        ];
        let checked = 0;
        let crushed = 0;
        for (const li of items) {
          const rowRect = li.getBoundingClientRect();
          const nameEl = li.querySelector<HTMLElement>(".truncate");
          const statusEl = li.lastElementChild as HTMLElement | null;
          if (!nameEl || !statusEl) continue;
          checked += 1;
          const nameRect = nameEl.getBoundingClientRect();
          const statusRect = statusEl.getBoundingClientRect();
          const wrapped = statusRect.top >= nameRect.bottom - 1;
          const gapPx = Number.parseFloat(getComputedStyle(li).columnGap) || 0;
          const roomW = wrapped
            ? rowRect.width - (nameRect.left - rowRect.left)
            : Math.max(0, statusRect.left - nameRect.left - gapPx);
          const share = rowRect.width > 0 ? roomW / rowRect.width : 0;
          if (!wrapped && share < 0.6) crushed += 1;
        }
        return { checked, crushed };
      });
      expect(t5.checked).toBeGreaterThan(0);
      expect(t5.crushed).toBe(0);
      for (const hit of await auditTouchTargets(page)) {
        touchViolations.push(`/stations @ 360px: ${hit}`);
      }
    }

    expect(
      touchViolations,
      `English dark-mode touch-target violations:\n${touchViolations.join("\n")}`,
    ).toEqual([]);
  });

  test("T-1: no route overflows horizontally at 360 px in English dark mode", async ({
    page,
  }, testInfo) => {
    test.skip(!onPhone(testInfo.project.name), "phone viewport check");
    test.setTimeout(90_000);

    const violations: string[] = [];
    for (const route of ALL_ROUTES) {
      await page.unrouteAll({ behavior: "ignoreErrors" });
      await route.setup(page);
      await page.setViewportSize({ width: 360, height: 844 });
      await page.goto(route.url);
      await route.ready(page);
      await settleLayout(page);

      const report = await page.evaluate(() => {
        const doc = document.documentElement;
        const main = document.querySelector("main");
        return {
          docOverflow: doc.scrollWidth - doc.clientWidth,
          mainOverflow: main ? main.scrollWidth - main.clientWidth : 0,
        };
      });
      if (report.docOverflow > 0 || report.mainOverflow > 0) {
        violations.push(
          `${route.name} (${route.url}) @ 360px en dark: doc+${report.docOverflow}px, main+${report.mainOverflow}px`,
        );
      }
    }

    expect(
      violations,
      `English dark-mode horizontal overflow detected:\n${violations.join("\n")}`,
    ).toEqual([]);
  });
});
