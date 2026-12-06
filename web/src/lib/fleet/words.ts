// The Console's words for the states of a read: they speak of the fleet
// server, not of a station, so that a server that does not answer is never
// taken for a station out of contact (QueryView passes them through).
import type { Problem } from "#lib/api/problem.ts";
import { messageByKey } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";

/** A fleet server's problem for a person: `fleet_error_<code>` for a known code, else its title. */
export function fleetProblemText(problem: { code: string; title: string }): string {
  return messageByKey(`fleet_error_${problem.code}`) ?? problem.title;
}

/** The props of a QueryView on a page of the Console. */
export function fleetWords(): {
  unreachable: string;
  busy: string;
  unavailable: { title: string; text: string };
  problemText: (problem: Problem) => string;
} {
  return {
    unreachable: m.fleet_unreachable(),
    busy: m.fleet_busy(),
    unavailable: { title: m.fleet_unavailable_title(), text: m.fleet_unavailable_text() },
    problemText: fleetProblemText,
  };
}
