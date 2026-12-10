<script module lang="ts">
import { SvelteSet } from "svelte/reactivity";

// Tracks detections with a review PATCH currently in flight so switching to
// another detection (or closing and reopening the phone sheet) never blocks
// unrelated rows or lets a stale response overwrite another detection's draft.
const pendingIds = new SvelteSet<string>();
</script>

<script lang="ts">
// Single-detection review section inside DetectionDetails (inspector / phone sheet).
// Always displays the current review state badge, corrected species, note and time;
// renders review actions (Confirm, Reject, Correct, Note, Set back) only for someone
// who may review (`operator` role, or `writes_enabled` without sign-in).
// Never guesses: every change waits for the server's `200` Detection answer.
import ArrowRightLeft from "@lucide/svelte/icons/arrow-right-left";
import Check from "@lucide/svelte/icons/check";
import Undo from "@lucide/svelte/icons/undo";
import X from "@lucide/svelte/icons/x";
import { tick, untrack } from "svelte";
import { api, call, isTransient, type Schemas } from "#lib/api/client.ts";
import { auth } from "#lib/auth/session.svelte.ts";
import { Button } from "#lib/components/ui/button/index.ts";
import { formatDateTimeFull } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { speciesDisplayName } from "#lib/species/name.ts";
import ReviewBadge from "./ReviewBadge.svelte";
import {
  buildReviewPatch,
  normalizeReviewNote,
  REVIEW_NOTE_MAX,
  reviewProblemText,
  submitDetectionReview,
} from "./review.ts";
import SpeciesPicker from "./SpeciesPicker.svelte";
import {
  cachedSpeciesName,
  publishDetectionUpdate,
  resolveSpeciesName,
  type SpeciesName,
} from "./updates.svelte.ts";

let { detection }: { detection: Schemas["Detection"] } = $props();

interface Notice {
  text: string;
  tone: "calm" | "error";
}

let canReview = $derived(auth.can("operator") && (!auth.active || auth.session !== null));

let noteDraft = $state("");
let correcting = $state(false);
let correctPanelEl = $state<HTMLDivElement | null>(null);
let pickedSpeciesId = $state("");
let sending = $derived(pendingIds.has(detection.id));
let notice = $state<Notice | null>(null);
let correctedInfo = $state<SpeciesName | null>(null);
let mounted = true;

$effect(() => () => {
  mounted = false;
});

let lastDetectionId = "";
let lastServerNote: string | null = null;

// Sync local draft when switching detections or when the server clears/updates the note.
$effect(() => {
  const id = detection.id;
  const serverNote = detection.review.note ?? null;
  const serverCorrected = detection.review.corrected_species_id ?? "";
  untrack(() => {
    if (id !== lastDetectionId) {
      lastDetectionId = id;
      lastServerNote = serverNote;
      noteDraft = serverNote ?? "";
      pickedSpeciesId = serverCorrected;
      correcting = false;
      notice = null;
    } else if (serverNote !== lastServerNote) {
      lastServerNote = serverNote;
      noteDraft = serverNote ?? "";
    }
  });
});

// Resolve human-readable species name for `corrected_species_id`.
$effect(() => {
  const speciesId = detection.review.corrected_species_id;
  const locale = i18n.locale;
  if (!speciesId) {
    correctedInfo = null;
    return;
  }
  const hit = cachedSpeciesName(speciesId, locale);
  if (hit) {
    correctedInfo = hit;
    return;
  }
  correctedInfo = null;
  const controller = new AbortController();
  void resolveSpeciesName(speciesId, locale, controller.signal).then((resolved) => {
    if (!controller.signal.aborted) correctedInfo = resolved;
  });
  return () => controller.abort();
});

let reviewedAtText = $derived(
  detection.review.reviewed_at
    ? formatDateTimeFull(new Date(detection.review.reviewed_at), i18n.locale, range.zone)
    : null,
);
let isReviewed = $derived(detection.review.state !== "unreviewed");
let noteChanged = $derived(normalizeReviewNote(noteDraft) !== (detection.review.note ?? null));
let correctedName = $derived(correctedInfo ? speciesDisplayName(correctedInfo) : null);

async function apply(patch: Schemas["DetectionUpdate"]): Promise<boolean> {
  const targetId = detection.id;
  if (pendingIds.has(targetId)) return false;
  pendingIds.add(targetId);
  notice = null;
  let result: Awaited<ReturnType<typeof submitDetectionReview>>;
  try {
    result = await submitDetectionReview(targetId, patch);
  } finally {
    pendingIds.delete(targetId);
  }

  const stillShowing = mounted && detection.id === targetId;

  if (result.kind === "ok") {
    if (stillShowing) {
      lastServerNote = result.data.review.note ?? null;
      noteDraft = result.data.review.note ?? "";
      pickedSpeciesId = result.data.review.corrected_species_id ?? "";
      correcting = false;
    }
    publishDetectionUpdate(result.data);
    return true;
  }
  if (result.kind === "unreachable") {
    if (stillShowing) {
      notice = { text: m.state_unreachable(), tone: "calm" };
    }
    return false;
  }
  const { problem } = result;
  if (problem.code === "writes_disabled") {
    void station.info.load(() => call(api.GET("/info")));
  }
  if (stillShowing) {
    notice = {
      text: reviewProblemText(problem),
      tone: isTransient(problem) || problem.code === "writes_disabled" ? "calm" : "error",
    };
  }
  return false;
}

function confirm(): void {
  void apply(buildReviewPatch({ kind: "confirm", note: normalizeReviewNote(noteDraft) }));
}

function reject(): void {
  void apply(
    buildReviewPatch({
      kind: "reject",
      clearCorrection: true,
      note: normalizeReviewNote(noteDraft),
    }),
  );
}

function saveNote(): void {
  if (detection.review.state === "unreviewed") return;
  void apply(
    buildReviewPatch({
      kind: "save_note",
      state: detection.review.state,
      correctedSpeciesId: detection.review.corrected_species_id ?? null,
      note: normalizeReviewNote(noteDraft),
    }),
  );
}

function openCorrect(): void {
  notice = null;
  pickedSpeciesId = detection.review.corrected_species_id ?? "";
  correcting = !correcting;
  if (correcting) {
    void tick().then(() => {
      correctPanelEl?.scrollIntoView({ block: "nearest" });
    });
  }
}

function submitCorrection(): void {
  if (!pickedSpeciesId) {
    notice = { text: m.review_species_choose(), tone: "error" };
    return;
  }
  void apply(
    buildReviewPatch({
      kind: "correct",
      speciesId: pickedSpeciesId,
      note: normalizeReviewNote(noteDraft),
    }),
  );
}

function reset(): void {
  void apply(buildReviewPatch({ kind: "reset" }));
}
</script>

<section
  aria-labelledby="detection-review-heading"
  class="space-y-3 rounded-lg border border-border bg-muted/20 p-3.5"
  data-testid="detection-review-panel"
>
  <div class="flex flex-wrap items-center justify-between gap-2">
    <h4 id="detection-review-heading" class="text-sm font-medium">{m.detection_review()}</h4>
    <ReviewBadge review={detection.review} showUnreviewed />
  </div>

  {#if detection.review.corrected_species_id}
    <div class="text-sm" data-testid="review-corrected-display">
      <span class="block text-xs text-muted-foreground">{m.review_corrected_species()}</span>
      <span class="font-medium" class:italic={correctedName?.scientificOnly ?? false}>
        {correctedName ? correctedName.primary : detection.review.corrected_species_id}
      </span>
      {#if correctedName?.secondary}
        <span class="ml-1 text-xs text-muted-foreground italic">
          {correctedName.secondary}
        </span>
      {/if}
    </div>
  {/if}

  {#if !canReview && detection.review.note}
    <div class="text-sm" data-testid="review-note-readonly">
      <span class="block text-xs text-muted-foreground">{m.review_note()}</span>
      <p class="whitespace-pre-wrap">{detection.review.note}</p>
    </div>
  {/if}

  {#if reviewedAtText}
    <p class="num text-xs text-muted-foreground" data-testid="review-reviewed-at">
      {m.review_reviewed_at()}: {reviewedAtText}
    </p>
  {/if}

  {#if canReview}
    <div class="space-y-3" data-testid="review-actions">
      <label class="block text-sm">
        <span class="text-muted-foreground">{m.review_note()}</span>
        <textarea
          rows={2}
          maxlength={REVIEW_NOTE_MAX}
          placeholder={m.review_note_placeholder()}
          value={noteDraft}
          disabled={sending}
          oninput={(event) => (noteDraft = event.currentTarget.value)}
          class="mt-1 block w-full resize-y rounded-md border border-input bg-background px-3 py-2 text-sm disabled:opacity-60"
          data-testid="review-note"
        ></textarea>
      </label>

      <div class="flex flex-wrap gap-2">
        <Button
          variant={detection.review.state === "confirmed" ? "default" : "outline"}
          size="sm"
          class="min-h-10 flex-1"
          disabled={sending}
          onclick={confirm}
          data-testid="review-confirm"
        >
          <Check class="size-4" aria-hidden="true" />{m.review_action_confirm()}
        </Button>
        <Button
          variant={detection.review.state === "rejected" && !detection.review.corrected_species_id
            ? "destructive"
            : "outline"}
          size="sm"
          class="min-h-10 flex-1"
          disabled={sending}
          onclick={reject}
          data-testid="review-reject"
        >
          <X class="size-4" aria-hidden="true" />{m.review_action_reject()}
        </Button>
        <Button
          variant={correcting || Boolean(detection.review.corrected_species_id)
            ? "secondary"
            : "outline"}
          size="sm"
          class="min-h-10 flex-1"
          disabled={sending}
          aria-expanded={correcting}
          onclick={openCorrect}
          data-testid="review-correct"
        >
          <ArrowRightLeft class="size-4" aria-hidden="true" />{m.review_action_correct()}
        </Button>
      </div>

      {#if correcting}
        <div
          bind:this={correctPanelEl}
          class="space-y-3 rounded-md border border-border bg-card p-3"
          data-testid="review-correct-panel"
        >
          <SpeciesPicker
            bind:selectedId={pickedSpeciesId}
            disabled={sending}
            onpick={() => {
              if (notice?.text === m.review_species_choose()) notice = null;
            }}
            oncancel={() => (correcting = false)}
          />
          <div class="flex flex-wrap justify-end gap-2">
            <Button
              variant="outline"
              size="sm"
              class="min-h-10"
              disabled={sending}
              onclick={() => (correcting = false)}
              data-testid="review-correct-cancel"
            >
              {m.action_cancel()}
            </Button>
            <Button
              variant="default"
              size="sm"
              class="min-h-10"
              disabled={sending || !pickedSpeciesId}
              onclick={submitCorrection}
              data-testid="review-correct-submit"
            >
              {m.review_action_save_correction()}
            </Button>
          </div>
        </div>
      {/if}

      {#if isReviewed && noteChanged && !correcting}
        <Button
          variant="outline"
          size="sm"
          class="min-h-10 w-full"
          disabled={sending}
          onclick={saveNote}
          data-testid="review-save-note"
        >
          {m.review_action_save_note()}
        </Button>
      {/if}

      {#if isReviewed}
        <Button
          variant="ghost"
          size="sm"
          class="min-h-10 w-full text-muted-foreground"
          disabled={sending}
          onclick={reset}
          data-testid="review-reset"
        >
          <Undo class="size-4" aria-hidden="true" />{m.review_action_reset()}
        </Button>
      {/if}

      {#if sending}
        <p class="text-xs text-muted-foreground" role="status" data-testid="review-saving">
          {m.review_saving()}
        </p>
      {/if}
    </div>
  {/if}

  {#if notice}
    <p
      class="text-sm {notice.tone === 'error' ? 'text-danger-text' : 'text-muted-foreground'}"
      role={notice.tone === "error" ? "alert" : "status"}
      data-testid="review-notice"
    >
      {notice.text}
    </p>
  {/if}
</section>
