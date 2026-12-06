<script lang="ts">
// One attempt to upload a recording in the inspector: when, how much, where
// to or why not, and every attempt the station made for the same recording.
// Trying again is a write and waits for the API's writes.
import FileAudio from "@lucide/svelte/icons/file-audio";
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import Facts from "#lib/components/Facts.svelte";
import StateDot from "#lib/components/StateDot.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatDateTimeExact, formatDateTimeFull } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { selection } from "#lib/shell/selection.svelte.ts";

let { upload }: { upload: Schemas["Upload"] } = $props();

const attempts = new Query<Schemas["UploadPage"]>();
let opening = $state<"idle" | "loading" | "failed">("idle");

// Read again only when another recording's attempt is shown. The read itself
// reads and writes `attempts.state`; tracked, every answer would start the
// next read without end (effect_update_depth_exceeded).
$effect(() => {
  const recording_id = upload.recording_id;
  untrack(() => {
    opening = "idle";
    void attempts.load(() =>
      call(api.GET("/sync/uploads", { params: { query: { recording_id, limit: 20 } } })),
    );
  });
});

async function showRecording(): Promise<void> {
  opening = "loading";
  const id = upload.id;
  const result = await call(
    api.GET("/recordings/{recording_id}", {
      params: { path: { recording_id: upload.recording_id } },
    }),
  );
  // Another thing may have been selected meanwhile.
  if (selection.key !== `upload:${id}`) return;
  if (result.kind !== "ok") {
    opening = "failed";
    return;
  }
  selection.select({ kind: "recording", recording: result.data });
}
</script>

<div class="space-y-4" data-testid="upload-details">
  <div>
    <h3 class="num text-xl font-semibold">
      {formatDateTimeFull(new Date(upload.attempted_at), i18n.locale, range.zone)}
    </h3>
    <p class="flex items-center gap-2 text-muted-foreground">
      <StateDot tone={upload.success ? "success" : "danger"} />
      {upload.success ? m.upload_succeeded() : m.upload_failed()}
    </p>
  </div>

  <Facts
    rows={[
      { term: m.upload_size(), value: formatBytes(upload.size_bytes, i18n.locale) },
      { term: m.upload_remote_path(), value: upload.remote_path, mono: true },
      { term: m.upload_error(), value: upload.error_message },
    ]}
  />

  <Button
    variant="outline"
    class="w-full"
    disabled={opening === "loading"}
    onclick={() => void showRecording()}
  >
    <FileAudio aria-hidden="true" />{m.upload_show_recording()}
  </Button>
  {#if opening === "failed"}
    <p class="text-sm text-danger-text" role="alert">{m.upload_recording_failed()}</p>
  {/if}

  <section aria-label={m.upload_attempts()}>
    <h4 class="mb-1 text-sm font-medium">{m.upload_attempts()}</h4>
    {#if attempts.state.kind === "ok"}
      <ul class="divide-y text-sm" data-testid="upload-attempts">
        {#each attempts.state.data.items as attempt (attempt.id)}
          <li
            class="flex items-center gap-2 py-2"
            aria-current={attempt.id === upload.id ? "true" : undefined}
          >
            <StateDot tone={attempt.success ? "success" : "danger"} />
            <span class="num min-w-0 flex-1 truncate {attempt.id === upload.id ? 'font-medium' : ''}">
              {formatDateTimeExact(new Date(attempt.attempted_at), i18n.locale, range.zone)}
            </span>
            <span class="shrink-0 text-muted-foreground">
              {attempt.success ? m.upload_succeeded() : m.upload_failed()}
            </span>
          </li>
        {/each}
      </ul>
    {:else if attempts.state.kind === "loading"}
      <p class="text-sm text-muted-foreground" aria-busy="true">{m.state_loading()}</p>
    {:else}
      <p class="text-sm text-muted-foreground">{m.upload_attempts_failed()}</p>
    {/if}
  </section>
</div>
