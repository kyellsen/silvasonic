// Records the answers of a running Station API into e2e/recorded/, the
// answers the browser tests play back (e2e/api.ts). The requests are the ones
// the app sends at the tests' fixed clock (e2e/clock.json) for two ranges:
// today and the season.
//
//   SILVASONIC_API_ORIGIN=http://127.0.0.1:8000 \
//     node e2e/record.mjs --token-file /path/to/token
//
// Alternatively set SILVASONIC_API_TOKEN_FILE=/path/to/token. Raw tokens are
// never accepted on the command line and are never printed.
//
// A recording is a snapshot of one station's data; the tests read their
// expectations from the recorded files, so recording again needs no new
// numbers in a test.
//
// NOTE (multi-category Discover specs): until a station running a multi-group
// model (e.g. BirdNET+ V3.0) is recorded here, `recorded/categories.json`,
// `recorded/detections.season.json` and `recorded/species.season.json` carry
// hand-added amphibian, insect, human and environment entries on top of the
// bird-only snapshot, paired with `EXTRA_CATEGORIES` in `e2e/api.ts`. Running
// `pnpm record:api` against a bird-only station will overwrite those files and
// drop the non-bird categories that `e2e/discover.spec.ts` and
// `e2e/discover-tabs.spec.ts` expect.
//
// The descriptions of the species are dropped: no view
// tested here shows them, and they are third-party text with a licence of its
// own. The recordings of a range are its newest ones and its newest ones with
// detections, so that the filter for those has something to show. One small
// spectrogram stands for every recording.
import { mkdir, readFile, writeFile } from "node:fs/promises";

const ORIGIN = process.env.SILVASONIC_API_ORIGIN ?? "http://127.0.0.1:8000";
const DIR = new URL("./recorded/", import.meta.url);
const TOKEN_HINT = "--token-file <path> or SILVASONIC_API_TOKEN_FILE";

function failAuth(message) {
  console.error(`record: ${message}`);
  process.exit(2);
}

function parseTokenFile(argv, env) {
  let cliPath = null;
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--token-file") {
      const next = argv[i + 1];
      if (!next || next.startsWith("--")) {
        failAuth(`--token-file requires a file path (use ${TOKEN_HINT})`);
      }
      cliPath = next;
      i += 1;
      continue;
    }
    if (arg.startsWith("--token-file=")) {
      const value = arg.slice("--token-file=".length);
      if (!value) {
        failAuth(`--token-file requires a file path (use ${TOKEN_HINT})`);
      }
      cliPath = value;
      continue;
    }
    if (arg === "--token" || arg.startsWith("--token=")) {
      failAuth(`raw tokens are not accepted as CLI flags; use ${TOKEN_HINT}`);
    }
    failAuth(`unexpected argument; only --token-file <path> is supported (or ${TOKEN_HINT})`);
  }
  if (cliPath !== null) return cliPath;
  const fromEnv = env.SILVASONIC_API_TOKEN_FILE?.trim();
  return fromEnv ? fromEnv : null;
}

async function loadToken(tokenFile) {
  if (tokenFile === null) return null;
  let raw;
  try {
    raw = await readFile(tokenFile, "utf8");
  } catch (error) {
    const code =
      error && typeof error === "object" && "code" in error && typeof error.code === "string"
        ? error.code
        : "error";
    failAuth(`could not read token file (${code}); supply a readable file via ${TOKEN_HINT}`);
  }
  const value = raw.trim();
  if (!value) {
    failAuth(`token file is empty; supply a non-empty token file via ${TOKEN_HINT}`);
  }
  if (/[\r\n]/.test(value)) {
    failAuth(`token file must contain a single-line token; check ${TOKEN_HINT}`);
  }
  return value;
}

const tokenFile = parseTokenFile(process.argv.slice(2), process.env);
const token = await loadToken(tokenFile);
const clock = JSON.parse(await readFile(new URL("./clock.json", import.meta.url), "utf8"));

function requestHeaders(extra = {}) {
  return token ? { ...extra, Authorization: `Bearer ${token}` } : { ...extra };
}

function handleUnauthorized(url) {
  if (token) {
    failAuth(`${url} answered 401; check the token configured via ${TOKEN_HINT}`);
  }
  failAuth(`${url} answered 401; supply a Station API token via ${TOKEN_HINT}`);
}

async function get(path, query = {}) {
  const url = new URL(`/api/v1${path}`, ORIGIN);
  for (const [name, value] of Object.entries(query)) url.searchParams.set(name, String(value));
  const response = await fetch(url, { headers: requestHeaders({ "Accept-Language": "en" }) });
  if (response.status === 401) handleUnauthorized(url);
  if (!response.ok) throw new Error(`${url} answered ${response.status}`);
  return response.json();
}

async function save(name, body) {
  await writeFile(new URL(`${name}.json`, DIR), `${JSON.stringify(body, null, 2)}\n`);
  console.log(`record: ${name}.json`);
}

async function getBytes(path, query = {}) {
  const url = new URL(`/api/v1${path}`, ORIGIN);
  for (const [name, value] of Object.entries(query)) url.searchParams.set(name, String(value));
  const response = await fetch(url, { headers: requestHeaders() });
  if (response.status === 401) handleUnauthorized(url);
  if (!response.ok) throw new Error(`${url} answered ${response.status}`);
  return Buffer.from(await response.arrayBuffer());
}

/** Two pages of recordings as one, newest first, each recording once. */
function merged(...pages) {
  const byId = new Map(pages.flatMap((page) => page.items).map((item) => [item.id, item]));
  const items = [...byId.values()].sort((a, b) => b.started_at.localeCompare(a.started_at));
  return { items, next_cursor: null };
}

function withoutDescription(species) {
  return { ...species, description: null, descriptions: {} };
}

function withoutDescriptions(page) {
  return { ...page, items: page.items.map(withoutDescription) };
}

const info = await get("/info");
const station = await get("/station");

await mkdir(DIR, { recursive: true });
await save("info", info);
await save("station", station);
await save("microphones", await get("/microphones"));
await save("storage", await get("/storage"));
await save("settings", await get("/settings"));
await save("categories", await get("/stats/categories"));

for (const [name, { from, to, bucket }] of Object.entries(clock.ranges)) {
  const timezone = clock.timezone;
  await save(`summary.${name}`, await get("/stats/summary", { from, to }));
  await save(
    `detections.${name}`,
    await get("/detections", { from, to, limit: 8, sort: "-started_at" }),
  );
  await save(
    `species.${name}`,
    withoutDescriptions(await get("/species", { from, to, limit: 6, sort: "-detection_count" })),
  );
  await save(
    `timeline.${name}`,
    await get("/stats/detections/timeline", { bucket, from, to, timezone }),
  );
  await save(`heatmap.${name}`, await get("/stats/detections/heatmap", { from, to, timezone }));
  await save(
    `recordings.${name}`,
    merged(
      await get("/recordings", { from, to, limit: 6, sort: "-started_at" }),
      await get("/recordings", {
        from,
        to,
        limit: 4,
        sort: "-started_at",
        has_detections: true,
      }),
    ),
  );
  await save(
    `coverage.${name}`,
    await get("/stats/recordings/coverage", {
      bucket: bucket === "hour" ? "hour" : "day",
      from,
      to,
      timezone,
    }),
  );
}

const { from, to } = clock.ranges.season;
const most = (await get("/species", { from, to, limit: 1, sort: "-detection_count" })).items[0];
if (most) await save("species.portrait", withoutDescription(await get(`/species/${most.id}`)));
const audible = (await get("/recordings", { from, to, limit: 1, deleted: "exclude" })).items[0];
if (audible) {
  await writeFile(
    new URL("spectrogram.png", DIR),
    await getBytes(`/recordings/${audible.id}/spectrogram`, { width: 300, height: 100 }),
  );
  console.log("record: spectrogram.png");
}
