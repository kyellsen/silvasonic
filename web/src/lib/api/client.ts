// The app's one way to the station (ADR-0032, ADR-0036): a client of
// openapi-fetch typed by `schema.d.ts`, which `pnpm run gen:api` generates
// from docs/api/openapi.yaml and nobody edits. A path, its parameters and its
// answer are checked together at compile time.
//
//   const result = await call(api.GET("/station"));
//   if (result.kind === "ok") result.data.name;
//
// No other module under src/ calls `fetch`.
import createClient, { type Client, type Middleware } from "openapi-fetch";
import { getLocale } from "#lib/paraglide/runtime.js";
import { isProblemResponse, type Problem, toProblem } from "./problem.ts";
import type { components, paths } from "./schema.d.ts";

/** The resources of the contract by their schema name. */
export type Schemas = components["schemas"];

/** Where the station serves the contract, on the page's own origin. */
export const API_BASE = "/api/v1";

/** The header a cookie-authenticated write carries (contract, Authentication). */
export const CSRF_HEADER = "X-Silvasonic-Csrf";

const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);

/** Request HTTP method recorded per Response so `call` can tell writes from reads. */
const responseMethods = new WeakMap<Response, string>();

/**
 * Sets the headers every request carries: `Accept-Language` with the language
 * of the interface, so species names arrive in it (AGENTS.md §2), and the
 * CSRF header on every method but GET, HEAD and OPTIONS. The language is the
 * one the app shows (`getLocale` reads `i18n.locale`), which a pick in the
 * language menu sets; without the header the browser would send its own list
 * of languages.
 */
export const shellMiddleware: Middleware = {
  onRequest({ request }) {
    request.headers.set("Accept-Language", getLocale());
    if (!SAFE_METHODS.has(request.method.toUpperCase())) request.headers.set(CSRF_HEADER, "1");
    return request;
  },
  onResponse({ request, response }) {
    responseMethods.set(response, request.method.toUpperCase());
    return response;
  },
};

/** Whether `response` answered an unsafe (write) HTTP method. */
export function isWriteResponse(response: Response): boolean {
  const method = responseMethods.get(response);
  return method !== undefined && !SAFE_METHODS.has(method);
}

/** Whether a problem reports an ended/missing session (`401 unauthenticated`). */
export function isSessionEnded(problem: Problem): boolean {
  return problem.status === 401 && problem.code === "unauthenticated";
}

/** Makes a client of the API on the page's own origin, with the shell's middleware. */
export function makeClient<P extends {}>(): Client<P> {
  const client = createClient<P>({
    baseUrl: API_BASE,
    credentials: "same-origin",
    // A list in the query is one parameter with commas, as the contract
    // writes it (`style: form, explode: false`).
    querySerializer: { array: { style: "form", explode: false } },
  });
  client.use(shellMiddleware);
  return client;
}

/** The page's client of /api/v1. */
export const api = makeClient<paths>();

/** What a call came to: an answer, a problem, or no answer at all. */
export type ApiResult<T> =
  | { kind: "ok"; data: T; response: Response }
  | { kind: "problem"; problem: Problem; response: Response }
  | { kind: "unreachable" };

interface FetchOutcome<T> {
  data?: T;
  error?: unknown;
  response: Response;
}

/** Statuses a proxy answers with when the service behind it is down. */
const GATEWAY_STATUSES = new Set([502, 503, 504]);

type UnauthenticatedHandler = (detail: { write: boolean }) => void;
let unauthenticatedHandler: UnauthenticatedHandler | null = null;

/** Registers a callback invoked whenever an API call answers `401 unauthenticated`. */
export function setUnauthenticatedHandler(handler: UnauthenticatedHandler | null): void {
  unauthenticatedHandler = handler;
}

type DraftHoldCheck = () => boolean;
let draftHoldCheck: DraftHoldCheck | null = null;

/**
 * Registers a predicate reporting whether the UI is holding an unsaved write
 * draft on screen after a write received `401 unauthenticated`.
 */
export function setDraftHoldCheck(check: DraftHoldCheck | null): void {
  draftHoldCheck = check;
}

/** Whether periodic background refreshes should pause and preserve data for a write-401 draft. */
export function isHoldingWriteDraft(): boolean {
  return draftHoldCheck?.() ?? false;
}

/**
 * Awaits a call of `api` and sorts it: `ok` with the typed body, `problem`
 * with the answer's problem document as a `Problem`, or `unreachable` when no
 * answer of the API came (network down, or a gateway error without a problem
 * body).
 */
export async function call<T>(request: Promise<FetchOutcome<T>>): Promise<ApiResult<T>> {
  let outcome: FetchOutcome<T>;
  try {
    outcome = await request;
  } catch {
    return { kind: "unreachable" };
  }
  const { response } = outcome;
  if (response.ok) return { kind: "ok", data: outcome.data as T, response };
  if (GATEWAY_STATUSES.has(response.status) && !isProblemResponse(response)) {
    return { kind: "unreachable" };
  }
  const problem = toProblem(response, outcome.error);
  if (isSessionEnded(problem)) {
    unauthenticatedHandler?.({ write: isWriteResponse(response) });
  }
  return { kind: "problem", problem, response };
}

/**
 * Whether a problem says the station does not offer the operation: one of the
 * contract the service has not implemented yet (`404` without a resource in
 * the path, `501`), or a planned feature it lacks (`module_unavailable`). A
 * card then shows that the station does not report this, not an error.
 */
export function isUnavailable(problem: Problem): boolean {
  return problem.status === 404 || problem.status === 501 || problem.code === "module_unavailable";
}

/** Problems that mean "ask again in a moment", not that something is broken. */
const TRANSIENT_CODES = new Set([
  "database_busy",
  "database_unavailable",
  "busy",
  "rate_limited",
  "not_ready",
]);

/** Whether a problem passes by itself: the database locked for a moment, the station starting. */
export function isTransient(problem: Problem): boolean {
  return TRANSIENT_CODES.has(problem.code);
}

/**
 * Whether a problem is a state of the station to tell calmly rather than a
 * fault: one that passes by itself, or a database of another schema version,
 * which only a migration or a matching software ends (no use asking again).
 * Recording does not depend on either: the Recorder has no database access.
 */
export function isCalm(problem: Problem): boolean {
  return isTransient(problem) || problem.code === "database_schema_mismatch";
}

/** The seconds an answer asks a client to wait (`Retry-After`), 1 to 30; 2 without the header. */
export function retryAfter(response: Response): number {
  const seconds = Number(response.headers.get("Retry-After"));
  if (!Number.isFinite(seconds) || seconds <= 0) return 2;
  return Math.min(Math.max(seconds, 1), 30);
}
