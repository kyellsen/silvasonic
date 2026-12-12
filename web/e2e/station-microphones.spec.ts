// Station › Microphones (R3): Edit button on each microphone card opens and
// focuses the existing inspector MicrophoneForm (gated by auth.can("operator")),
// and the connection_state filter narrows the page when the station knows more
// than one microphone.
import { expect, type Page, test } from "@playwright/test";
import { asked, onPhone, playBack, recorded, type Schemas } from "./api.ts";

function details(page: Page, phone: boolean) {
  return page.getByTestId(phone ? "inspector-sheet" : "inspector");
}

const [FIRST, SECOND] = recorded.microphones.items as [
  Schemas["Microphone"],
  Schemas["Microphone"],
];

test("edit button on a microphone card opens and focuses the existing inspector form and respects operator access", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);

  // Read-only station: no Edit buttons.
  await playBack(page, { "/info": { ...recorded.info, writes_enabled: false } });
  await page.goto("/station");
  await expect(page.getByTestId("microphone-card")).toHaveCount(2);
  await expect(page.getByTestId("microphone-edit")).toHaveCount(0);

  // Writable station: each card gets an Edit button that opens the existing inspector form.
  await page.unrouteAll();
  await playBack(page, {
    "/info": { ...recorded.info, writes_enabled: true },
    "/microphone-profiles": { items: [], next_cursor: null },
  });
  await page.route(`**/api/v1/microphones/${FIRST.id}`, async (route) => {
    if (route.request().method() === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { ETag: '"mic-v1"' },
        body: JSON.stringify(FIRST),
      });
      return;
    }
    await route.fallback();
  });

  await page.reload();
  const cards = page.getByTestId("microphone-card");
  await expect(cards).toHaveCount(2);
  await expect(page.getByTestId("microphone-edit")).toHaveCount(2);

  // Clicking Edit opens the inspector with the single MicrophoneForm and focuses its first field.
  await cards.first().getByTestId("microphone-edit").click();
  const inspector = details(page, phone);
  await expect(inspector.getByTestId("microphone-form")).toHaveCount(1);
  await expect(page.getByTestId("microphone-form")).toHaveCount(1);
  await expect(inspector.getByTestId("microphone-name")).toBeFocused();

  // Clicking Edit again on desktop while already selected keeps the form open (never toggles off).
  if (!phone) {
    await cards.first().getByTestId("microphone-edit").click();
    await expect(inspector.getByTestId("microphone-form")).toBeVisible();
  }
});

function sessionOf(role: Schemas["Role"]): Schemas["Session"] {
  return {
    id: "00000000-0000-4000-8000-000000000101",
    user: {
      id: "00000000-0000-4000-8000-000000000021",
      username: `station-${role}`,
      display_name: `Station ${role}`,
      role,
      active: true,
      language: "en",
      totp_enabled: false,
      created_at: "2026-12-01T10:00:00Z",
      last_login_at: "2026-12-05T18:00:00Z",
    },
    auth_method: "password",
    created_at: "2026-12-05T09:00:00Z",
    last_used_at: "2026-12-05T18:30:00Z",
    expires_at: "2026-12-19T09:00:00Z",
    current: true,
    client: { user_agent: "Firefox 132 on Linux", ip: "198.51.100.10" },
  };
}

test("edit button stays hidden for a viewer and appears for an operator when auth is active", async ({
  page,
}) => {
  await playBack(page, {
    "/info": {
      ...recorded.info,
      setup_required: false,
      auth_methods: ["password"],
      writes_enabled: true,
    },
    "/auth/session": sessionOf("viewer"),
  });
  await page.goto("/station");
  await expect(page.getByTestId("microphone-card")).toHaveCount(2);
  await expect(page.getByTestId("microphone-edit")).toHaveCount(0);

  await page.unrouteAll();
  await playBack(page, {
    "/info": {
      ...recorded.info,
      setup_required: false,
      auth_methods: ["password"],
      writes_enabled: true,
    },
    "/auth/session": sessionOf("operator"),
  });
  await page.reload();
  await expect(page.getByTestId("microphone-card")).toHaveCount(2);
  await expect(page.getByTestId("microphone-edit")).toHaveCount(2);
});

test("connection_state filter narrows microphones via the API and is hidden for a single microphone", async ({
  page,
}) => {
  const mixed: Schemas["MicrophonePage"] = {
    items: [
      { ...FIRST, connection_state: "connected" },
      { ...SECOND, connection_state: "disconnected" },
    ],
    next_cursor: null,
  };
  await playBack(page, { "/microphones": mixed });
  await page.goto("/station");
  await expect(page.getByTestId("microphone-card")).toHaveCount(2);

  const filter = page.getByTestId("filter-connection");
  await expect(filter).toBeVisible();

  const connectedReq = asked(page, "/microphones", { connection_state: "connected" });
  await filter.selectOption("connected");
  await connectedReq;
  await expect(page).toHaveURL(/[?&]connection=connected\b/);
  await expect(page.getByTestId("microphone-card")).toHaveCount(1);
  await expect(page.getByTestId("microphone-card").first()).toContainText(FIRST.name);

  // Reload reproduces the filtered view from the URL.
  const reloadReq = asked(page, "/microphones", { connection_state: "connected" });
  await page.reload();
  await reloadReq;
  await expect(filter).toHaveValue("connected");
  await expect(page.getByTestId("microphone-card")).toHaveCount(1);

  // Back to all shows both microphones again.
  await filter.selectOption("all");
  await expect(page).not.toHaveURL(/[?&]connection=/);
  await expect(page.getByTestId("microphone-card")).toHaveCount(2);

  // A station with only one microphone hides the connection filter.
  await page.unrouteAll();
  await playBack(page, { "/microphones": { items: [FIRST], next_cursor: null } });
  await page.goto("/station");
  await expect(page.getByTestId("microphone-card")).toHaveCount(1);
  await expect(page.getByTestId("filter-connection")).toHaveCount(0);
});
