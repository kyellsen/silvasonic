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
// Pass --out <dir> (or set SILVASONIC_RECORD_DIR) to write to another
// directory instead of e2e/recorded/.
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
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const DEFAULT_ORIGIN = "http://127.0.0.1:8000";
const DEFAULT_DIR = fileURLToPath(new URL("./recorded", import.meta.url));
const TOKEN_HINT = "--token-file <path> or SILVASONIC_API_TOKEN_FILE";
const OUT_HINT = "--out <dir> or SILVASONIC_RECORD_DIR";
const PRINTABLE_ASCII_TOKEN = /^[\x21-\x7e]+$/;

class RecordError extends Error {
  constructor(message, exitCode = 1) {
    super(message);
    this.exitCode = exitCode;
  }
}

function exitUnexpected() {
  console.error("record: unexpected error while recording Station API");
  process.exit(1);
}

process.on("uncaughtException", exitUnexpected);
process.on("unhandledRejection", exitUnexpected);

function parseOptions(argv, env) {
  let cliTokenFile = null;
  let cliOutDir = null;
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--token-file") {
      const next = argv[i + 1];
      if (!next || next.startsWith("--")) {
        throw new RecordError(`--token-file requires a file path (use ${TOKEN_HINT})`, 2);
      }
      cliTokenFile = next;
      i += 1;
      continue;
    }
    if (arg.startsWith("--token-file=")) {
      const value = arg.slice("--token-file=".length);
      if (!value) {
        throw new RecordError(`--token-file requires a file path (use ${TOKEN_HINT})`, 2);
      }
      cliTokenFile = value;
      continue;
    }
    if (arg === "--out") {
      const next = argv[i + 1];
      if (!next || next.startsWith("--")) {
        throw new RecordError(`--out requires a directory path (use ${OUT_HINT})`, 2);
      }
      cliOutDir = next;
      i += 1;
      continue;
    }
    if (arg.startsWith("--out=")) {
      const value = arg.slice("--out=".length);
      if (!value) {
        throw new RecordError(`--out requires a directory path (use ${OUT_HINT})`, 2);
      }
      cliOutDir = value;
      continue;
    }
    if (arg === "--token" || arg.startsWith("--token=")) {
      throw new RecordError(`raw tokens are not accepted as CLI flags; use ${TOKEN_HINT}`, 2);
    }
    throw new RecordError(
      `unexpected argument; supported flags are --token-file <path> and --out <dir>`,
      2,
    );
  }

  const envTokenFile = env.SILVASONIC_API_TOKEN_FILE?.trim() || null;
  const envOutDir = env.SILVASONIC_RECORD_DIR?.trim() || null;
  const tokenFile = cliTokenFile !== null ? cliTokenFile : envTokenFile;
  const chosenOutDir = cliOutDir !== null ? cliOutDir : envOutDir;
  const outDir = chosenOutDir !== null ? resolve(chosenOutDir) : DEFAULT_DIR;

  let origin;
  try {
    origin = new URL(env.SILVASONIC_API_ORIGIN ?? DEFAULT_ORIGIN);
  } catch {
    throw new RecordError("SILVASONIC_API_ORIGIN is not a valid URL", 2);
  }

  return { tokenFile, outDir, origin };
}

async function loadToken(tokenFile) {
  if (tokenFile === null) return null;
  let raw;
  try {
    raw = await readFile(tokenFile, "utf8");
  } catch (error) {
    const code =
      error &&
      typeof error === "object" &&
      "code" in error &&
      typeof error.code === "string" &&
      /^[A-Z0-9_]+$/.test(error.code)
        ? error.code
        : "error";
    throw new RecordError(
      `could not read token file (${code}); supply a readable file via ${TOKEN_HINT}`,
      2,
    );
  }
  const value = raw.replace(/^[ \t\r\n]+|[ \t\r\n]+$/g, "");
  if (!value) {
    throw new RecordError(`token file is empty; supply a Station API token via ${TOKEN_HINT}`, 2);
  }
  if (/[\r\n]/.test(value)) {
    throw new RecordError(
      `token file does not hold a single-line token; supply a Station API token via ${TOKEN_HINT}`,
      2,
    );
  }
  if (!PRINTABLE_ASCII_TOKEN.test(value)) {
    throw new RecordError(
      `token file does not hold a valid token; supply a Station API token via ${TOKEN_HINT}`,
      2,
    );
  }
  return value;
}

async function loadClock() {
  try {
    return JSON.parse(await readFile(new URL("./clock.json", import.meta.url), "utf8"));
  } catch {
    throw new RecordError("could not read e2e/clock.json", 1);
  }
}

/** Two pages of recordings as one, newest first, each recording once. */
function merged(...pages) {
  if (pages.some((page) => !page || !Array.isArray(page.items))) {
    throw new RecordError("unexpected API response shape for recordings", 1);
  }
  const byId = new Map(pages.flatMap((page) => page.items).map((item) => [item.id, item]));
  const items = [...byId.values()].sort((a, b) => b.started_at.localeCompare(a.started_at));
  return { items, next_cursor: null };
}

function withoutDescription(species) {
  return { ...species, description: null, descriptions: {} };
}

function withoutDescriptions(page) {
  if (!page || !Array.isArray(page.items)) {
    throw new RecordError("unexpected API response shape for species", 1);
  }
  return { ...page, items: page.items.map(withoutDescription) };
}

async function main() {
  const { tokenFile, outDir, origin } = parseOptions(process.argv.slice(2), process.env);
  const token = await loadToken(tokenFile);
  const clock = await loadClock();

  function requestHeaders(extra = {}) {
    return token ? { ...extra, Authorization: `Bearer ${token}` } : { ...extra };
  }

  function handleUnauthorized(url) {
    if (token) {
      throw new RecordError(`${url} answered 401; check the token configured via ${TOKEN_HINT}`, 2);
    }
    throw new RecordError(`${url} answered 401; supply a Station API token via ${TOKEN_HINT}`, 2);
  }

  async function send(path, query = {}, extraHeaders = {}) {
    const url = new URL(`/api/v1${path}`, origin);
    for (const [name, value] of Object.entries(query)) url.searchParams.set(name, String(value));
    let response;
    try {
      response = await fetch(url, { headers: requestHeaders(extraHeaders) });
    } catch {
      throw new RecordError(`request to ${url} failed`, 1);
    }
    if (response.status === 401) handleUnauthorized(url);
    if (!response.ok) throw new RecordError(`${url} answered ${response.status}`, 1);
    return { url, response };
  }

  async function get(path, query = {}) {
    const { url, response } = await send(path, query, { "Accept-Language": "en" });
    let text;
    try {
      text = await response.text();
    } catch {
      throw new RecordError(`reading response from ${url} failed`, 1);
    }
    try {
      return JSON.parse(text);
    } catch {
      throw new RecordError(`${url} did not return valid JSON`, 1);
    }
  }

  async function getBytes(path, query = {}) {
    const { url, response } = await send(path, query);
    try {
      return Buffer.from(await response.arrayBuffer());
    } catch {
      throw new RecordError(`reading response from ${url} failed`, 1);
    }
  }

  /** Staged files written only once every request succeeds. */
  const files = [];
  function stageJson(name, body) {
    files.push([`${name}.json`, `${JSON.stringify(body, null, 2)}\n`]);
  }

  stageJson("info", await get("/info"));
  stageJson("station", await get("/station"));
  stageJson("microphones", await get("/microphones"));
  stageJson("storage", await get("/storage"));
  stageJson("settings", await get("/settings"));
  stageJson("categories", await get("/stats/categories"));

  for (const [name, { from, to, bucket }] of Object.entries(clock.ranges)) {
    const timezone = clock.timezone;
    stageJson(`summary.${name}`, await get("/stats/summary", { from, to }));
    stageJson(
      `detections.${name}`,
      await get("/detections", { from, to, limit: 8, sort: "-started_at" }),
    );
    stageJson(
      `species.${name}`,
      withoutDescriptions(await get("/species", { from, to, limit: 6, sort: "-detection_count" })),
    );
    stageJson(
      `timeline.${name}`,
      await get("/stats/detections/timeline", { bucket, from, to, timezone }),
    );
    stageJson(`heatmap.${name}`, await get("/stats/detections/heatmap", { from, to, timezone }));
    stageJson(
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
    stageJson(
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
  const topSpecies = await get("/species", { from, to, limit: 1, sort: "-detection_count" });
  const most = Array.isArray(topSpecies?.items) ? topSpecies.items[0] : undefined;
  if (most) stageJson("species.portrait", withoutDescription(await get(`/species/${most.id}`)));

  const latestRecordings = await get("/recordings", { from, to, limit: 1, deleted: "exclude" });
  const audible = Array.isArray(latestRecordings?.items) ? latestRecordings.items[0] : undefined;
  if (audible) {
    files.push([
      "spectrogram.png",
      await getBytes(`/recordings/${audible.id}/spectrogram`, { width: 300, height: 100 }),
    ]);
  }

  try {
    await mkdir(outDir, { recursive: true });
    for (const [fileName, content] of files) {
      await writeFile(join(outDir, fileName), content);
      console.log(`record: ${fileName}`);
    }
  } catch {
    throw new RecordError(`could not write recorded files to ${outDir}`, 1);
  }
}

try {
  await main();
} catch (error) {
  if (error instanceof RecordError) {
    console.error(`record: ${error.message}`);
    process.exit(error.exitCode);
  }
  exitUnexpected();
}
