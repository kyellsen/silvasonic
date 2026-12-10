// Station authentication, first-run setup, role-aware gating, account
// security (password, sessions, API tokens), users CRUD, and audit log
// (ADR-0034).
import { expect, type Page, test } from "@playwright/test";
import { onPhone, playBack, recorded, type Schemas } from "./api.ts";

const ADMIN_USER: Schemas["User"] = {
  id: "00000000-0000-4000-8000-000000000010",
  username: "alice",
  display_name: "Alice Admin",
  role: "admin",
  active: true,
  language: "en",
  totp_enabled: false,
  created_at: "2026-12-01T10:00:00Z",
  last_login_at: "2026-12-09T09:00:00Z",
};

const VIEWER_USER: Schemas["User"] = {
  id: "00000000-0000-4000-8000-000000000011",
  username: "bob",
  display_name: "Bob Viewer",
  role: "viewer",
  active: true,
  language: "de",
  totp_enabled: false,
  created_at: "2026-12-02T10:00:00Z",
  last_login_at: null,
};

function makeSession(
  user: Schemas["User"],
  id = "00000000-0000-4000-8000-000000000100",
): Schemas["Session"] {
  return {
    id,
    user,
    auth_method: "password",
    created_at: "2026-12-09T09:00:00Z",
    last_used_at: "2026-12-09T11:30:00Z",
    expires_at: "2026-12-23T09:00:00Z",
    current: true,
    client: { user_agent: "Firefox 132 on Linux", ip: "198.51.100.42" },
  };
}

function problemJson(status: number, code: string, title: string) {
  return {
    status,
    contentType: "application/problem+json",
    body: JSON.stringify({
      type: `https://docs.silvasonic.de/api/problems#${code}`,
      title,
      status,
      code,
    }),
  };
}

async function setupAuthPlayback(
  page: Page,
  options: {
    setupRequired?: boolean;
    session?: Schemas["Session"] | null;
    writesEnabled?: boolean;
    ticking?: boolean;
    also?: Record<string, unknown>;
  } = {},
) {
  let setupRequired = options.setupRequired ?? false;
  let currentSession: Schemas["Session"] | null = options.session ?? null;

  await playBack(page, options.also ?? {}, { ticking: options.ticking ?? false });

  await page.route("**/api/v1/info", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        ...recorded.info,
        setup_required: setupRequired,
        auth_methods: ["password"],
        writes_enabled: options.writesEnabled ?? true,
      }),
    });
  });

  await page.route("**/api/v1/auth/session", async (route) => {
    if (!currentSession) {
      await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(currentSession),
    });
  });

  return {
    setSetupRequired(value: boolean) {
      setupRequired = value;
    },
    setSession(value: Schemas["Session"] | null) {
      currentSession = value;
    },
  };
}

test("first-run setup wizard claims a fresh station with CSRF header", async ({ page }) => {
  const state = await setupAuthPlayback(page, { setupRequired: true, session: null });
  let csrfHeader: string | null = null;
  let postedBody: Record<string, unknown> | null = null;

  await page.route("**/api/v1/setup", async (route) => {
    csrfHeader = route.request().headers()["x-silvasonic-csrf"] ?? null;
    postedBody = route.request().postDataJSON() as Record<string, unknown>;
    const session = makeSession(ADMIN_USER);
    state.setSetupRequired(false);
    state.setSession(session);
    await route.fulfill({
      status: 201,
      contentType: "application/json",
      body: JSON.stringify(session),
    });
  });

  await page.goto("/");
  await expect(page).toHaveURL(/\/setup$/);
  await expect(page.getByTestId("setup-form")).toBeVisible();

  await page.getByTestId("setup-code").fill("ABCD-1234-EFGH-5678");
  await page.getByTestId("setup-username").fill("alice");
  await page.getByTestId("setup-password").fill("short");
  await page.getByTestId("setup-confirm-password").fill("short");
  await page.getByTestId("setup-submit").click();
  await expect(page.getByTestId("setup-password-error")).toBeVisible();

  await page.getByTestId("setup-password").fill("correct-horse-battery");
  await page.getByTestId("setup-confirm-password").fill("correct-horse-battery");
  await page.getByTestId("setup-station-name").fill("Meadow North");
  await page.getByTestId("setup-submit").click();

  await expect(page).toHaveURL(/\/$/);
  expect(csrfHeader).toBe("1");
  expect(postedBody).toEqual({
    setup_code: "ABCD-1234-EFGH-5678",
    admin: { username: "alice", password: "correct-horse-battery" },
    station: { name: "Meadow North" },
  });
});

test("unauthenticated browser redirects calmly to login and signs in and out", async ({
  page,
}, testInfo) => {
  const state = await setupAuthPlayback(page, { session: null });
  let loginCsrf: string | null = null;
  let logoutCsrf: string | null = null;

  await page.route("**/api/v1/auth/login", async (route) => {
    loginCsrf = route.request().headers()["x-silvasonic-csrf"] ?? null;
    const body = route.request().postDataJSON() as { username: string; password: string };
    if (body.password !== "correct-horse-battery") {
      await route.fulfill(problemJson(401, "invalid_credentials", "Invalid credentials"));
      return;
    }
    const session = makeSession(ADMIN_USER);
    state.setSession(session);
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(session),
    });
  });

  await page.route("**/api/v1/auth/logout", async (route) => {
    logoutCsrf = route.request().headers()["x-silvasonic-csrf"] ?? null;
    state.setSession(null);
    await route.fulfill({ status: 204 });
  });

  await page.goto("/settings");
  await expect(page).toHaveURL(/\/login\?next=%2Fsettings/);

  await page.getByTestId("login-username").fill("alice");
  await page.getByTestId("login-password").fill("wrong-password");
  await page.getByTestId("login-submit").click();
  await expect(page.getByTestId("login-error")).toBeVisible();

  await page.getByTestId("login-password").fill("correct-horse-battery");
  await page.getByTestId("login-submit").click();
  await expect(page).toHaveURL(/\/settings$/);
  expect(loginCsrf).toBe("1");

  if (!onPhone(testInfo.project.name)) {
    await page.getByTestId("account-menu-trigger").click();
    await expect(page.getByTestId("account-menu-role")).toContainText("Admin");
    await page.getByTestId("account-menu-logout").click();
    await expect(page).toHaveURL(/\/login$/);
    expect(logoutCsrf).toBe("1");
  }
});

test("viewer role hides admin navigation and locks station settings", async ({
  page,
}, testInfo) => {
  await setupAuthPlayback(page, { session: makeSession(VIEWER_USER), writesEnabled: true });

  await page.goto("/settings");
  await expect(page.getByTestId("station-locked")).toBeVisible();
  await expect(page.getByTestId("station-save")).toHaveCount(0);

  if (!onPhone(testInfo.project.name)) {
    await expect(page.getByTestId("menu").getByRole("link", { name: "Users" })).toHaveCount(0);
    await expect(page.getByTestId("menu").getByRole("link", { name: "Audit log" })).toHaveCount(0);
    await expect(page.getByTestId("menu").getByRole("link", { name: "Account" })).toBeVisible();
  }
});

test("account security manages password, active sessions, and API tokens", async ({ page }) => {
  const current = makeSession(ADMIN_USER, "00000000-0000-4000-8000-000000000100");
  const other: Schemas["Session"] = {
    ...makeSession(ADMIN_USER, "00000000-0000-4000-8000-000000000101"),
    current: false,
    client: { user_agent: "Safari on iOS", ip: "198.51.100.99" },
  };
  const stationToken: Schemas["ApiToken"] = {
    id: "00000000-0000-4000-8000-000000000200",
    name: "fleet-agent",
    role: "viewer",
    token_prefix: "sst_0001",
    owner_id: null,
    scopes: ["read"],
    created_at: "2026-12-01T10:00:00Z",
    expires_at: null,
    last_used_at: "2026-12-09T11:55:00Z",
  };
  let sessions: Schemas["Session"][] = [current, other];
  let tokens: Schemas["ApiToken"][] = [];
  const createBodies: Schemas["ApiTokenCreate"][] = [];

  await setupAuthPlayback(page, { session: current });

  await page.route("**/api/v1/auth/password", async (route) => {
    sessions = [current];
    await route.fulfill({ status: 204 });
  });

  await page.route("**/api/v1/auth/sessions", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ items: sessions, next_cursor: null }),
    });
  });

  await page.route("**/api/v1/auth/sessions/*", async (route) => {
    const id = route.request().url().split("/").pop();
    sessions = sessions.filter((s) => s.id !== id);
    await route.fulfill({ status: 204 });
  });

  await page.route("**/api/v1/auth/tokens**", async (route) => {
    const method = route.request().method();
    if (method === "GET") {
      const owner = new URL(route.request().url()).searchParams.get("owner") ?? "me";
      const items = owner === "all" ? [...tokens, stationToken] : tokens;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items, next_cursor: null }),
      });
      return;
    }
    if (method === "POST") {
      const body = route.request().postDataJSON() as Schemas["ApiTokenCreate"];
      createBodies.push(body);
      const created: Schemas["ApiTokenCreated"] = {
        id: `00000000-0000-4000-8000-00000000020${createBodies.length}`,
        name: body.name,
        role: body.role,
        token_prefix: "sst_9a4c",
        owner_id: ADMIN_USER.id,
        scopes: body.scopes ?? null,
        created_at: "2026-12-09T12:00:00Z",
        expires_at: body.expires_at ?? null,
        last_used_at: null,
        token: "sst_9a4c_super_secret_token_value_123456",
      };
      tokens = [...tokens, created];
      await route.fulfill({
        status: 201,
        contentType: "application/json",
        body: JSON.stringify(created),
      });
      return;
    }
    if (method === "DELETE") {
      const id = route.request().url().split("/").pop();
      tokens = tokens.filter((t) => t.id !== id);
      await route.fulfill({ status: 204 });
    }
  });

  await page.goto("/account");
  await expect(page.getByTestId("session-row")).toHaveCount(2);

  // Revoke secondary session asks first with ConfirmDialog; cancelling leaves it intact.
  await page.getByTestId("session-row").nth(1).getByTestId("session-revoke").click();
  const sessionDialog = page.getByTestId("confirm");
  await expect(sessionDialog).toBeVisible();
  await sessionDialog.getByRole("button", { name: "Cancel" }).click();
  await expect(sessionDialog).toHaveCount(0);
  await expect(page.getByTestId("session-row")).toHaveCount(2);

  await page.getByTestId("session-row").nth(1).getByTestId("session-revoke").click();
  await expect(sessionDialog).toBeVisible();
  await expect(sessionDialog.getByTestId("confirm-action")).toBeEnabled();
  await sessionDialog.getByTestId("confirm-action").click();
  await expect(page.getByTestId("session-row")).toHaveCount(1);

  // Change password
  await page.getByTestId("password-current").fill("old-password-123");
  await page.getByTestId("password-new").fill("brand-new-password-456");
  await page.getByTestId("password-confirm").fill("brand-new-password-456");
  await page.getByTestId("password-submit").click();
  await expect(page.getByTestId("password-notice")).toContainText("Password changed");

  // Create read-only API token and see one-time secret banner
  await page.getByTestId("token-name-input").fill("Home Assistant");
  await page.getByTestId("token-role-select").selectOption("operator");
  await page.getByTestId("token-readonly-checkbox").check();
  await page.getByTestId("token-create-submit").click();
  await expect(page.getByTestId("token-secret")).toHaveText(
    "sst_9a4c_super_secret_token_value_123456",
  );
  expect(createBodies).toHaveLength(1);
  expect(createBodies[0]?.role).toBe("operator");
  expect(createBodies[0]?.scopes).toEqual(["read"]);
  const personalRow = page.locator('[data-token-id="00000000-0000-4000-8000-000000000201"]');
  await expect(page.getByTestId("token-row")).toHaveCount(1);
  await expect(personalRow.getByTestId("token-readonly-badge")).toBeVisible();
  await expect(personalRow.getByTestId("token-station-badge")).toHaveCount(0);
  await expect(personalRow.getByTestId("token-revoke")).toHaveCount(1);

  // Admin "All tokens" view displays station-owned tokens with no Revoke button.
  await page.getByTestId("tokens-owner-all").click();
  await expect(page.getByTestId("token-row")).toHaveCount(2);
  const stationRow = page.locator('[data-token-id="00000000-0000-4000-8000-000000000200"]');
  await expect(stationRow.getByTestId("token-station-badge")).toBeVisible();
  await expect(stationRow.getByTestId("token-readonly-badge")).toBeVisible();
  await expect(stationRow.getByTestId("token-revoke")).toHaveCount(0);

  await page.getByTestId("tokens-owner-me").click();
  await expect(page.getByTestId("token-row")).toHaveCount(1);

  // Revoke personal API token asks first with ConfirmDialog; cancelling leaves it intact.
  await page.getByTestId("token-revoke").click();
  const tokenDialog = page.getByTestId("confirm");
  await expect(tokenDialog).toBeVisible();
  await tokenDialog.getByRole("button", { name: "Cancel" }).click();
  await expect(tokenDialog).toHaveCount(0);
  await expect(page.getByTestId("token-row")).toHaveCount(1);

  await page.getByTestId("token-revoke").click();
  await expect(tokenDialog).toBeVisible();
  await expect(tokenDialog.getByTestId("confirm-action")).toBeEnabled();
  await tokenDialog.getByTestId("confirm-action").click();
  await expect(page.getByTestId("tokens-none")).toBeVisible();

  // Creating a token without the read-only toggle omits/nulls scopes and renders no read-only badge.
  await page.getByTestId("token-name-input").fill("Backup script");
  await page.getByTestId("token-readonly-checkbox").uncheck();
  await page.getByTestId("token-create-submit").click();
  expect(createBodies).toHaveLength(2);
  expect(createBodies[1]?.scopes ?? null).toBeNull();
  const fullRow = page.locator('[data-token-id="00000000-0000-4000-8000-000000000202"]');
  await expect(fullRow).toBeVisible();
  await expect(fullRow.getByTestId("token-readonly-badge")).toHaveCount(0);
});

test("changing the password reloads sessions once without looping", async ({ page }) => {
  const current: Schemas["Session"] = {
    ...makeSession(ADMIN_USER, "00000000-0000-4000-8000-000000000100"),
    client: { user_agent: "Firefox 132 on Linux", ip: "198.51.100.10" },
  };
  let sessionReads = 0;
  const pageErrors: string[] = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));

  await setupAuthPlayback(page, { session: current });

  await page.route("**/api/v1/auth/password", async (route) => {
    await route.fulfill({ status: 204 });
  });

  await page.route("**/api/v1/auth/sessions", async (route) => {
    if (route.request().method() === "GET") sessionReads += 1;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ items: [current], next_cursor: null }),
    });
  });

  await page.route("**/api/v1/auth/tokens**", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ items: [], next_cursor: null }),
    });
  });

  await page.goto("/account");
  await expect(page.getByTestId("session-row")).toHaveCount(1);
  expect(sessionReads).toBe(1);

  await page.getByTestId("password-current").fill("old-password-123");
  await page.getByTestId("password-new").fill("brand-new-password-456");
  await page.getByTestId("password-confirm").fill("brand-new-password-456");
  await page.getByTestId("password-submit").click();
  await expect(page.getByTestId("password-notice")).toContainText("Password changed");

  // Wait 5 s after the password change: a reactive loop in SessionsPanel keeps
  // re-requesting GET /api/v1/auth/sessions on every round trip instead of
  // stopping after the initial mount read and one post-change reload.
  await page.waitForTimeout(5_000);
  expect(pageErrors).toEqual([]);
  expect(sessionReads).toBeLessThanOrEqual(2);
});

test("admin manages users and views filtered audit log", async ({ page }) => {
  let usersList: Schemas["User"][] = [ADMIN_USER, VIEWER_USER];

  await setupAuthPlayback(page, { session: makeSession(ADMIN_USER) });

  await page.route("**/api/v1/users", async (route) => {
    if (route.request().method() === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: usersList, next_cursor: null }),
      });
      return;
    }
    if (route.request().method() === "POST") {
      const body = route.request().postDataJSON() as Schemas["UserCreate"];
      const created: Schemas["User"] = {
        id: "00000000-0000-4000-8000-000000000012",
        username: body.username,
        display_name: body.display_name ?? null,
        role: body.role,
        active: true,
        language: body.language ?? null,
        totp_enabled: false,
        created_at: "2026-12-09T12:00:00Z",
        last_login_at: null,
      };
      usersList = [...usersList, created];
      await route.fulfill({
        status: 201,
        contentType: "application/json",
        body: JSON.stringify(created),
      });
    }
  });

  await page.route("**/api/v1/users/*", async (route) => {
    const id = route.request().url().split("/").pop();
    if (route.request().method() === "PATCH") {
      if (id === ADMIN_USER.id) {
        await route.fulfill(problemJson(409, "conflict", "Cannot demote the last active admin"));
        return;
      }
      const patch = route.request().postDataJSON() as Schemas["UserUpdate"];
      usersList = usersList.map((u) => (u.id === id ? { ...u, ...patch } : u));
      const updated = usersList.find((u) => u.id === id);
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(updated),
      });
      return;
    }
    if (route.request().method() === "DELETE") {
      usersList = usersList.filter((u) => u.id !== id);
      await route.fulfill({ status: 204 });
    }
  });

  const auditItems: Schemas["AuditEntry"][] = [
    {
      id: "00000000-0000-4000-8000-000000000301",
      time: "2026-12-09T11:55:00Z",
      actor: { type: "user", id: ADMIN_USER.id, name: "alice" },
      action: "user.created",
      target: { type: "user", id: "00000000-0000-4000-8000-000000000012" },
      outcome: "success",
      client_ip: "198.51.100.42",
      changes: { role: "operator" },
    },
    {
      id: "00000000-0000-4000-8000-000000000302",
      time: "2026-12-09T11:50:00Z",
      actor: { type: "user", id: null, name: "unknown" },
      action: "auth.login_failed",
      target: null,
      outcome: "failed",
      client_ip: "198.51.100.88",
      changes: null,
    },
  ];

  await page.route("**/api/v1/audit-log**", async (route) => {
    const url = new URL(route.request().url());
    const actionPrefix = url.searchParams.get("action") ?? "";
    const filtered = actionPrefix
      ? auditItems.filter((item) => item.action.startsWith(actionPrefix))
      : auditItems;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ items: filtered, next_cursor: null }),
    });
  });

  // Users CRUD
  await page.goto("/users");
  await expect(page.getByTestId("user-row")).toHaveCount(2);

  await page.getByTestId("user-create-username").fill("carol");
  await page.getByTestId("user-create-role").selectOption("operator");
  await page.getByTestId("user-create-password").fill("carol-strong-pass-123");
  await page.getByTestId("user-create-submit").click();
  await expect(page.getByTestId("user-row")).toHaveCount(3);

  // Edit bob's role to operator
  await page.getByTestId("user-edit-bob").click();
  await page.getByTestId("user-edit-role").selectOption("operator");
  await page.getByTestId("user-edit-save").click();
  await expect(page.getByTestId("users-notice")).toContainText("bob");

  // Delete carol with confirmation dialog
  await page.getByTestId("user-delete-carol").click();
  await page.getByRole("button", { name: "Delete account" }).click();
  await expect(page.getByTestId("user-row")).toHaveCount(2);

  // Audit Log viewer & filter
  await page.goto("/audit-log");
  await expect(page.getByTestId("audit-row")).toHaveCount(2);
  await page.getByTestId("audit-filter-action").fill("user.");
  await page.getByTestId("audit-filter-apply").click();
  await expect(page.getByTestId("audit-row")).toHaveCount(1);
  await expect(page.getByTestId("audit-row").first()).toContainText("user.created");
});

test("auth session check retries transient 503 and renders the shell without reload", async ({
  page,
}) => {
  const session: Schemas["Session"] = {
    ...makeSession(ADMIN_USER),
    client: { user_agent: "Test Browser", ip: "198.51.100.20" },
  };
  let sessionCalls = 0;

  await playBack(page, {
    "/info": {
      ...recorded.info,
      setup_required: false,
      auth_methods: ["password"],
      writes_enabled: true,
    },
  });

  await page.route("**/api/v1/auth/session", async (route) => {
    sessionCalls += 1;
    if (sessionCalls === 1) {
      await route.fulfill(problemJson(503, "database_busy", "Database busy"));
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(session),
    });
  });

  await page.goto("/");
  await expect(page.locator("#main")).toBeVisible();
  await expect(page.getByTestId("auth-loading")).toHaveCount(0);
  expect(sessionCalls).toBe(2);
});

test("auth session check shows an explicit error and retry button when failures persist or endpoint is 404", async ({
  page,
}) => {
  const session: Schemas["Session"] = {
    ...makeSession(ADMIN_USER),
    client: { user_agent: "Test Browser", ip: "198.51.100.21" },
  };
  let mode: "busy" | "not_found" | "ok" = "busy";

  await playBack(page, {
    "/info": {
      ...recorded.info,
      setup_required: false,
      auth_methods: ["password"],
      writes_enabled: true,
    },
  });

  await page.route("**/api/v1/auth/session", async (route) => {
    if (mode === "busy") {
      await route.fulfill(problemJson(503, "database_busy", "Database busy"));
      return;
    }
    if (mode === "not_found") {
      await route.fulfill(problemJson(404, "not_found", "Not Found"));
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(session),
    });
  });

  // Persistent 503 exhausts automatic retries and surfaces a retryable error instead of a spinner.
  await page.goto("/");
  await expect(page.getByTestId("auth-error")).toBeVisible();
  await expect(page.getByTestId("auth-retry")).toBeVisible();
  await expect(page.getByTestId("auth-loading")).toHaveCount(0);

  // Clicking Retry once the backend recovers renders the shell.
  mode = "ok";
  await page.getByTestId("auth-retry").click();
  await expect(page.locator("#main")).toBeVisible();
  await expect(page.getByTestId("auth-error")).toHaveCount(0);

  // 404 mismatch while /info advertises auth also shows an explicit error instead of a spinner.
  mode = "not_found";
  await page.reload();
  await expect(page.getByTestId("auth-error")).toBeVisible();
  await expect(page.getByTestId("auth-retry")).toBeVisible();
  await expect(page.getByTestId("auth-loading")).toHaveCount(0);
});

test("401 on a write keeps the form and draft on screen until the user chooses to sign in", async ({
  page,
}) => {
  const session = makeSession(ADMIN_USER);
  const state = await setupAuthPlayback(page, { session, writesEnabled: true });
  let expired = false;

  await page.route("**/api/v1/station", async (route) => {
    const req = route.request();
    if (req.method() === "PATCH") {
      expired = true;
      state.setSession(null);
      await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
      return;
    }
    if (expired) {
      await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: { ETag: '"s1"' },
      body: JSON.stringify(recorded.station),
    });
  });

  await page.route("**/api/v1/settings/recording", async (route) => {
    if (expired) {
      await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
      return;
    }
    await route.fallback();
  });

  await page.goto("/settings");
  const nameInput = page.getByTestId("station-name");
  await expect(nameInput).toHaveValue(recorded.station.name);

  await nameInput.fill("Unsaved Draft Station");
  await page.getByTestId("station-save").click();

  // The page stays mounted, the draft is kept, and an explicit sign-in action is offered.
  await expect(page).toHaveURL(/\/settings$/);
  await expect(page.getByTestId("station-form")).toBeVisible();
  await expect(nameInput).toHaveValue("Unsaved Draft Station");
  const expiredNotice = page.getByTestId("write-session-expired");
  await expect(expiredNotice).toBeVisible();
  await expect(expiredNotice).toContainText("not saved");

  // A subsequent read answering 401 (e.g. background poll or opening another panel)
  // must not unmount the draft either.
  await page.getByTestId("settings-edit-recording").click();
  await page.waitForTimeout(300);
  await expect(page).toHaveURL(/\/settings$/);
  await expect(nameInput).toHaveValue("Unsaved Draft Station");

  // Navigation to /login happens only on the user's explicit sign-in action.
  await page.getByTestId("write-session-signin").click();
  await expect(page).toHaveURL(/\/login\?next=%2Fsettings/);
  await expect(page.getByTestId("login-expired")).toBeVisible();
});

test("401 on a write keeps polled MicrophoneForm, draft, and sign-in notice across 30 s refreshes", async ({
  page,
}) => {
  const session = makeSession(ADMIN_USER);
  const mic = recorded.microphones.items[0];
  if (!mic) throw new Error("the recording holds no microphone");
  const state = await setupAuthPlayback(page, {
    session,
    writesEnabled: true,
    ticking: true,
  });
  let expired = false;

  await page.route("**/api/v1/microphones", async (route) => {
    if (expired) {
      await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
      return;
    }
    await route.fallback();
  });
  await page.route("**/api/v1/station/status", async (route) => {
    if (expired) {
      await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
      return;
    }
    await route.fallback();
  });
  await page.route("**/api/v1/sync", async (route) => {
    if (expired) {
      await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
      return;
    }
    await route.fallback();
  });
  await page.route("**/api/v1/microphone-profiles", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ items: [], next_cursor: null }),
    });
  });
  await page.route(`**/api/v1/microphones/${mic.id}`, async (route) => {
    if (route.request().method() === "PATCH") {
      expired = true;
      state.setSession(null);
      await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: { ETag: '"m1"' },
      body: JSON.stringify(mic),
    });
  });

  await page.goto("/station");
  await page.getByTestId("microphones").getByRole("button").first().click();
  const nameInput = page.getByTestId("microphone-name");
  await expect(nameInput).toHaveValue(mic.name);

  await nameInput.fill("Unsaved Draft Microphone");
  await page.getByTestId("microphone-save").click();

  await expect(page.getByTestId("microphone-form")).toBeVisible();
  await expect(nameInput).toHaveValue("Unsaved Draft Microphone");
  await expect(page.getByTestId("write-session-expired")).toBeVisible();

  // Periodic 30 s background polls must not drop cached station data or unmount the draft.
  await page.clock.runFor(35_000);
  await expect(page).toHaveURL(/\/station$/);
  await expect(page.getByTestId("microphone-form")).toBeVisible();
  await expect(nameInput).toHaveValue("Unsaved Draft Microphone");
  await expect(page.getByTestId("write-session-expired")).toBeVisible();

  await page.getByTestId("write-session-signin").click();
  await expect(page).toHaveURL(/\/login\?next=%2Fstation/);
  await expect(page.getByTestId("login-expired")).toBeVisible();
});

test("401 on a write keeps polled /station/modules and /settings/network mounted across 30 s refreshes", async ({
  page,
}) => {
  const session = makeSession(ADMIN_USER);
  const moduleItem = {
    id: "bats",
    category: "analysis",
    available: true,
    enabled: false,
    state: "disabled",
    message: null,
    updated_at: "2026-12-05T08:00:00Z",
    activity: {},
  };
  const state = await setupAuthPlayback(page, {
    session,
    writesEnabled: true,
    ticking: true,
    also: {
      "/modules": { items: [moduleItem], next_cursor: null },
      "/network": {
        uplink: {
          type: "ethernet",
          connected_at: "2026-12-05T08:00:00Z",
          ipv4_address: "192.0.2.40",
          metered: false,
        },
        wifi: { enabled: true, country: "DE", access_point_open: false, link: null },
        last_trial: null,
      },
      "/network/wifi/networks": { items: [], next_cursor: null },
    },
  });

  let modulesExpired = false;
  await page.route("**/api/v1/modules", async (route) => {
    if (modulesExpired) {
      await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
      return;
    }
    await route.fallback();
  });
  await page.route("**/api/v1/modules/bats", async (route) => {
    modulesExpired = true;
    state.setSession(null);
    await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
  });

  await page.goto("/station/modules");
  await expect(page.getByTestId("modules")).toBeVisible();
  await page.getByTestId("module-switch").click();
  await expect(page.getByTestId("write-session-expired")).toBeVisible();

  await page.clock.runFor(35_000);
  await expect(page).toHaveURL(/\/station\/modules$/);
  await expect(page.getByTestId("modules")).toBeVisible();
  await expect(page.getByTestId("write-session-expired")).toBeVisible();

  // Now sign back in by restoring the session and verify /settings/network form draft survives 30 s polling.
  let networkExpired = false;
  await page.route("**/api/v1/network", async (route) => {
    if (networkExpired) {
      await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
      return;
    }
    await route.fallback();
  });
  await page.route("**/api/v1/network/wifi/networks", async (route) => {
    if (route.request().method() === "POST") {
      networkExpired = true;
      state.setSession(null);
      await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
      return;
    }
    if (networkExpired) {
      await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
      return;
    }
    await route.fallback();
  });

  state.setSession(session);
  await page.goto("/settings/network");
  await page.getByTestId("network-add").click();
  const ssidInput = page.getByTestId("network-ssid");
  await ssidInput.fill("DraftFieldNet");
  await page.getByTestId("network-open").check();
  await page.getByTestId("network-form-submit").click();

  await expect(page.getByTestId("network-form")).toBeVisible();
  await expect(ssidInput).toHaveValue("DraftFieldNet");
  await expect(page.getByTestId("write-session-expired")).toBeVisible();

  await page.clock.runFor(35_000);
  await expect(page).toHaveURL(/\/settings\/network$/);
  await expect(page.getByTestId("network-form")).toBeVisible();
  await expect(ssidInput).toHaveValue("DraftFieldNet");
  await expect(page.getByTestId("write-session-expired")).toBeVisible();

  await page.getByTestId("write-session-signin").click();
  await expect(page).toHaveURL(/\/login\?next=%2Fsettings%2Fnetwork/);
  await expect(page.getByTestId("login-expired")).toBeVisible();
});

test("401 on a read still redirects to login and explains the ended session", async ({ page }) => {
  const session = makeSession(ADMIN_USER);
  const state = await setupAuthPlayback(page, { session, writesEnabled: true });

  await page.route("**/api/v1/settings/recording", async (route) => {
    state.setSession(null);
    await route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated"));
  });

  await page.goto("/settings");
  await expect(page.getByTestId("station-form")).toBeVisible();

  await page.getByTestId("settings-edit-recording").click();

  await expect(page).toHaveURL(/\/login\?next=%2Fsettings/);
  await expect(page.getByTestId("login-expired")).toBeVisible();
});

test("failed sign-out reports an error and keeps the session instead of showing login", async ({
  page,
}, testInfo) => {
  const session = makeSession(ADMIN_USER);
  const state = await setupAuthPlayback(page, { session, writesEnabled: true });
  let mode: "500" | "unreachable" | "ok" = "500";

  await page.route("**/api/v1/auth/sessions", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ items: [session], next_cursor: null }),
    });
  });
  await page.route("**/api/v1/auth/tokens**", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ items: [], next_cursor: null }),
    });
  });
  await page.route("**/api/v1/auth/logout", async (route) => {
    if (mode === "500") {
      await route.fulfill(problemJson(500, "internal_error", "Internal Server Error"));
      return;
    }
    if (mode === "unreachable") {
      await route.abort();
      return;
    }
    state.setSession(null);
    await route.fulfill({ status: 204 });
  });

  await page.goto("/account");
  await expect(page.getByTestId("account-page")).toBeVisible();

  // 500 server failure keeps the user on /account and reports the failed sign-out.
  await page.getByTestId("account-logout").click();
  await expect(page).toHaveURL(/\/account$/);
  await expect(page.getByTestId("logout-error")).toBeVisible();
  await expect(page.getByTestId("account-page")).toBeVisible();

  // Unreachable server via header account menu (desktop) or account button (phone) also stays signed in.
  mode = "unreachable";
  if (!onPhone(testInfo.project.name)) {
    await page.getByTestId("account-menu-trigger").click();
    await page.getByTestId("account-menu-logout").click();
  } else {
    await page.getByTestId("account-logout").click();
  }
  await expect(page).toHaveURL(/\/account$/);
  await expect(page.getByTestId("logout-error")).toBeVisible();

  // Once sign-out succeeds, the app clears the session and moves to /login.
  mode = "ok";
  await page.getByTestId("account-logout").click();
  await expect(page).toHaveURL(/\/login$/);
  await expect(page.getByTestId("logout-error")).toHaveCount(0);
});
