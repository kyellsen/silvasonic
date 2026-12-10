// Exercises e2e/record.mjs as a child process against a local loopback stub
// server: auth header forwarding, --out / SILVASONIC_RECORD_DIR redirection,
// strict printable-ASCII token validation, leak-free error handling, and the
// guarantee that web/e2e/recorded/ is never modified.
import { spawn } from "node:child_process";
import { existsSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";

const WEB_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const RECORDED_DIR = path.join(WEB_ROOT, "e2e", "recorded");

/** Invented canary value built at runtime, never echoed in names or logs. */
const CANARY = ["wf1", "canary", "9f42b7c1", "sentinel"].join("-");

/** Minimal PNG signature bytes returned by the stub spectrogram route. */
const STUB_PNG = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

const EXPECTED_FILES = [
  "categories.json",
  "coverage.season.json",
  "coverage.today.json",
  "detections.season.json",
  "detections.today.json",
  "heatmap.season.json",
  "heatmap.today.json",
  "info.json",
  "microphones.json",
  "recordings.season.json",
  "recordings.today.json",
  "settings.json",
  "species.portrait.json",
  "species.season.json",
  "species.today.json",
  "spectrogram.png",
  "station.json",
  "storage.json",
  "summary.season.json",
  "summary.today.json",
  "timeline.season.json",
  "timeline.today.json",
];

interface RecordedRequest {
  method: string;
  url: string;
  authorization: string | undefined;
}

interface RunResult {
  status: number | null;
  stdout: string;
  stderr: string;
}

interface DirSnapshot {
  names: string[];
  bytes: Map<string, Buffer>;
}

function snapshotDir(dir: string): DirSnapshot {
  const names = readdirSync(dir).sort();
  const bytes = new Map<string, Buffer>();
  for (const name of names) {
    bytes.set(name, readFileSync(path.join(dir, name)));
  }
  return { names, bytes };
}

function assertDirUnchanged(before: DirSnapshot, dir: string): void {
  const after = snapshotDir(dir);
  expect(after.names).toEqual(before.names);
  for (const name of before.names) {
    const beforeBytes = before.bytes.get(name);
    const afterBytes = after.bytes.get(name);
    expect(beforeBytes).toBeDefined();
    expect(afterBytes).toBeDefined();
    if (beforeBytes && afterBytes) {
      expect(Buffer.compare(afterBytes, beforeBytes), `file ${name} bytes changed`).toBe(0);
    }
  }
}

function assertNoCanary(result: RunResult, canary: string): void {
  const combined = `${result.stdout}\n${result.stderr}`;
  expect(combined).not.toContain(canary);
  // UTF-16LE without BOM decodes in UTF-8 with NUL between ASCII bytes, which
  // terminals ignore when displaying the leaked header value.
  expect(combined.replaceAll("\0", "")).not.toContain(canary);
}

function assertNoFilesWritten(dir: string): void {
  if (!existsSync(dir)) return;
  expect(readdirSync(dir)).toEqual([]);
}

function assertCleanSingleLineError(stderr: string): void {
  const trimmed = stderr.trimEnd();
  expect(trimmed).not.toBe("");
  const lines = trimmed.split("\n");
  expect(lines).toHaveLength(1);
  expect(lines[0]).toMatch(/^record: /);
  expect(stderr).not.toMatch(/^\s+at\s+/m);
  expect(stderr).not.toContain("TypeError");
  expect(stderr).not.toContain("SyntaxError");
  expect(stderr).not.toContain("Authorization");
  expect(stderr).not.toContain("Bearer");
}

function runRecord(
  args: string[],
  envOverrides: Record<string, string | undefined>,
): Promise<RunResult> {
  return new Promise((resolve, reject) => {
    const env: NodeJS.ProcessEnv = { ...process.env };
    delete env.SILVASONIC_API_ORIGIN;
    delete env.SILVASONIC_API_TOKEN_FILE;
    delete env.SILVASONIC_RECORD_DIR;
    for (const [key, value] of Object.entries(envOverrides)) {
      if (value === undefined) {
        delete env[key];
      } else {
        env[key] = value;
      }
    }

    const child = spawn(process.execPath, ["e2e/record.mjs", ...args], {
      cwd: WEB_ROOT,
      env,
      stdio: ["ignore", "pipe", "pipe"],
    });
    const stdoutChunks: Buffer[] = [];
    const stderrChunks: Buffer[] = [];
    const timer = setTimeout(() => {
      child.kill("SIGKILL");
      reject(new Error("record.mjs timed out"));
    }, 15_000);

    child.stdout.on("data", (chunk: Buffer) => stdoutChunks.push(chunk));
    child.stderr.on("data", (chunk: Buffer) => stderrChunks.push(chunk));
    child.on("error", (error) => {
      clearTimeout(timer);
      reject(error);
    });
    child.on("close", (status) => {
      clearTimeout(timer);
      resolve({
        status,
        stdout: Buffer.concat(stdoutChunks).toString("utf8"),
        stderr: Buffer.concat(stderrChunks).toString("utf8"),
      });
    });
  });
}

function sendJson(res: ServerResponse, status: number, body: unknown): void {
  res.writeHead(status, { "Content-Type": "application/json" });
  res.end(JSON.stringify(body));
}

function defaultStationHandler(req: IncomingMessage, res: ServerResponse): void {
  if (req.headers.authorization !== `Bearer ${CANARY}`) {
    sendJson(res, 401, {
      title: "Unauthorized",
      status: 401,
      code: "unauthenticated",
      detail: `rejected ${req.headers.authorization ?? "none"}`,
    });
    return;
  }

  const url = new URL(req.url ?? "/", "http://127.0.0.1");
  switch (url.pathname) {
    case "/api/v1/info":
      sendJson(res, 200, { version: "0.0.0-stub", writes_enabled: false });
      return;
    case "/api/v1/station":
      sendJson(res, 200, { id: "00000000-0000-4000-8000-000000000001", name: "Stub Station" });
      return;
    case "/api/v1/microphones":
      sendJson(res, 200, { items: [], next_cursor: null });
      return;
    case "/api/v1/storage":
      sendJson(res, 200, { total_bytes: 1000, used_bytes: 100, free_bytes: 900 });
      return;
    case "/api/v1/settings":
      sendJson(res, 200, { recording: {}, storage: {} });
      return;
    case "/api/v1/stats/categories":
      sendJson(res, 200, { items: [] });
      return;
    case "/api/v1/stats/summary":
      sendJson(res, 200, { detection_count: 1, species_count: 1 });
      return;
    case "/api/v1/detections":
      sendJson(res, 200, { items: [], next_cursor: null });
      return;
    case "/api/v1/species":
      sendJson(res, 200, {
        items: [
          {
            id: "turdus-merula",
            common_name: "Eurasian Blackbird",
            description: "strip me",
            descriptions: { en: "strip me" },
          },
        ],
        next_cursor: null,
      });
      return;
    case "/api/v1/species/turdus-merula":
      sendJson(res, 200, {
        id: "turdus-merula",
        common_name: "Eurasian Blackbird",
        description: "strip me",
        descriptions: { en: "strip me" },
      });
      return;
    case "/api/v1/stats/detections/timeline":
    case "/api/v1/stats/detections/heatmap":
    case "/api/v1/stats/recordings/coverage":
      sendJson(res, 200, { items: [] });
      return;
    case "/api/v1/recordings": {
      const hasDetections = url.searchParams.get("has_detections") === "true";
      const item = hasDetections
        ? { id: "rec-2", started_at: "2026-12-05T11:00:00Z" }
        : { id: "rec-1", started_at: "2026-12-05T10:00:00Z" };
      sendJson(res, 200, { items: [item], next_cursor: null });
      return;
    }
    case "/api/v1/recordings/rec-1/spectrogram":
      res.writeHead(200, { "Content-Type": "image/png" });
      res.end(STUB_PNG);
      return;
    default:
      sendJson(res, 404, { title: "Not Found", status: 404, code: "not_found" });
  }
}

async function allocateClosedPort(): Promise<number> {
  const probe = createServer();
  await new Promise<void>((resolve) => probe.listen(0, "127.0.0.1", resolve));
  const address = probe.address();
  if (!address || typeof address === "string") {
    throw new Error("expected TCP address on loopback");
  }
  const { port } = address;
  await new Promise<void>((resolve, reject) =>
    probe.close((error) => (error ? reject(error) : resolve())),
  );
  return port;
}

describe("e2e/record.mjs", () => {
  let server: Server;
  let origin = "";
  let recordedBefore: DirSnapshot;
  let seenRequests: RecordedRequest[] = [];
  let handler: (req: IncomingMessage, res: ServerResponse) => void = defaultStationHandler;
  let tempRoot = "";
  let outDir = "";

  beforeAll(async () => {
    recordedBefore = snapshotDir(RECORDED_DIR);
    expect(recordedBefore.names.length).toBeGreaterThan(0);

    server = createServer((req, res) => {
      seenRequests.push({
        method: req.method ?? "GET",
        url: req.url ?? "/",
        authorization: req.headers.authorization,
      });
      handler(req, res);
    });
    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    const address = server.address();
    if (!address || typeof address === "string") {
      throw new Error("expected TCP address on loopback");
    }
    origin = `http://127.0.0.1:${address.port}`;
  });

  afterAll(async () => {
    await new Promise<void>((resolve, reject) =>
      server.close((error) => (error ? reject(error) : resolve())),
    );
    assertDirUnchanged(recordedBefore, RECORDED_DIR);
  });

  beforeEach(() => {
    seenRequests = [];
    handler = defaultStationHandler;
    tempRoot = mkdtempSync(path.join(tmpdir(), "silvasonic-record-"));
    outDir = path.join(tempRoot, "out");
  });

  afterEach(() => {
    rmSync(tempRoot, { recursive: true, force: true });
    assertDirUnchanged(recordedBefore, RECORDED_DIR);
  });

  it("writes every recorded file under --out and sends the Bearer header on every request", async () => {
    const tokenFile = path.join(tempRoot, "token.txt");
    writeFileSync(tokenFile, `  ${CANARY}\r\n`, "utf8");

    const result = await runRecord(["--token-file", tokenFile, "--out", outDir], {
      SILVASONIC_API_ORIGIN: origin,
    });

    assertNoCanary(result, CANARY);
    expect(result.status).toBe(0);
    expect(seenRequests.length).toBe(26);
    for (const request of seenRequests) {
      expect(request.authorization).toBe(`Bearer ${CANARY}`);
    }
    expect(readdirSync(outDir).sort()).toEqual(EXPECTED_FILES);
    expect(Buffer.compare(readFileSync(path.join(outDir, "spectrogram.png")), STUB_PNG)).toBe(0);
    const portrait = JSON.parse(readFileSync(path.join(outDir, "species.portrait.json"), "utf8"));
    expect(portrait.description).toBeNull();
    expect(portrait.descriptions).toEqual({});
  });

  it("supports SILVASONIC_API_TOKEN_FILE and SILVASONIC_RECORD_DIR without touching e2e/recorded", async () => {
    // Guard before sending 200s without --out so an older script without R3
    // cannot overwrite web/e2e/recorded/.
    const probe = await runRecord(["--out", outDir, "--token-file", path.join(tempRoot, "none")], {
      SILVASONIC_API_ORIGIN: origin,
    });
    expect(probe.stderr).not.toContain("unexpected argument");

    const tokenFile = path.join(tempRoot, "token.txt");
    writeFileSync(tokenFile, `${CANARY}\n`, "utf8");

    const result = await runRecord([], {
      SILVASONIC_API_ORIGIN: origin,
      SILVASONIC_API_TOKEN_FILE: tokenFile,
      SILVASONIC_RECORD_DIR: outDir,
    });

    assertNoCanary(result, CANARY);
    expect(result.status).toBe(0);
    expect(seenRequests.length).toBe(26);
    for (const request of seenRequests) {
      expect(request.authorization).toBe(`Bearer ${CANARY}`);
    }
    expect(readdirSync(outDir).sort()).toEqual(EXPECTED_FILES);
  });

  it("exits 2 when no token is supplied and the API answers 401", async () => {
    const result = await runRecord([], {
      SILVASONIC_API_ORIGIN: origin,
      SILVASONIC_RECORD_DIR: outDir,
    });

    assertNoCanary(result, CANARY);
    expect(result.status).toBe(2);
    expect(seenRequests).toHaveLength(1);
    expect(seenRequests[0]?.authorization).toBeUndefined();
    assertCleanSingleLineError(result.stderr);
    expect(result.stderr).toContain("--token-file");
    expect(result.stderr).toContain("SILVASONIC_API_TOKEN_FILE");
    assertNoFilesWritten(outDir);
  });

  it("exits 2 without sending any request when the token file is missing", async () => {
    const missing = path.join(tempRoot, "does-not-exist.txt");

    const result = await runRecord(["--token-file", missing], {
      SILVASONIC_API_ORIGIN: origin,
      SILVASONIC_RECORD_DIR: outDir,
    });

    assertNoCanary(result, CANARY);
    expect(result.status).toBe(2);
    expect(seenRequests).toHaveLength(0);
    assertCleanSingleLineError(result.stderr);
    expect(result.stderr).toContain("--token-file");
    assertNoFilesWritten(outDir);
  });

  it.each([
    ["empty file", ""],
    ["whitespace-only file", "   \r\n\t  \n"],
    ["two-line file", `${CANARY}\nsecond-line-value\n`],
  ])("exits 2 without sending any request for %s", async (_label, content) => {
    const tokenFile = path.join(tempRoot, "token.txt");
    writeFileSync(tokenFile, content, "utf8");

    const result = await runRecord(["--token-file", tokenFile], {
      SILVASONIC_API_ORIGIN: origin,
      SILVASONIC_RECORD_DIR: outDir,
    });

    assertNoCanary(result, CANARY);
    expect(result.status).toBe(2);
    expect(seenRequests).toHaveLength(0);
    assertCleanSingleLineError(result.stderr);
    expect(result.stderr).toContain("--token-file");
    expect(result.stderr).toContain("SILVASONIC_API_TOKEN_FILE");
    expect(result.stderr).not.toContain("second-line-value");
    if (content.length > 0) {
      expect(result.stderr).not.toContain(String(content.length));
    }
    assertNoFilesWritten(outDir);
  });

  it.each([
    ["UTF-16 without BOM (NUL bytes)", Buffer.from(CANARY, "utf16le")],
    ["control character inside", Buffer.from(`${CANARY}${String.fromCharCode(7)}x`, "utf8")],
    ["space inside", Buffer.from(`${CANARY} extra`, "utf8")],
    ["non-ASCII Latin-1 character", Buffer.from(`${CANARY}\u00e9`, "utf8")],
    ["non-ASCII character beyond Latin-1", Buffer.from(`${CANARY}\u20ac`, "utf8")],
  ])(
    "refuses non-printable-ASCII token file (%s) with exit 2, no leak, and no request",
    async (_label, payload) => {
      const tokenFile = path.join(tempRoot, "bad-token.bin");
      writeFileSync(tokenFile, payload);

      const result = await runRecord(["--token-file", tokenFile], {
        SILVASONIC_API_ORIGIN: origin,
        SILVASONIC_RECORD_DIR: outDir,
      });

      assertNoCanary(result, CANARY);
      expect(result.status).toBe(2);
      expect(seenRequests).toHaveLength(0);
      assertCleanSingleLineError(result.stderr);
      expect(result.stderr).toContain("--token-file");
      expect(result.stderr).toContain("SILVASONIC_API_TOKEN_FILE");
      expect(result.stderr).not.toContain(String(payload.length));
      expect(result.stderr).not.toContain(String(CANARY.length));
      expect(result.stderr).not.toContain("extra");
      expect(result.stderr).not.toContain("\u00e9");
      expect(result.stderr).not.toContain("\u20ac");
      assertNoFilesWritten(outDir);
    },
  );

  it("exits 2 cleanly without leaking when the API rejects the supplied token (401)", async () => {
    handler = (req, res) => {
      sendJson(res, 401, {
        title: "Unauthorized",
        status: 401,
        detail: `rejected ${req.headers.authorization ?? ""}`,
      });
    };
    const tokenFile = path.join(tempRoot, "token.txt");
    writeFileSync(tokenFile, `${CANARY}\n`, "utf8");

    const result = await runRecord(["--token-file", tokenFile], {
      SILVASONIC_API_ORIGIN: origin,
      SILVASONIC_RECORD_DIR: outDir,
    });

    assertNoCanary(result, CANARY);
    expect(result.status).toBe(2);
    expect(seenRequests).toHaveLength(1);
    assertCleanSingleLineError(result.stderr);
    expect(result.stderr).toContain("401");
    assertNoFilesWritten(outDir);
  });

  it("exits non-zero cleanly without leaking on HTTP 500", async () => {
    handler = (req, res) => {
      sendJson(res, 500, {
        title: "Internal Server Error",
        status: 500,
        echo: req.headers.authorization ?? "",
      });
    };
    const tokenFile = path.join(tempRoot, "token.txt");
    writeFileSync(tokenFile, `${CANARY}\n`, "utf8");

    const result = await runRecord(["--token-file", tokenFile], {
      SILVASONIC_API_ORIGIN: origin,
      SILVASONIC_RECORD_DIR: outDir,
    });

    assertNoCanary(result, CANARY);
    expect(result.status).not.toBe(0);
    expect(result.status).not.toBe(2);
    assertCleanSingleLineError(result.stderr);
    expect(result.stderr).toContain("500");
    assertNoFilesWritten(outDir);
  });

  it("exits non-zero cleanly without leaking when the stub destroys the socket immediately", async () => {
    handler = (req) => {
      req.socket.destroy();
    };
    const tokenFile = path.join(tempRoot, "token.txt");
    writeFileSync(tokenFile, `${CANARY}\n`, "utf8");

    const result = await runRecord(["--token-file", tokenFile], {
      SILVASONIC_API_ORIGIN: origin,
      SILVASONIC_RECORD_DIR: outDir,
    });

    assertNoCanary(result, CANARY);
    expect(result.status).not.toBe(0);
    assertCleanSingleLineError(result.stderr);
    assertNoFilesWritten(outDir);
  });

  it("exits non-zero cleanly without leaking when the stub closes the connection mid-answer", async () => {
    handler = (_req, res) => {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.write('{"partial":');
      res.destroy();
    };
    const tokenFile = path.join(tempRoot, "token.txt");
    writeFileSync(tokenFile, `${CANARY}\n`, "utf8");

    const result = await runRecord(["--token-file", tokenFile], {
      SILVASONIC_API_ORIGIN: origin,
      SILVASONIC_RECORD_DIR: outDir,
    });

    assertNoCanary(result, CANARY);
    expect(result.status).not.toBe(0);
    assertCleanSingleLineError(result.stderr);
    assertNoFilesWritten(outDir);
  });

  it("exits non-zero cleanly without leaking when the body is not JSON", async () => {
    handler = (req, res) => {
      res.writeHead(200, { "Content-Type": "text/html" });
      res.end(`<html>${req.headers.authorization ?? ""}</html>`);
    };
    const tokenFile = path.join(tempRoot, "token.txt");
    writeFileSync(tokenFile, `${CANARY}\n`, "utf8");

    const result = await runRecord(["--token-file", tokenFile], {
      SILVASONIC_API_ORIGIN: origin,
      SILVASONIC_RECORD_DIR: outDir,
    });

    assertNoCanary(result, CANARY);
    expect(result.status).not.toBe(0);
    assertCleanSingleLineError(result.stderr);
    assertNoFilesWritten(outDir);
  });

  it("exits non-zero cleanly without leaking when nothing listens on the origin", async () => {
    const unusedPort = await allocateClosedPort();
    const tokenFile = path.join(tempRoot, "token.txt");
    writeFileSync(tokenFile, `${CANARY}\n`, "utf8");

    const result = await runRecord(["--token-file", tokenFile], {
      SILVASONIC_API_ORIGIN: `http://127.0.0.1:${unusedPort}`,
      SILVASONIC_RECORD_DIR: outDir,
    });

    assertNoCanary(result, CANARY);
    expect(result.status).not.toBe(0);
    assertCleanSingleLineError(result.stderr);
    assertNoFilesWritten(outDir);
  });

  it("writes no files if a later endpoint fails mid-recording", async () => {
    handler = (req, res) => {
      const url = new URL(req.url ?? "/", "http://127.0.0.1");
      if (url.pathname === "/api/v1/microphones") {
        sendJson(res, 500, { title: "Internal Server Error", status: 500 });
        return;
      }
      defaultStationHandler(req, res);
    };
    const tokenFile = path.join(tempRoot, "token.txt");
    writeFileSync(tokenFile, `${CANARY}\n`, "utf8");

    const result = await runRecord(["--token-file", tokenFile, "--out", outDir], {
      SILVASONIC_API_ORIGIN: origin,
    });

    assertNoCanary(result, CANARY);
    expect(result.status).toBe(1);
    assertCleanSingleLineError(result.stderr);
    assertNoFilesWritten(outDir);
  });
});
