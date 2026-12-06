// An error answer of the API as the app handles it (conventions section 2):
// RFC 9457 problem details, served as `application/problem+json`. A client
// branches on `code`, a person reads `title`, and `request_id` joins both to
// the server log.

import type { Schemas } from "./client.ts";

/** A problem answer of /api/v1, or one the client made up for an answer that carried none. */
export interface Problem {
  /** Stable snake_case code from the registry (conventions section 2.1) or a feature. */
  code: string;
  /** Short text in the request's language. */
  title: string;
  /** The HTTP status; 0 when no answer came. */
  status: number;
  /** One sentence about this case, or null. */
  detail: string | null;
  /** The request's id, or null when the answer carried none. */
  request_id: string | null;
  /** Fields the registry adds on the top level, such as `reason` or `errors`. */
  extra: Readonly<Record<string, unknown>>;
}

const PROBLEM_MEDIA_TYPE = "application/problem+json";
const KNOWN_FIELDS = new Set([
  "type",
  "title",
  "status",
  "detail",
  "instance",
  "code",
  "request_id",
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Whether an answer declares itself a problem document. */
export function isProblemResponse(response: Response): boolean {
  return (response.headers.get("content-type") ?? "").includes(PROBLEM_MEDIA_TYPE);
}

/**
 * The problem of a failed answer: its body when that is a problem document,
 * else a problem made from the status alone, so every caller handles one shape.
 */
export function toProblem(response: Response, body: unknown): Problem {
  const requestId = response.headers.get("x-request-id");
  if (isProblemResponse(response) && isRecord(body) && typeof body.code === "string") {
    const extra: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(body)) {
      if (!KNOWN_FIELDS.has(key)) extra[key] = value;
    }
    return {
      code: body.code,
      title: typeof body.title === "string" ? body.title : response.statusText,
      status: typeof body.status === "number" ? body.status : response.status,
      detail: typeof body.detail === "string" ? body.detail : null,
      request_id: typeof body.request_id === "string" ? body.request_id : requestId,
      extra,
    };
  }
  return {
    code: response.status === 404 ? "not_found" : "unknown",
    title: `HTTP ${response.status}${response.statusText ? ` ${response.statusText}` : ""}`,
    status: response.status,
    detail: null,
    request_id: requestId,
    extra: {},
  };
}

/** The `reason` of a 503 `not_ready` problem (FT-02 API), or null. */
export function problemReason(problem: Problem): string | null {
  const reason = problem.extra.reason;
  return typeof reason === "string" ? reason : null;
}

/**
 * One invalid value of a 422 `validation_failed` problem (conventions
 * section 2), as `Problem.errors[]` has it. `detail` is the station's English
 * sentence about the value; it may repeat what was sent, so a page names the
 * field by `pointer` and `code` and never shows `detail` as it is.
 */
export type FieldIssue = NonNullable<Schemas["Problem"]["errors"]>[number];

/** The `errors[]` of a 422 problem; empty for any other problem. Entries of another shape are skipped. */
export function problemErrors(problem: Problem): FieldIssue[] {
  const errors = problem.extra.errors;
  if (!Array.isArray(errors)) return [];
  const issues: FieldIssue[] = [];
  for (const entry of errors) {
    if (!isRecord(entry) || typeof entry.pointer !== "string" || typeof entry.code !== "string") {
      continue;
    }
    issues.push({
      pointer: entry.pointer,
      code: entry.code,
      ...(typeof entry.detail === "string" ? { detail: entry.detail } : {}),
    });
  }
  return issues;
}
