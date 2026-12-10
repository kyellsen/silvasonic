// Shared fixtures for phone layout and touch-target specs (WP-G3).
// Built from the recorded Station API and Fleet Console answers plus neutral
// RFC 5737 placeholders (no real hosts, addresses or personal names).
import { expect, type Page } from "@playwright/test";
import { PICTURE, playBack, recorded, type Schemas } from "./api.ts";
import { fleet, healthy } from "./fleet.ts";
import { deleted, reported, uploads } from "./reported.ts";

export interface RouteCase {
  name: string;
  url: string;
  setup: (page: Page) => Promise<void>;
  ready: (page: Page) => Promise<void>;
}

const ADMIN_USER: Schemas["User"] = {
  id: "00000000-0000-4000-8000-000000000010",
  username: "station-admin",
  display_name: "Station Admin",
  role: "admin",
  active: true,
  language: "de",
  totp_enabled: false,
  created_at: "2026-12-01T10:00:00Z",
  last_login_at: "2026-12-05T18:00:00Z",
};

const VIEWER_USER: Schemas["User"] = {
  id: "00000000-0000-4000-8000-000000000011",
  username: "guest-viewer",
  display_name: "Field Viewer",
  role: "viewer",
  active: true,
  language: "de",
  totp_enabled: false,
  created_at: "2026-12-02T10:00:00Z",
  last_login_at: null,
};

function makeSession(user: Schemas["User"]): Schemas["Session"] {
  return {
    id: "00000000-0000-4000-8000-000000000100",
    user,
    auth_method: "password",
    created_at: "2026-12-05T09:00:00Z",
    last_used_at: "2026-12-05T18:30:00Z",
    expires_at: "2026-12-19T09:00:00Z",
    current: true,
    client: { user_agent: "Firefox 132 on Linux", ip: "198.51.100.10" },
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

export const STATION_WITH_META: Schemas["Station"] = {
  ...recorded.station,
  name: "Garten Nord",
  location: { latitude: 52.52, longitude: 13.405, elevation_m: null },
  timezone: "Europe/Berlin",
  hardware: {
    model: "Raspberry Pi 5 Model B",
    architecture: "aarch64",
    serial_number: "00000000deadbeef",
  },
};

export const ACTIVE_ALERTS: Schemas["AlertPage"] = {
  items: [
    {
      id: "270c9a53-e930-52cb-b2eb-994272c73bf8",
      code: "recording.stalled",
      severity: "critical",
      state: "active",
      subject: { type: "microphone", id: recorded.microphones.items[1]?.id ?? "" },
      params: {},
      raised_at: "2026-12-05T18:10:00Z",
    },
  ],
  next_cursor: null,
};

const CONFIDENCE: Schemas["DetectionConfidence"] = {
  items: Array.from({ length: 10 }, (_, band) => ({
    confidence_from: band / 10,
    confidence_to: (band + 1) / 10,
    detection_count: band >= 5 ? (10 - band) * 14 : 0,
  })),
};

const MODULES_FULL: Schemas["ModulePage"] = {
  items: [
    {
      id: "birdnet",
      category: "analysis",
      available: true,
      enabled: true,
      state: "running",
      message: null,
      updated_at: "2026-12-05T18:40:00Z",
      activity: { pending_count: 10, processed_count: 240, error_count: 0 },
    },
    {
      id: "bats",
      category: "analysis",
      available: true,
      enabled: false,
      state: "disabled",
      message: null,
      updated_at: "2026-12-05T08:00:00Z",
      activity: {},
    },
  ],
  next_cursor: null,
};

const LOG_LINES: Schemas["LogLine"][] = [
  {
    time: "2026-12-05T18:48:10Z",
    component_id: "birdnet",
    level: "warning",
    message: "analysed 12 recordings",
    fields: {},
  },
];

const NET_HOME: Schemas["KnownWifiNetwork"] = {
  id: "home-1",
  ssid: "Station-WiFi",
  hidden: false,
  priority: 10,
  has_password: true,
  active: true,
};

const NET_STATUS: Schemas["NetworkStatus"] = {
  uplink: {
    type: "ethernet",
    connected_at: "2026-12-05T08:00:00Z",
    ipv4_address: "198.51.100.40",
    metered: false,
  },
  wifi: {
    enabled: true,
    country: "DE",
    access_point_open: false,
    link: {
      network_id: NET_HOME.id,
      ssid: NET_HOME.ssid,
      connected_at: "2026-12-05T08:01:00Z",
      signal_percent: 64,
      band: "5ghz",
      link_rate_bits_per_s: 144_400_000,
    },
  },
  last_trial: null,
};

export const MICS_WITH_CAPTURE: Schemas["MicrophonePage"] = {
  ...reported["/microphones"],
  items: reported["/microphones"].items.map((mic, i) => ({
    ...mic,
    capture:
      i === 0
        ? {
            sample_rate_hz: 384_000,
            channels: 1,
            sample_format: "S16LE",
            segment_duration_s: 15,
            raw_enabled: true,
            processed_enabled: true,
            gain_db: 6,
          }
        : {
            sample_rate_hz: 48_000,
            channels: 1,
            sample_format: "S16LE",
            segment_duration_s: 60,
            raw_enabled: true,
            processed_enabled: false,
            gain_db: 0,
          },
  })),
};

const RECORDING_WITH_DET = recorded.recordings.today.items.find((item) =>
  recorded.detections.today.items.some((d) => d.recording_id === item.id),
) as Schemas["Recording"];
const REC_DET_1 = recorded.detections.today.items.find(
  (d) => d.recording_id === RECORDING_WITH_DET.id,
) as Schemas["Detection"];

function makeWav(seconds: number, rate = 8_000): Buffer {
  const samples = Math.round(seconds * rate);
  const data = Buffer.alloc(samples * 2);
  const head = Buffer.alloc(44);
  head.write("RIFF", 0);
  head.writeUInt32LE(36 + data.length, 4);
  head.write("WAVEfmt ", 8);
  head.writeUInt32LE(16, 16);
  head.writeUInt16LE(1, 20);
  head.writeUInt16LE(1, 22);
  head.writeUInt32LE(rate, 24);
  head.writeUInt32LE(rate * 2, 28);
  head.writeUInt16LE(2, 32);
  head.writeUInt16LE(16, 34);
  head.write("data", 36);
  head.writeUInt32LE(data.length, 40);
  return Buffer.concat([head, data]);
}
const WAV_AUDIO = makeWav(RECORDING_WITH_DET.duration_s);

async function setupSignedIn(page: Page): Promise<void> {
  await playBack(page, {
    ...reported,
    "/info": {
      ...recorded.info,
      setup_required: false,
      auth_methods: ["password"],
      writes_enabled: true,
      capabilities: [...recorded.info.capabilities, "weather"],
    },
    "/station": STATION_WITH_META,
    "/alerts": ACTIVE_ALERTS,
  });
  const current = makeSession(ADMIN_USER);
  await page.route("**/api/v1/auth/session", (route) => route.fulfill({ json: current }));
  await page.route("**/api/v1/auth/sessions", (route) =>
    route.fulfill({ json: { items: [current], next_cursor: null } }),
  );
}

/** Every route of the station app and fleet console, in its default state. */
export const ALL_ROUTES: RouteCase[] = [
  {
    name: "overview",
    url: "/?range=season",
    setup: async (page) => {
      await playBack(page, {
        ...reported,
        "/alerts": ACTIVE_ALERTS,
        "/species/bubo-bubo/image": PICTURE,
      });
    },
    ready: async (page) => {
      await expect(page.getByTestId("tile-detections")).toBeVisible();
    },
  },
  {
    name: "discover",
    url: "/discover?range=season",
    setup: async (page) => {
      await playBack(page, reported);
    },
    ready: async (page) => {
      await expect(page.getByTestId("discover-detections")).toBeVisible();
    },
  },
  {
    name: "discover-species",
    url: "/discover/species?range=season",
    setup: async (page) => {
      await playBack(page, reported);
    },
    ready: async (page) => {
      await expect(page.getByTestId("species-grid")).toBeVisible();
    },
  },
  {
    name: "discover-species-detail",
    url: `/discover/species/${recorded.portrait.id}?range=season`,
    setup: async (page) => {
      const portrait = {
        ...recorded.portrait,
        image_url: `/api/v1/species/${recorded.portrait.id}/image`,
        reference_url: "https://example.org/species",
      };
      await playBack(page, {
        ...reported,
        [`/species/${portrait.id}`]: portrait,
        [`/species/${portrait.id}/image`]: PICTURE,
      });
    },
    ready: async (page) => {
      await expect(page.getByTestId("species-portrait")).toBeVisible();
    },
  },
  {
    name: "discover-statistics",
    url: "/discover/statistics?range=season",
    setup: async (page) => {
      await playBack(page, { ...reported, "/stats/detections/confidence": CONFIDENCE });
    },
    ready: async (page) => {
      await expect(page.getByTestId("discover-statistics")).toBeVisible();
    },
  },
  {
    name: "timeline",
    url: "/timeline",
    setup: async (page) => {
      await playBack(page, {
        ...reported,
        "/stats/recordings/coverage": recorded.coverage.today,
      });
    },
    ready: async (page) => {
      await expect(page.getByTestId("coverage-grid")).toBeVisible();
      await expect(page.getByTestId("timeline-recordings")).toBeVisible();
    },
  },
  {
    name: "recording-detail",
    url: `/timeline/recordings/${RECORDING_WITH_DET.id}`,
    setup: async (page) => {
      await playBack(page, {
        ...reported,
        [`/recordings/${RECORDING_WITH_DET.id}`]: RECORDING_WITH_DET,
        "/detections": { items: [REC_DET_1], next_cursor: null },
      });
      await page.route("**/api/v1/recordings/*/audio*", (route) =>
        route.fulfill({ status: 200, contentType: "audio/wav", body: WAV_AUDIO }),
      );
    },
    ready: async (page) => {
      await expect(page.getByTestId("recording-page")).toBeVisible();
    },
  },
  {
    name: "live",
    url: "/live",
    setup: async (page) => {
      await playBack(page, reported);
    },
    ready: async (page) => {
      await expect(page.getByTestId("coming-page")).toBeVisible();
    },
  },
  {
    name: "environment",
    url: "/environment",
    setup: async (page) => {
      await playBack(page, {
        ...reported,
        "/info": {
          ...recorded.info,
          capabilities: [...recorded.info.capabilities, "weather"],
        },
      });
    },
    ready: async (page) => {
      await expect(page.getByTestId("coming-page")).toBeVisible();
    },
  },
  {
    name: "station",
    url: "/station",
    setup: async (page) => {
      await playBack(page, {
        ...reported,
        "/station": STATION_WITH_META,
        "/microphones": MICS_WITH_CAPTURE,
      });
    },
    ready: async (page) => {
      await expect(page.getByTestId("microphone-card")).toHaveCount(2);
    },
  },
  {
    name: "station-storage",
    url: "/station/storage",
    setup: async (page) => {
      await playBack(page, { ...reported, "/station": STATION_WITH_META });
      await page.route("**/api/v1/sync/uploads?**", (route) =>
        route.fulfill({ json: { items: uploads, next_cursor: null } }),
      );
      await page.route("**/api/v1/recordings?**", async (route) => {
        if (new URL(route.request().url()).searchParams.get("deleted") === "only") {
          await route.fulfill({ json: { items: deleted, next_cursor: null } });
          return;
        }
        await route.fallback();
      });
    },
    ready: async (page) => {
      await expect(page.getByTestId("storage-usage")).toBeVisible();
    },
  },
  {
    name: "station-diagnostics",
    url: "/station/diagnostics",
    setup: async (page) => {
      await playBack(page, {
        ...reported,
        "/station": STATION_WITH_META,
        "/alerts": ACTIVE_ALERTS,
        "/logs": { items: LOG_LINES, next_cursor: null },
      });
      await page.route("**/api/v1/logs/stream*", () => undefined);
    },
    ready: async (page) => {
      await expect(page.getByTestId("services")).toBeVisible();
    },
  },
  {
    name: "station-modules",
    url: "/station/modules",
    setup: async (page) => {
      await playBack(page, {
        ...reported,
        "/info": { ...recorded.info, writes_enabled: true },
        "/station": STATION_WITH_META,
        "/modules": MODULES_FULL,
      });
    },
    ready: async (page) => {
      await expect(page.getByTestId("module")).toHaveCount(2);
    },
  },
  {
    name: "more",
    url: "/more",
    setup: async (page) => {
      await setupSignedIn(page);
    },
    ready: async (page) => {
      await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    },
  },
  {
    name: "info",
    url: "/info",
    setup: async (page) => {
      await playBack(page, { ...reported, "/station": STATION_WITH_META });
    },
    ready: async (page) => {
      await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    },
  },
  {
    name: "settings",
    url: "/settings",
    setup: async (page) => {
      await playBack(page, {
        ...reported,
        "/info": { ...recorded.info, writes_enabled: true },
        "/station": STATION_WITH_META,
      });
    },
    ready: async (page) => {
      await expect(page.getByTestId("station-form")).toBeVisible();
    },
  },
  {
    name: "settings-network",
    url: "/settings/network",
    setup: async (page) => {
      await playBack(page, {
        ...reported,
        "/info": { ...recorded.info, writes_enabled: true },
        "/station": STATION_WITH_META,
        "/network": NET_STATUS,
        "/network/wifi/networks": { items: [NET_HOME], next_cursor: null },
      });
    },
    ready: async (page) => {
      await expect(page.getByTestId("network-connection")).toBeVisible();
    },
  },
  {
    name: "account",
    url: "/account",
    setup: async (page) => {
      await setupSignedIn(page);
      const token: Schemas["ApiToken"] = {
        id: "00000000-0000-4000-8000-000000000201",
        name: "Automation",
        role: "viewer",
        token_prefix: "sst_9a4c",
        owner_id: ADMIN_USER.id,
        scopes: ["read"],
        created_at: "2026-12-03T12:00:00Z",
        expires_at: "2027-06-03T12:00:00Z",
        last_used_at: "2026-12-05T18:10:00Z",
      };
      const stationToken: Schemas["ApiToken"] = {
        id: "00000000-0000-4000-8000-000000000202",
        name: "fleet-agent",
        role: "viewer",
        token_prefix: "sst_0001",
        owner_id: null,
        scopes: ["read"],
        created_at: "2026-12-01T10:00:00Z",
        expires_at: null,
        last_used_at: "2026-12-05T18:15:00Z",
      };
      await page.route("**/api/v1/auth/tokens**", (route) =>
        route.fulfill({ json: { items: [token, stationToken], next_cursor: null } }),
      );
    },
    ready: async (page) => {
      await expect(page.getByTestId("session-row")).toHaveCount(1);
      await expect(page.getByTestId("token-row")).toHaveCount(2);
      await expect(page.getByTestId("token-revoke")).toHaveCount(1);
    },
  },
  {
    name: "users",
    url: "/users",
    setup: async (page) => {
      await setupSignedIn(page);
      await page.route("**/api/v1/users", (route) =>
        route.fulfill({ json: { items: [ADMIN_USER, VIEWER_USER], next_cursor: null } }),
      );
    },
    ready: async (page) => {
      await expect(page.getByTestId("user-row")).toHaveCount(2);
    },
  },
  {
    name: "audit-log",
    url: "/audit-log",
    setup: async (page) => {
      await setupSignedIn(page);
      await page.route("**/api/v1/audit-log**", (route) =>
        route.fulfill({ json: { items: [], next_cursor: null } }),
      );
    },
    ready: async (page) => {
      await expect(page.getByTestId("audit-none")).toBeVisible();
    },
  },
  {
    name: "login",
    url: "/login",
    setup: async (page) => {
      await playBack(page, {
        "/info": {
          ...recorded.info,
          setup_required: false,
          auth_methods: ["password"],
          writes_enabled: true,
        },
      });
      await page.route("**/api/v1/auth/session", (route) =>
        route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated")),
      );
    },
    ready: async (page) => {
      await expect(page.getByTestId("login-form")).toBeVisible();
    },
  },
  {
    name: "setup",
    url: "/setup",
    setup: async (page) => {
      await playBack(page, {
        "/info": {
          ...recorded.info,
          setup_required: true,
          auth_methods: ["password"],
          writes_enabled: true,
        },
      });
      await page.route("**/api/v1/auth/session", (route) =>
        route.fulfill(problemJson(401, "unauthenticated", "Unauthenticated")),
      );
    },
    ready: async (page) => {
      await expect(page.getByTestId("setup-form")).toBeVisible();
    },
  },
  {
    name: "error-404",
    url: "/this-route-does-not-exist",
    setup: async (page) => {
      await playBack(page, reported);
    },
    ready: async (page) => {
      await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    },
  },
  {
    name: "console-stations",
    url: "/stations",
    setup: async (page) => {
      await playBack(page, fleet);
    },
    ready: async (page) => {
      await expect(page.getByTestId("fleet-station")).toHaveCount(2);
    },
  },
  {
    name: "console-station-detail",
    url: `/stations/${healthy.id}`,
    setup: async (page) => {
      await playBack(page, fleet);
    },
    ready: async (page) => {
      await expect(page.getByTestId("fleet-station-detail")).toBeVisible();
    },
  },
];
