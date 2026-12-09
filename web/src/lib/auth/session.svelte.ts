// Reactive authentication state for the Station app (ADR-0034).
// Reads `GET /auth/session` when `GET /info` advertises auth methods, tracks
// the current session and user role, and handles calm sign-out / 401 transitions.
import {
  type ApiResult,
  api,
  call,
  isUnavailable,
  type Schemas,
  setUnauthenticatedHandler,
} from "#lib/api/client.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { canPerform, hasRole, isAuthActive, needsSetup, type Role } from "./roles.ts";

export type AuthStatus = "unknown" | "authenticated" | "unauthenticated" | "disabled";

class AuthState {
  status = $state<AuthStatus>("unknown");
  session = $state<Schemas["Session"] | null>(null);
  /** Set when an active session was cleared by a 401 response, so `/login` can explain calmly. */
  expired = $state(false);
  #checking: Promise<void> | null = null;

  constructor() {
    setUnauthenticatedHandler(() => this.handleUnauthenticated());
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
    const info = station.info.data;
    if (needsSetup(info)) {
      this.session = null;
      this.status = "unauthenticated";
      return;
    }
    if (!isAuthActive(info)) {
      this.session = null;
      this.status = "disabled";
      return;
    }
    const run = (async () => {
      const result = await call(api.GET("/auth/session"));
      if (result.kind === "ok") {
        this.session = result.data;
        this.status = "authenticated";
        this.expired = false;
      } else if (result.kind === "problem") {
        if (result.problem.status === 401 || result.problem.code === "unauthenticated") {
          this.session = null;
          this.status = "unauthenticated";
        } else if (isUnavailable(result.problem)) {
          this.session = null;
          this.status = "disabled";
        }
      }
    })();
    this.#checking = run;
    try {
      await run;
    } finally {
      if (this.#checking === run) this.#checking = null;
    }
  }

  /** Stores a freshly established session (after login or setup). */
  setSession(next: Schemas["Session"]): void {
    this.session = next;
    this.status = "authenticated";
    this.expired = false;
  }

  /** Clears the local session state. */
  clearSession(markExpired = false): void {
    this.session = null;
    this.expired = markExpired;
    this.status = isAuthActive(station.info.data) ? "unauthenticated" : "disabled";
  }

  /** Called by the API client when any request receives `401 unauthenticated`. */
  handleUnauthenticated(): void {
    if (!isAuthActive(station.info.data)) return;
    const hadSession = this.session !== null;
    this.session = null;
    this.status = "unauthenticated";
    if (hadSession) this.expired = true;
  }

  /** Ends the current session on the station and clears local state. */
  async logout(): Promise<ApiResult<unknown>> {
    const result = await call(api.POST("/auth/logout"));
    this.clearSession(false);
    return result;
  }
}

/** The app's one authentication state. */
export const auth = new AuthState();
