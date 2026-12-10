import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import {
  changeOfMicrophone,
  draftOfMicrophone,
  isDirtyMicrophone,
  microphoneConfirmKind,
  microphoneConflictText,
  microphoneIssuesOf,
  microphoneIssueText,
  profileOptionsFor,
  rebaseMicrophoneDraft,
} from "./microphone-form.ts";

const MIC: Schemas["Microphone"] = {
  id: "01a24748-6e56-724d-ba76-b61faa8110ca",
  hardware_id: "0869-0389-00000000034F",
  name: "Pond",
  model: "UltraMic 384K EVO",
  connection_state: "connected",
  enrollment_state: "enrolled",
  enabled: true,
  profile_slug: "ultramic-384k",
  recording: { state: "recording" },
};

function makeProblem(status: number, code: string, extra: Record<string, unknown> = {}): Problem {
  return { status, code, title: code, detail: null, request_id: null, extra };
}

describe("microphone-form", () => {
  it("sends only changed fields", () => {
    const draft = draftOfMicrophone(MIC);
    expect(isDirtyMicrophone(MIC, draft)).toBe(false);
    expect(changeOfMicrophone(MIC, draft)).toEqual({ kind: "change", body: {} });

    const edited = { ...draft, name: "  North Pond  ", enabled: false };
    expect(isDirtyMicrophone(MIC, edited)).toBe(true);
    expect(changeOfMicrophone(MIC, edited)).toEqual({
      kind: "change",
      body: { name: "North Pond", enabled: false },
    });
  });

  it("validates name constraints", () => {
    const draft = draftOfMicrophone(MIC);
    expect(changeOfMicrophone(MIC, { ...draft, name: "   " })).toEqual({
      kind: "invalid",
      issues: { name: "too_short" },
    });
    expect(changeOfMicrophone(MIC, { ...draft, name: "a".repeat(101) })).toEqual({
      kind: "invalid",
      issues: { name: "too_long" },
    });
    expect(changeOfMicrophone(MIC, { ...draft, name: "Pond\u0007" })).toEqual({
      kind: "invalid",
      issues: { name: "invalid_format" },
    });
  });

  it("enforces enrollment and profile rules", () => {
    const pending: Schemas["Microphone"] = {
      ...MIC,
      enrollment_state: "pending",
      enabled: false,
      profile_slug: null,
    };
    const draft = draftOfMicrophone(pending);

    // Enrolling without a profile is refused
    expect(changeOfMicrophone(pending, { ...draft, enrollment_state: "enrolled" })).toEqual({
      kind: "invalid",
      issues: { profile_slug: "profile_required" },
    });

    // Enrolling with a profile sends both
    expect(
      changeOfMicrophone(pending, {
        ...draft,
        enrollment_state: "enrolled",
        profile_slug: "ultramic-384k",
      }),
    ).toEqual({
      kind: "change",
      body: { enrollment_state: "enrolled", profile_slug: "ultramic-384k" },
    });

    // Removing a profile while pending is refused; removing while ignored is allowed
    const base = draftOfMicrophone(MIC);
    expect(
      changeOfMicrophone(MIC, { ...base, enrollment_state: "pending", profile_slug: "" }),
    ).toEqual({
      kind: "invalid",
      issues: { profile_slug: "ignored_required" },
    });
    expect(
      changeOfMicrophone(MIC, { ...base, enrollment_state: "ignored", profile_slug: "" }),
    ).toEqual({
      kind: "change",
      body: { enrollment_state: "ignored", profile_slug: null },
    });

    // Changing profile on an active microphone guides the operator locally (API returns 409)
    expect(changeOfMicrophone(MIC, { ...base, profile_slug: "audiomoth-48k" })).toEqual({
      kind: "invalid",
      issues: { profile_slug: "microphone_active" },
    });
    expect(microphoneIssueText("profile_slug", "microphone_active")).toContain("Switch");
  });

  it("maps 422 pointers and 409 conflict codes to localized messages", () => {
    const problem = makeProblem(422, "validation_failed", {
      errors: [
        { pointer: "/profile_slug", code: "unknown_profile", detail: "raw" },
        { pointer: "/name", code: "too_short" },
      ],
    });
    expect(microphoneIssuesOf(problem)).toEqual({
      profile_slug: "unknown_profile",
      name: "too_short",
    });
    expect(microphoneIssueText("profile_slug", "unknown_profile")).toContain("profile");
    expect(microphoneConflictText(makeProblem(409, "profile_assigned"))).toContain(
      "first recording",
    );
    expect(microphoneConflictText(makeProblem(409, "microphone_active"))).toContain("Switch");
  });

  it("rebases untouched fields on 412 conflict", () => {
    const before = draftOfMicrophone(MIC);
    const edited = { ...before, name: "South Pond" };
    const now = draftOfMicrophone({ ...MIC, enabled: false });
    expect(rebaseMicrophoneDraft(edited, before, now)).toEqual({
      ...before,
      name: "South Pond",
      enabled: false,
    });
  });

  it("builds sorted profile options and preserves unknown current slug", () => {
    const profiles: Schemas["MicrophoneProfile"][] = [
      {
        slug: "ultramic-384k",
        name: "UltraMic 384K",
        audio: { sample_rate_hz: 384000, channels: 1, sample_format: "S16LE" },
      },
      {
        slug: "audio-moth",
        name: "AudioMoth",
        audio: { sample_rate_hz: 48000, channels: 1, sample_format: "S16LE" },
      },
    ];
    expect(profileOptionsFor("custom-slug", profiles)).toEqual([
      { slug: "audio-moth", label: "AudioMoth (audio-moth)" },
      { slug: "custom-slug", label: "custom-slug" },
      { slug: "ultramic-384k", label: "UltraMic 384K (ultramic-384k)" },
    ]);
  });

  it("flags recording-disrupting changes on an active microphone for confirmation", () => {
    expect(microphoneConfirmKind(MIC, { name: "North Pond" })).toBeNull();
    expect(microphoneConfirmKind(MIC, { enabled: false })).toBe("disable");
    expect(microphoneConfirmKind(MIC, { enrollment_state: "pending" })).toBe("unenroll");
    expect(microphoneConfirmKind(MIC, { enrollment_state: "ignored", profile_slug: null })).toBe(
      "unenroll",
    );
    expect(microphoneConfirmKind(MIC, { profile_slug: "audiomoth-48k" })).toBeNull();

    const disabledMic: Schemas["Microphone"] = { ...MIC, enabled: false };
    expect(microphoneConfirmKind(disabledMic, { enrollment_state: "pending" })).toBeNull();
    expect(microphoneConfirmKind(disabledMic, { profile_slug: "audiomoth-48k" })).toBeNull();
  });
});
