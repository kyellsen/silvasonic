// Reactive authentication state for the Station app (ADR-0034).
// Reads `GET /auth/session` when `GET /info` advertises auth methods, tracks
// the current session and user role, and handles calm sign-out / 401 transitions.
import {
  type ApiResult,
  api,
  call,
  isTransient,
  isUnavailable,
  type Schemas,
  setDraftHoldCheck,
  setUnauthenticatedHandler,
} from "#lib/api/client.ts";
import type { Problem } from "#lib/api/problem.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { canPerform, hasRole, isAuthActive, needsSetup, type Role } from "./roles.ts";

export type AuthStatus = "unknown" | "authenticated" | "unauthenticated" | "disabled" | "error";

export type AuthCheckFailure =
  | { kind: "unreachable" }
  | { kind: "problem"; problem: Problem }
  | { kind: "unavailable" };

/** Per-attempt timeout (ms) for `GET /auth/session` (matches `INFO_WAIT_MS`). */
export const AUTH_CHECK_TIMEOUT_MS = 5_000;

/**
 * Bounded retry delays (ms) for transient non-401 failures of `GET /auth/session`.
 * Worst-case bound: 4 attempts × 5,000 ms + (250 + 500 + 1,000) ms = 21,750 ms.
 */
export const AUTH_CHECK_RETRY_DELAYS_MS = [250, 500, 1000] as const;

function isRetryableAuthFailure(result: ApiResult<unknown>): boolean {
  if (result.kind === "unreachable") return true;
  if (result.kind !== "problem") return false;
  return (
    isTransient(result.problem) || result.problem.status >= 500 || result.problem.status === 429
  );
}

class AuthState {
  status = $state<AuthStatus>("unknown");
  session = $state<Schemas["Session"] | null>(null);
  /** Set when an active session was cleared by a 401 response, so `/login` can explain calmly. */
  expired = $state(false);
  /**
   * Set when a write received `401 unauthenticated` while authenticated: keeps
   * the page and draft mounted until the user chooses to sign in again.
   */
  expiredOnWrite = $state(false);
  /** Failure recorded when `GET /auth/session` cannot be resolved after bounded retries. */
  checkError = $state<AuthCheckFailure | null>(null);
  /** Failure recorded when `POST /auth/logout` fails so the UI reports it instead of hiding the session. */
  logoutError = $state<AuthCheckFailure | null>(null);
  #checking: Promise<void> | null = null;
  #run = 0;

  constructor() {
    setUnauthenticatedHandler(({ write }) => this.handleUnauthenticated(write));
    setDraftHoldCheck(() => this.expiredOnWrite);
  }

  /** Whether authentication is active on this station. */
  get active(): boolean {
    return isAuthActive(station.info.data);
  }

  /** Whether the station still requires first-run setup (`POST /setup`). */
  get setupRequired(): boolean {
    return needsSetup(station.info.data);
  }

  /** The signed-in user, or null when unauthenticated or auth is disabled. */
  get user(): Schemas["User"] | null {
    return this.session?.user ?? null;
  }

  /** The signed-in user's role, or null when unauthenticated. */
  get role(): Role | null {
    return this.session?.user.role ?? null;
  }

  /** Whether the current user satisfies at least `required` role. */
  hasRole(required: Role): boolean {
    return hasRole(this.role, required);
  }

  /** Whether the current user may perform a write or admin operation. */
  can(required: "operator" | "admin"): boolean {
    return canPerform(required, this.session, station.info.data);
  }

  /** Probes `GET /auth/session` when auth is active. Deduplicates concurrent checks. */
  async check(force = false): Promise<void> {
    if (!force && this.#checking) return this.#checking;
    const runId = ++this.#run;
    const info = station.info.data;
    if (needsSetup(info)) {
      this.session = null;
      this.checkError = null;
      this.expiredOnWrite = false;
      this.status = "unauthenticated";
      return;
    }
    if (!isAuthActive(info)) {
      this.session = null;
      this.checkError = null;
      this.expiredOnWrite = false;
      this.status = "disabled";
      return;
    }
    const run = (async () => {
      for (let attempt = 0; ; attempt += 1) {
        const result = await call(
          api.GET("/auth/session", { signal: AbortSignal.timeout(AUTH_CHECK_TIMEOUT_MS) }),
        );
        if (runId !== this.#run) return;
        if (result.kind === "ok") {
          this.session = result.data;
          this.checkError = null;
          this.status = "authenticated";
          this.expired = false;
          this.expiredOnWrite = false;
          return;
        }
        if (result.kind === "problem") {
          if (result.problem.status === 401 || result.problem.code === "unauthenticated") {
            this.session = null;
            this.checkError = null;
            this.status = "unauthenticated";
            return;
          }
          if (isUnavailable(result.problem)) {
            this.session = null;
            this.checkError = { kind: "unavailable" };
            this.status = "error";
            return;
          }
        }
        const delayMs = AUTH_CHECK_RETRY_DELAYS_MS[attempt];
        if (isRetryableAuthFailure(result) && delayMs !== undefined) {
          await new Promise((resolve) => setTimeout(resolve, delayMs));
          if (runId !== this.#run) return;
          continue;
        }
        this.session = null;
        this.checkError =
          result.kind === "unreachable"
            ? { kind: "unreachable" }
            : { kind: "problem", problem: result.problem };
        this.status = "error";
        return;
      }
    })();
    this.#checking = run;
    try {
      await run;
    } finally {
      if (this.#checking === run) this.#checking = null;
    }
  }

  /** Clears a previous auth check failure and probes `GET /auth/session` again. */
  async retry(): Promise<void> {
    this.checkError = null;
    this.status = "unknown";
    await this.check(true);
  }

  /** Stores a freshly established session (after login or setup). */
  setSession(next: Schemas["Session"]): void {
    this.#run += 1;
    this.session = next;
    this.checkError = null;
    this.logoutError = null;
    this.status = "authenticated";
    this.expired = false;
    this.expiredOnWrite = false;
  }

  /** Clears the local session state. */
  clearSession(markExpired = false): void {
    this.#run += 1;
    this.session = null;
    this.checkError = null;
    this.logoutError = null;
    this.expired = markExpired;
    this.expiredOnWrite = false;
    this.status = isAuthActive(station.info.data) ? "unauthenticated" : "disabled";
  }

  /** Dismisses a previously reported sign-out failure notice. */
  dismissLogoutError(): void {
    this.logoutError = null;
  }

  /** Leaves the draft-preserving write-expired state and moves to `/login`. */
  beginReauth(): void {
    this.clearSession(true);
  }

  /**
   * Called by the API client when a request receives `401 unauthenticated`.
   * A 401 on a write keeps the page mounted so the user's draft is preserved
   * until they choose to sign in; a 401 on a read keeps the immediate redirect
   * unless a write is already holding a draft on screen.
   */
  handleUnauthenticated(fromWrite = false): void {
    if (!isAuthActive(station.info.data)) return;
    if (fromWrite && this.session !== null) {
      this.expired = true;
      this.expiredOnWrite = true;
      return;
    }
    if (this.expiredOnWrite) return;
    this.#run += 1;
    const hadSession = this.session !== null;
    this.session = null;
    this.checkError = null;
    this.status = "unauthenticated";
    if (hadSession) this.expired = true;
  }

  /**
   * Ends the current session on the station; keeps local state and reports
   * failure when the request failed (unreachable or 5xx) so the UI never shows
   * the login page as if the server cookie were gone.
   */
  async logout(): Promise<boolean> {
    this.logoutError = null;
    const result = await call(api.POST("/auth/logout"));
    if (result.kind === "ok" || (result.kind === "problem" && result.problem.status === 401)) {
      this.clearSession(false);
      return true;
    }
    this.logoutError =
      result.kind === "unreachable"
        ? { kind: "unreachable" }
        : { kind: "problem", problem: result.problem };
    return false;
  }
}

/** The app's one authentication state. */
export const auth = new AuthState();
