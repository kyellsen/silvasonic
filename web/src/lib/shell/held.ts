// What the shell holds across a change of language. The API sends a species
// name in the language of `Accept-Language` (AGENTS.md §2), so a name is as
// old as the request that brought it. The pages reload theirs, because the
// root layout renders them anew under the new language; the selected detection
// and the clip that plays stay, and are read again here.
import { api, call, type Schemas } from "#lib/api/client.ts";
import { formatDateTimeFull } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { player, type Track } from "./player.svelte.ts";
import { selection } from "./selection.svelte.ts";
import { station } from "./station.svelte.ts";

/** What the player bar says about a detection's clip, in the active language. */
export function detectionCaption(
  detection: Schemas["Detection"],
): Pick<Track, "title" | "subtitle"> {
  const when = formatDateTimeFull(new Date(detection.started_at), i18n.locale, range.zone);
  const microphone = station.microphoneName(detection.microphone_id);
  return {
    title: detection.common_name,
    subtitle: [when, microphone].filter(Boolean).join(" · "),
  };
}

/** What the player bar says about a recording that plays, in the active language. */
export function recordingCaption(
  recording: Schemas["Recording"],
): Pick<Track, "title" | "subtitle"> {
  return {
    title: station.microphoneName(recording.microphone_id) ?? m.recording_title(),
    subtitle: formatDateTimeFull(new Date(recording.started_at), i18n.locale, range.zone),
  };
}

function put(detection: Schemas["Detection"]): void {
  const selected = selection.current;
  if (selected?.kind === "detection" && selected.detection.id === detection.id) {
    selection.current = { kind: "detection", detection };
  }
  const track = player.track;
  if (track?.detection?.id === detection.id) {
    // The sound goes on: the audio element keeps its source.
    player.track = { ...track, ...detectionCaption(detection), detection };
  }
}

/**
 * Reads the held detections again in the active language. One that the
 * station does not answer for keeps its old name, with the scientific name
 * beside it.
 */
export async function rereadHeld(): Promise<void> {
  const locale = i18n.locale;
  // A recording has no name of the API's; its caption is the app's own words.
  const playing = player.track;
  if (playing?.recording) {
    player.track = { ...playing, ...recordingCaption(playing.recording) };
  }
  const ids = new Set<string>();
  if (selection.current?.kind === "detection") ids.add(selection.current.detection.id);
  if (player.track?.detection) ids.add(player.track.detection.id);
  await Promise.all(
    [...ids].map(async (id) => {
      const result = await call(
        api.GET("/detections/{detection_id}", { params: { path: { detection_id: id } } }),
      );
      // An answer that arrives after the next change of language is the wrong one.
      if (result.kind === "ok" && i18n.locale === locale) put(result.data);
    }),
  );
}
