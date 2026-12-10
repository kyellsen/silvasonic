import { describe, expect, it } from "vitest";
import type { Problem } from "#lib/api/problem.ts";
import {
  deletionConfirmKind,
  draftOfSection,
  emptyDraftOfSection,
  enumOptionLabel,
  isDirtySection,
  isSettingsInvalid,
  issuesFromProblem,
  isWritableSection,
  patchOfSection,
  readOnlyRows,
  rebaseSectionDraft,
  repairPatchOfSection,
  SECTION_FIELDS,
  sectionIssueText,
} from "./section-form.ts";

const RECORDING = { auto_enrollment: true, max_microphones: 5 };

const STORAGE = {
  warning_percent: 70,
  critical_percent: 80,
  emergency_percent: 90,
  detection_max_age_days: null,
  cleanup_interval_s: 60,
  cleanup_batch_files: 50,
  index_interval_s: 2,
  detection_cleanup_batch_rows: 500,
  wal_checkpoint_interval_s: 300,
};

const SYNC = {
  poll_interval_s: 30,
  bandwidth_limit_bytes_per_s: 1_048_576,
  window: { start: "22:00", end: "06:00" },
  archive: {
    release_silent: [],
    analysis_wait_h: 24,
    budget_bytes: null,
    budget_start: null,
    budget_end: null,
  },
};

const BIRDNET = {
  min_confidence: 0.65,
  sensitivity: 1.0,
  overlap_s: 0,
  clip_padding_s: 3,
  model: "birdnet-2.4",
  thread_count: 1,
  processing_order: "oldest_first",
};

const BATS = {
  min_confidence: 0.5,
  clip_padding_s: 0.25,
  thread_count: 1,
  processing_order: "oldest_first",
  trigger_threshold_db: 16,
  trigger_min_frequency_hz: 9000,
};

function makeProblem(status: number, code: string, extra: Record<string, unknown> = {}): Problem {
  return { status, code, title: code, detail: null, request_id: null, extra };
}

describe("section-form", () => {
  it("recognises writable sections only", () => {
    expect(isWritableSection("recording")).toBe(true);
    expect(isWritableSection("storage")).toBe(true);
    expect(isWritableSection("sync")).toBe(true);
    expect(isWritableSection("birdnet")).toBe(true);
    expect(isWritableSection("bats")).toBe(true);
    expect(isWritableSection("weather")).toBe(false);
    expect(isWritableSection("notifications")).toBe(false);
  });

  it("diffs only changed fields for recording and birdnet", () => {
    const draft = draftOfSection("recording", RECORDING);
    expect(isDirtySection("recording", RECORDING, draft)).toBe(false);
    expect(patchOfSection("recording", RECORDING, draft)).toEqual({ kind: "change", body: {} });

    const edited = { ...draft, auto_enrollment: false };
    expect(isDirtySection("recording", RECORDING, edited)).toBe(true);
    expect(patchOfSection("recording", RECORDING, edited)).toEqual({
      kind: "change",
      body: { auto_enrollment: false },
    });

    const birdDraft = {
      ...draftOfSection("birdnet", BIRDNET),
      min_confidence: "0,75",
      overlap_s: "1.5",
    };
    expect(patchOfSection("birdnet", BIRDNET, birdDraft)).toEqual({
      kind: "change",
      body: { min_confidence: 0.75, overlap_s: 1.5 },
    });
  });

  it("validates storage thresholds bounds, strict order and detection_max_age_days", () => {
    const draft = draftOfSection("storage", STORAGE);
    expect(
      patchOfSection("storage", STORAGE, {
        ...draft,
        warning_percent: "85",
        critical_percent: "80",
      }),
    ).toEqual({
      kind: "invalid",
      issues: { thresholds: "threshold_order" },
    });

    expect(patchOfSection("storage", STORAGE, { ...draft, detection_max_age_days: "10" })).toEqual({
      kind: "invalid",
      issues: { detection_max_age_days: "out_of_range" },
    });

    // 0 keeps all detections and is explicitly allowed
    expect(patchOfSection("storage", STORAGE, { ...draft, detection_max_age_days: "0" })).toEqual({
      kind: "change",
      body: { detection_max_age_days: 0 },
    });

    expect(patchOfSection("storage", STORAGE, { ...draft, detection_max_age_days: "90" })).toEqual({
      kind: "change",
      body: { detection_max_age_days: 90 },
    });
  });

  it("validates sync window, nullable bandwidth, and archive budget dates", () => {
    const draft = draftOfSection("sync", SYNC);

    // Clearing both window ends sends window: null
    expect(
      patchOfSection("sync", SYNC, { ...draft, "window.start": "", "window.end": "" }),
    ).toEqual({
      kind: "change",
      body: { window: null },
    });

    // Half window is invalid
    expect(patchOfSection("sync", SYNC, { ...draft, "window.end": "" })).toEqual({
      kind: "invalid",
      issues: { window: "window_half" },
    });

    // Equal start and end is invalid
    expect(
      patchOfSection("sync", SYNC, { ...draft, "window.start": "22:00", "window.end": "22:00" }),
    ).toEqual({
      kind: "invalid",
      issues: { window: "window_equal" },
    });

    // Budget without dates is invalid
    expect(patchOfSection("sync", SYNC, { ...draft, "archive.budget_bytes": "500000000" })).toEqual(
      {
        kind: "invalid",
        issues: { budget: "budget_dates" },
      },
    );

    // End before start is invalid
    expect(
      patchOfSection("sync", SYNC, {
        ...draft,
        "archive.budget_bytes": "500000000",
        "archive.budget_start": "2026-12-31",
        "archive.budget_end": "2026-12-01",
      }),
    ).toEqual({
      kind: "invalid",
      issues: { budget: "budget_order" },
    });

    // Valid budget sends minimal nested archive patch
    expect(
      patchOfSection("sync", SYNC, {
        ...draft,
        bandwidth_limit_bytes_per_s: "",
        "archive.budget_bytes": "500000000",
        "archive.budget_start": "2026-12-01",
        "archive.budget_end": "2026-12-31",
      }),
    ).toEqual({
      kind: "change",
      body: {
        bandwidth_limit_bytes_per_s: null,
        archive: {
          budget_bytes: 500_000_000,
          budget_start: "2026-12-01",
          budget_end: "2026-12-31",
        },
      },
    });
  });

  it("validates bats bounds and exclusiveMax on birdnet overlap_s", () => {
    const birdDraft = draftOfSection("birdnet", BIRDNET);
    expect(patchOfSection("birdnet", BIRDNET, { ...birdDraft, overlap_s: "3" })).toEqual({
      kind: "invalid",
      issues: { overlap_s: "out_of_range" },
    });

    const batsDraft = draftOfSection("bats", BATS);
    expect(
      patchOfSection("bats", BATS, {
        ...batsDraft,
        trigger_threshold_db: "2",
        trigger_min_frequency_hz: "8000",
      }),
    ).toEqual({
      kind: "invalid",
      issues: {
        trigger_threshold_db: "out_of_range",
        trigger_min_frequency_hz: "out_of_range",
      },
    });
  });

  it("maps 422 problem pointers to field keys without exposing server detail", () => {
    const problem = makeProblem(422, "validation_failed", {
      errors: [
        { pointer: "/archive/budget_bytes", code: "out_of_range", detail: "secret raw value" },
        { pointer: "/window", code: "invalid", detail: "empty window" },
        { pointer: "/unknown_field", code: "not_allowed" },
      ],
    });
    expect(issuesFromProblem("sync", problem)).toEqual({
      "archive.budget_bytes": "out_of_range",
      window: "invalid",
    });
    expect(sectionIssueText("out_of_range")).toBe("Out of the allowed range");
    expect(sectionIssueText("threshold_order")).toContain("strictly");
  });

  it("rebases untouched fields on 412 conflict while keeping user edits", () => {
    const before = draftOfSection("recording", RECORDING);
    const edited = { ...before, max_microphones: "8" };
    const serverNow = draftOfSection("recording", { auto_enrollment: false, max_microphones: 5 });
    expect(rebaseSectionDraft("recording", edited, before, serverNow)).toEqual({
      auto_enrollment: false,
      max_microphones: "8",
    });
  });

  it("separates read-only operational fields for display", () => {
    const rows = readOnlyRows("storage", STORAGE, "en");
    expect(rows.map((r) => r.key)).toEqual([
      "cleanup_interval_s",
      "cleanup_batch_files",
      "index_interval_s",
      "detection_cleanup_batch_rows",
      "wal_checkpoint_interval_s",
    ]);

    const syncRows = readOnlyRows("sync", SYNC, "en");
    expect(syncRows.map((r) => r.key)).toEqual(["poll_interval_s", "archive.release_silent"]);
  });

  it("detects 409 deletion confirmation codes", () => {
    expect(deletionConfirmKind(makeProblem(409, "would_delete_recordings"))).toBe(
      "would_delete_recordings",
    );
    expect(deletionConfirmKind(makeProblem(409, "would_delete_detections"))).toBe(
      "would_delete_detections",
    );
    expect(deletionConfirmKind(makeProblem(409, "conflict"))).toBeNull();
    expect(deletionConfirmKind(makeProblem(422, "would_delete_recordings"))).toBeNull();
  });

  it("accepts and exposes all five BirdNET contract models with labels", () => {
    const expectedModels = [
      "auto",
      "birdnet-2.4",
      "birdnet-plus-3.0-10k-bnl",
      "birdnet-plus-3.0-12k",
      "birdnet-plus-3.0-12k-fp16",
    ] as const;

    const modelSpec = SECTION_FIELDS.birdnet.find((spec) => spec.key === "model");
    expect(modelSpec?.options).toBeDefined();
    expect([...(modelSpec?.options ?? [])].sort()).toEqual([...expectedModels].sort());

    for (const model of expectedModels) {
      const stored = { ...BIRDNET, model };
      const draft = draftOfSection("birdnet", stored);
      expect(patchOfSection("birdnet", stored, draft)).toEqual({ kind: "change", body: {} });
      expect(enumOptionLabel(model)).not.toBe(model);
    }
  });

  it("validates only user-changed fields against patch bounds when stored values lie outside them", () => {
    const outOfPatchStorage = {
      ...STORAGE,
      warning_percent: 40, // stored 1-100, patch 50-93
      detection_max_age_days: 14, // stored 1-29, patch 0 or 30-36500
    };
    const storageDraft = draftOfSection("storage", outOfPatchStorage);

    // Changing only emergency_percent succeeds without failing on untouched fields.
    expect(
      patchOfSection("storage", outOfPatchStorage, { ...storageDraft, emergency_percent: "92" }),
    ).toEqual({
      kind: "change",
      body: { emergency_percent: 92 },
    });

    // Changing the out-of-bounds field itself to another out-of-bounds value is still rejected.
    expect(
      patchOfSection("storage", outOfPatchStorage, { ...storageDraft, warning_percent: "45" }),
    ).toEqual({
      kind: "invalid",
      issues: { warning_percent: "out_of_range" },
    });

    // An untouched stored empty window (allowed in stored SyncSettings) does not block editing bandwidth.
    const emptyWindowSync = { ...SYNC, window: { start: "22:00", end: "22:00" } };
    const syncDraft = draftOfSection("sync", emptyWindowSync);
    expect(
      patchOfSection("sync", emptyWindowSync, {
        ...syncDraft,
        bandwidth_limit_bytes_per_s: "",
      }),
    ).toEqual({
      kind: "change",
      body: { bandwidth_limit_bytes_per_s: null },
    });
  });

  it("builds a minimal repair patch only from touched fields when repairing 409 settings_invalid", () => {
    expect(isSettingsInvalid(makeProblem(409, "settings_invalid"))).toBe(true);
    expect(isSettingsInvalid(makeProblem(409, "conflict"))).toBe(false);

    const draft = { ...emptyDraftOfSection("storage"), warning_percent: "70" };
    expect(repairPatchOfSection("storage", draft, new Set(["warning_percent"]))).toEqual({
      kind: "change",
      body: { warning_percent: 70 },
    });

    expect(
      repairPatchOfSection(
        "storage",
        { ...emptyDraftOfSection("storage"), warning_percent: "85", critical_percent: "80" },
        new Set(["warning_percent", "critical_percent"]),
      ),
    ).toEqual({
      kind: "invalid",
      issues: { thresholds: "threshold_order" },
    });
  });

  it("treats empty non-nullable fields as untouched in repair mode while still allowing nullable nulls", () => {
    expect(
      repairPatchOfSection(
        "birdnet",
        { ...emptyDraftOfSection("birdnet"), min_confidence: "0.7", model: "" },
        new Set(["min_confidence", "model"]),
      ),
    ).toEqual({
      kind: "change",
      body: { min_confidence: 0.7 },
    });

    expect(
      repairPatchOfSection(
        "storage",
        {
          ...emptyDraftOfSection("storage"),
          warning_percent: "70",
          critical_percent: "  ",
          detection_max_age_days: "",
        },
        new Set(["warning_percent", "critical_percent", "detection_max_age_days"]),
      ),
    ).toEqual({
      kind: "change",
      body: { warning_percent: 70, detection_max_age_days: null },
    });
  });
});
