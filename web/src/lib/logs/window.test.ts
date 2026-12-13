import { afterEach, describe, expect, it } from "vitest";
import { formatWindow } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  buildLogQuery,
  type CustomDraft,
  customPeriodError,
  describeLogFilters,
  describePeriod,
  formatWallMinute,
  hasActiveLogFilters,
  LOG_PERIOD_KEYS,
  logFieldEntries,
  parseCustomInputs,
  parseLogFilters,
  parsePeriod,
  parseWallMinute,
  periodErrorText,
  resolvePeriod,
  shouldShowLogEmpty,
  syncCustomDraft,
  wallMinuteOf,
  withLogFilters,
  withPeriod,
  zonedMinute,
} from "./window.ts";

describe("minute-precision wall time and period helpers", () => {
  const originalLocale = i18n.locale;

  afterEach(() => {
    i18n.locale = originalLocale;
  });

  it("parses and formats valid wall-clock minutes and rejects impossible calendar dates", () => {
    expect(parseWallMinute("2026-12-05T18:45")).toEqual({
      year: 2026,
      month: 12,
      day: 5,
      hour: 18,
      minute: 45,
    });
    expect(parseWallMinute("2026-12-05T18:45:30")).toEqual({
      year: 2026,
      month: 12,
      day: 5,
      hour: 18,
      minute: 45,
    });
    expect(formatWallMinute({ year: 2026, month: 5, day: 6, hour: 7, minute: 9 })).toBe(
      "2026-05-06T07:09",
    );
    expect(parseWallMinute("2026-02-30T10:00")).toBeNull();
    expect(parseWallMinute("2026-12-05T24:00")).toBeNull();
    expect(parseWallMinute("not-a-date")).toBeNull();
  });

  it("converts wall-clock minutes in a station time zone to UTC instants and back", () => {
    // Europe/Berlin in December is UTC+1.
    const instant = zonedMinute(
      { year: 2026, month: 12, day: 5, hour: 19, minute: 30 },
      "Europe/Berlin",
    );
    expect(instant.toISOString()).toBe("2026-12-05T18:30:00.000Z");
    expect(wallMinuteOf(instant, "Europe/Berlin")).toEqual({
      year: 2026,
      month: 12,
      day: 5,
      hour: 19,
      minute: 30,
    });
  });

  it("resolves 1h, 24h and custom periods into UTC ISO bounds", () => {
    const now = new Date("2026-12-05T18:50:00Z");
    expect(resolvePeriod({ kind: "none" }, now, "UTC")).toEqual({});

    const oneHour = resolvePeriod({ kind: "preset", preset: "1h" }, now, "Europe/Berlin");
    expect(oneHour.from).toBe("2026-12-05T17:50:00.000Z");
    expect(oneHour.to).toBe("2026-12-05T18:50:00.000Z");

    const oneDay = resolvePeriod({ kind: "preset", preset: "24h" }, now, "Europe/Berlin");
    expect(oneDay.from).toBe("2026-12-04T18:50:00.000Z");
    expect(oneDay.to).toBe("2026-12-05T18:50:00.000Z");

    const custom = resolvePeriod(
      {
        kind: "custom",
        from: { year: 2026, month: 12, day: 5, hour: 17, minute: 15 },
        to: { year: 2026, month: 12, day: 5, hour: 18, minute: 45 },
      },
      now,
      "Europe/Berlin",
    );
    expect(custom.from).toBe("2026-12-05T16:15:00.000Z");
    expect(custom.to).toBe("2026-12-05T17:45:00.000Z");
  });

  it("validates free custom bounds and rejects empty or inverted ranges", () => {
    expect(parseCustomInputs("", "")).toEqual({ ok: false, reason: "invalid" });
    expect(parseCustomInputs("2026-12-05T18:00", "2026-12-05T17:00")).toEqual({
      ok: false,
      reason: "invalid",
    });
    expect(parseCustomInputs("2026-12-05T18:00", "2026-12-05T18:00")).toEqual({
      ok: false,
      reason: "invalid",
    });
    expect(parseCustomInputs("bad", "")).toEqual({ ok: false, reason: "invalid" });

    expect(parseCustomInputs("2026-12-05T17:00", "")).toEqual({
      ok: true,
      choice: {
        kind: "custom",
        from: { year: 2026, month: 12, day: 5, hour: 17, minute: 0 },
        to: null,
      },
    });
    expect(parseCustomInputs("", "2026-12-05T18:00")).toEqual({
      ok: true,
      choice: {
        kind: "custom",
        from: null,
        to: { year: 2026, month: 12, day: 5, hour: 18, minute: 0 },
      },
    });
    expect(parseCustomInputs("2026-12-05T17:00", "2026-12-05T18:00")).toEqual({
      ok: true,
      choice: {
        kind: "custom",
        from: { year: 2026, month: 12, day: 5, hour: 17, minute: 0 },
        to: { year: 2026, month: 12, day: 5, hour: 18, minute: 0 },
      },
    });
  });

  it("round-trips period choices through URL params without disturbing other params", () => {
    const base = new URLSearchParams("range=7d");
    const with1h = withPeriod(base, { kind: "preset", preset: "1h" }, LOG_PERIOD_KEYS);
    expect(with1h.toString()).toBe("range=7d&log_window=1h");
    expect(parsePeriod(with1h, LOG_PERIOD_KEYS)).toEqual({ kind: "preset", preset: "1h" });

    const withCustom = withPeriod(
      with1h,
      {
        kind: "custom",
        from: { year: 2026, month: 12, day: 5, hour: 17, minute: 0 },
        to: { year: 2026, month: 12, day: 5, hour: 18, minute: 30 },
      },
      LOG_PERIOD_KEYS,
    );
    expect(withCustom.get("log_window")).toBeNull();
    expect(withCustom.get("log_from")).toBe("2026-12-05T17:00");
    expect(withCustom.get("log_to")).toBe("2026-12-05T18:30");
    expect(withCustom.get("range")).toBe("7d");
    expect(parsePeriod(withCustom, LOG_PERIOD_KEYS)).toEqual({
      kind: "custom",
      from: { year: 2026, month: 12, day: 5, hour: 17, minute: 0 },
      to: { year: 2026, month: 12, day: 5, hour: 18, minute: 30 },
    });

    // Inverted custom params in a hand-edited URL fall back cleanly.
    expect(
      parsePeriod(
        new URLSearchParams("log_from=2026-12-05T18:00&log_to=2026-12-05T17:00"),
        LOG_PERIOD_KEYS,
      ),
    ).toEqual({ kind: "none" });
  });

  it("builds combined log queries and names every active filter in English and German", () => {
    const now = new Date("2026-12-05T18:50:00Z");
    const params = withLogFilters(new URLSearchParams("range=7d"), {
      service: "birdnet",
      level: "warning",
      search: "timeout",
      period: { kind: "preset", preset: "1h" },
    });
    expect(params.get("range")).toBe("7d");
    const parsed = parseLogFilters(params);
    expect(parsed).toEqual({
      service: "birdnet",
      level: "warning",
      search: "timeout",
      period: { kind: "preset", preset: "1h" },
    });
    expect(hasActiveLogFilters(parsed)).toBe(true);

    const { query, resolved } = buildLogQuery(parsed, now, "Europe/Berlin");
    expect(query).toEqual({
      component_id: ["birdnet"],
      min_level: "warning",
      q: "timeout",
      from: "2026-12-05T17:50:00.000Z",
      to: "2026-12-05T18:50:00.000Z",
    });

    i18n.locale = "en";
    const enBounds = formatWindow(
      resolved.fromDate as Date,
      resolved.toDate as Date,
      "en",
      "Europe/Berlin",
    );
    expect(describePeriod({ kind: "preset", preset: "1h" }, resolved, "en", "Europe/Berlin")).toBe(
      `Last hour (${enBounds})`,
    );
    expect(
      describeLogFilters(
        parsed,
        resolved,
        { serviceLabel: () => "BirdNET", levelLabel: () => "Warning" },
        "en",
        "Europe/Berlin",
      ),
    ).toEqual([
      "Service: BirdNET",
      "Lowest level: Warning",
      'Search: "timeout"',
      `Window: Last hour (${enBounds})`,
    ]);

    i18n.locale = "de";
    const deBounds = formatWindow(
      resolved.fromDate as Date,
      resolved.toDate as Date,
      "de",
      "Europe/Berlin",
    );
    expect(describePeriod({ kind: "preset", preset: "1h" }, resolved, "de", "Europe/Berlin")).toBe(
      `Letzte Stunde (${deBounds})`,
    );
    expect(
      describeLogFilters(
        parsed,
        resolved,
        { serviceLabel: () => "BirdNET", levelLabel: () => "Warnung" },
        "de",
        "Europe/Berlin",
      ),
    ).toEqual([
      "Dienst: BirdNET",
      "Ab Stufe: Warnung",
      "Suche: „timeout“",
      `Zeitraum: Letzte Stunde (${deBounds})`,
    ]);

    i18n.locale = "en";
    const dayResolved = resolvePeriod({ kind: "preset", preset: "24h" }, now, "Europe/Berlin");
    const dayBounds = formatWindow(
      dayResolved.fromDate as Date,
      dayResolved.toDate as Date,
      "en",
      "Europe/Berlin",
    );
    expect(
      describePeriod({ kind: "preset", preset: "24h" }, dayResolved, "en", "Europe/Berlin"),
    ).toBe(`Last 24 hours (${dayBounds})`);
    expect(describePeriod({ kind: "preset", preset: "1h" }, {}, "en", "Europe/Berlin")).toBe(
      "Last hour",
    );
    const openEnd = resolvePeriod(
      {
        kind: "custom",
        from: { year: 2026, month: 12, day: 5, hour: 17, minute: 0 },
        to: null,
      },
      now,
      "UTC",
    );
    expect(
      describePeriod(
        {
          kind: "custom",
          from: { year: 2026, month: 12, day: 5, hour: 17, minute: 0 },
          to: null,
        },
        openEnd,
        "en",
        "UTC",
      ),
    ).toContain("From ");
  });

  it("formats structured log fields as plain text without losing nested values", () => {
    expect(logFieldEntries(undefined)).toEqual([]);
    expect(logFieldEntries({})).toEqual([]);
    expect(
      logFieldEntries({
        container_name: "silvasonic-birdnet",
        raw: true,
        retries: 3,
        empty: null,
        exception: "Traceback:\nValueError: bad audio",
        small: { a: 1 },
        large: {
          first_field: "alpha",
          second_field: "beta",
          third_field: "gamma",
          fourth_field: "delta",
        },
      }),
    ).toEqual([
      { key: "container_name", value: "silvasonic-birdnet", multiline: false },
      { key: "raw", value: "true", multiline: false },
      { key: "retries", value: "3", multiline: false },
      { key: "empty", value: "null", multiline: false },
      { key: "exception", value: "Traceback:\nValueError: bad audio", multiline: true },
      { key: "small", value: '{"a":1}', multiline: false },
      {
        key: "large",
        value: JSON.stringify(
          {
            first_field: "alpha",
            second_field: "beta",
            third_field: "gamma",
            fourth_field: "delta",
          },
          null,
          2,
        ),
        multiline: true,
      },
    ]);
  });

  it("preserves unsaved custom draft edits when another filter changes, and syncs when the URL period changes", () => {
    const initial: CustomDraft = { from: "", to: "", invalid: false, syncedKey: "" };
    const applied = parsePeriod(
      new URLSearchParams("log_from=2026-12-05T16:00&log_to=2026-12-05T19:00"),
      LOG_PERIOD_KEYS,
    );
    const synced = syncCustomDraft(initial, applied);
    expect(synced).toEqual({
      from: "2026-12-05T16:00",
      to: "2026-12-05T19:00",
      invalid: false,
      syncedKey: "custom:2026-12-05T16:00..2026-12-05T19:00",
    });

    // User edits the start bound and triggers another filter (URL gets log_service=birdnet,
    // producing a new PeriodChoice object with the exact same custom bounds).
    const editing: CustomDraft = { ...synced, from: "2026-12-05T15:30", invalid: true };
    const reparsedSamePeriod = parsePeriod(
      new URLSearchParams("log_service=birdnet&log_from=2026-12-05T16:00&log_to=2026-12-05T19:00"),
      LOG_PERIOD_KEYS,
    );
    const afterOtherFilter = syncCustomDraft(editing, reparsedSamePeriod);
    expect(afterOtherFilter).toBe(editing);
    expect(afterOtherFilter.from).toBe("2026-12-05T15:30");
    expect(afterOtherFilter.invalid).toBe(true);

    // Applying a new custom period (or navigating history to a different one) syncs the inputs.
    const nextPeriod = parsePeriod(
      new URLSearchParams("log_service=birdnet&log_from=2026-12-05T15:30&log_to=2026-12-05T19:00"),
      LOG_PERIOD_KEYS,
    );
    expect(syncCustomDraft(afterOtherFilter, nextPeriod)).toEqual({
      from: "2026-12-05T15:30",
      to: "2026-12-05T19:00",
      invalid: false,
      syncedKey: "custom:2026-12-05T15:30..2026-12-05T19:00",
    });

    // Switching to a preset and navigating back to a custom period syncs again.
    const onPreset = syncCustomDraft(synced, { kind: "preset", preset: "1h" });
    expect(onPreset.syncedKey).toBe("preset:1h");
    const backToCustom = syncCustomDraft(
      { ...onPreset, from: "2026-12-05T10:00" },
      reparsedSamePeriod,
    );
    expect(backToCustom.from).toBe("2026-12-05T16:00");
    expect(backToCustom.to).toBe("2026-12-05T19:00");
  });

  it("refuses custom windows whose bounds invert across a spring-forward clock change", () => {
    const now = new Date("2026-12-05T18:50:00Z");

    // Europe/Berlin springs forward 02:00 -> 03:00 on 2026-03-29:
    // 02:30 resolves to 01:30Z (03:30 CEST) while 03:00 resolves to 01:00Z (03:00 CEST).
    expect(parseCustomInputs("2026-03-29T02:30", "2026-03-29T03:00", "Europe/Berlin")).toEqual({
      ok: false,
      reason: "clock_change",
    });
    expect(parseCustomInputs("2026-03-29T02:00", "2026-03-29T03:00", "Europe/Berlin")).toEqual({
      ok: false,
      reason: "clock_change",
    });

    const urlPeriod = parsePeriod(
      new URLSearchParams("log_from=2026-03-29T02:30&log_to=2026-03-29T03:00"),
      LOG_PERIOD_KEYS,
    );
    expect(urlPeriod.kind).toBe("custom");
    expect(customPeriodError(urlPeriod, "Europe/Berlin")).toBe("clock_change");
    const resolved = resolvePeriod(urlPeriod, now, "Europe/Berlin");
    expect(resolved).toEqual({ invalid: "clock_change" });

    const { query, resolved: queryResolved } = buildLogQuery(
      parseLogFilters(new URLSearchParams("log_from=2026-03-29T02:30&log_to=2026-03-29T03:00")),
      now,
      "Europe/Berlin",
    );
    expect(query).toEqual({});
    expect(queryResolved).toEqual({ invalid: "clock_change" });

    i18n.locale = "en";
    expect(periodErrorText("clock_change", "Europe/Berlin")).toContain("Europe/Berlin");
    expect(periodErrorText("clock_change", "Europe/Berlin")).toContain("clock change");
    i18n.locale = "de";
    expect(periodErrorText("clock_change", "Europe/Berlin")).toContain("Europe/Berlin");
    expect(periodErrorText("clock_change", "Europe/Berlin")).toContain("Zeitumstellung");

    // Valid bounds outside the skipped hour still resolve normally.
    expect(parseCustomInputs("2026-03-29T03:00", "2026-03-29T04:00", "Europe/Berlin")).toEqual({
      ok: true,
      choice: {
        kind: "custom",
        from: { year: 2026, month: 3, day: 29, hour: 3, minute: 0 },
        to: { year: 2026, month: 3, day: 29, hour: 4, minute: 0 },
      },
    });
  });

  it("hides the empty-log notice before a read succeeds and while loading, waiting, errored or stopped", () => {
    expect(shouldShowLogEmpty(0, false, "connecting")).toBe(false);
    expect(shouldShowLogEmpty(0, false, "waiting")).toBe(false);
    expect(shouldShowLogEmpty(0, true, "waiting")).toBe(false);
    expect(shouldShowLogEmpty(0, false, "loading")).toBe(false);
    expect(shouldShowLogEmpty(0, false, "error")).toBe(false);
    expect(shouldShowLogEmpty(0, false, "stopped")).toBe(false);
    expect(shouldShowLogEmpty(0, true, "stopped")).toBe(false);
    expect(shouldShowLogEmpty(1, true, "live")).toBe(false);
    expect(shouldShowLogEmpty(0, true, "live")).toBe(true);
    expect(shouldShowLogEmpty(0, true, "window")).toBe(true);
    expect(shouldShowLogEmpty(0, true, "connecting")).toBe(true);
  });
});
