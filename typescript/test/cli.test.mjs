// Offline tests of the `wellfriend` command against the local mock server.
import { test, after } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdtemp, readFile, writeFile, stat } from "node:fs/promises";
import { readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { mockApi, send, apiError, documentOf, operationOf } from "./helpers.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const bin = join(here, "../dist/esm/cli/main.js");
const scratch = await mkdtemp(join(tmpdir(), "wf-cli-test-"));
const configDir = join(scratch, "config");
const input = join(scratch, "in.pdf");
await writeFile(input, "%PDF-1.7 test\n%%EOF\n");
const OUT = Buffer.from("%PDF-1.7 smaller\n%%EOF\n");

const routes = {
  "POST /documents": (req, res) => send(res, 201, { document: documentOf("doc_input0001"), created: true }),
  "POST /document-operations": (req, res) => send(res, 202, { operation: operationOf(req.json.parameters?.level === "fail" ? "failed" : "completed", req.json.parameters?.level === "fail" ? { errorCode: "PDF_DAMAGED", errorMessage: "The PDF is damaged." } : { result: { metadata: { savedPercent: 12.5 } } }), accepted: true }),
  "GET /document-operations/{id}/outputs": (req, res) => send(res, 200, { operationId: "WF-JOB-1", outputs: [{ index: 0, documentId: "doc_input0001", versionId: "ver_output001", name: "in.pdf", mimeType: "application/pdf", sizeBytes: OUT.length }] }),
  "GET /documents/{id}/versions/{v}/content": (req, res) => { res.writeHead(200, { "content-type": "application/pdf" }); res.end(OUT); },
  "GET /documents": (req, res) => send(res, 200, { items: [documentOf("doc_input0001")], nextCursor: null }),
  "GET /usage": (req, res) => (req.headers.authorization === "Bearer wf_v2_test_bad" ? apiError(401, "AUTHENTICATION_REQUIRED", "Use an active key.")(req, res) : send(res, 200, { requests: 3, units: 2 })),
};
const api = await mockApi(routes);
after(() => api.close());

function run(args, { env = {}, stdin } = {}) {
  return new Promise((resolve) => {
    const child = execFile(process.execPath, [bin, ...args], { cwd: scratch, env: { PATH: process.env.PATH, WELLFRIEND_BASE_URL: api.url, WELLFRIEND_API_KEY: "wf_v2_test_cli", WELLFRIEND_CONFIG_DIR: configDir, ...env } }, (error, stdout, stderr) => {
      resolve({ code: error ? error.code : 0, stdout, stderr });
    });
    if (stdin !== undefined) child.stdin.end(stdin);
    else child.stdin.end();
  });
}

test("--help, --version, no arguments and <command> --help", async () => {
  const help = await run(["--help"]);
  assert.equal(help.code, 0);
  assert.match(help.stdout, /Usage: wellfriend <command>/);
  assert.match(help.stdout, /Exit codes: 0 ok, 1 API or operation failure, 2 usage error, 3 authentication error/);
  const version = await run(["--version"]);
  assert.equal(version.code, 0);
  assert.equal(version.stdout.trim(), JSON.parse(readFileSync(join(here, "../package.json"), "utf8")).version);
  const bare = await run([]);
  assert.equal(bare.code, 0);
  assert.match(bare.stdout, /Tools\n/);
  const tool = await run(["compress-pdf", "--help"]);
  assert.equal(tool.code, 0);
  assert.match(tool.stdout, /Usage: wellfriend compress-pdf <input>/);
  assert.match(tool.stdout, /profile\s+best\|medium/);
  for (const command of ["run", "pipeline", "quote", "documents", "operations", "webhooks", "api", "login", "logout", "whoami"]) {
    const result = await run([command, "--help"]);
    assert.equal(result.code, 0, command);
    assert.match(result.stdout, /Usage: wellfriend/, command);
  }
});

test("compress-pdf in.pdf -o out.pdf writes the file", async () => {
  const out = join(scratch, "out.pdf");
  const result = await run(["compress-pdf", input, "-o", out, "--param", "profile=medium"]);
  assert.equal(result.code, 0, result.stderr);
  assert.deepEqual(await readFile(out), OUT);
  assert.match(result.stdout, /out\.pdf \(.*12\.5% smaller\)/);
  const body = api.requests.filter((r) => r.route === "POST /document-operations").at(-1).json;
  assert.deepEqual(body.parameters, { profile: "medium" });
});

test("the default output name is <input-stem>-<tool>.<ext>", async () => {
  const result = await run(["compress-pdf", input, "-q"]);
  assert.equal(result.code, 0, result.stderr);
  assert.deepEqual(await readFile(join(scratch, "in-compress-pdf.pdf")), OUT);
});

test("--json prints machine output", async () => {
  const out = join(scratch, "json.pdf");
  const result = await run(["compress-pdf", input, "-o", out, "--json"]);
  assert.equal(result.code, 0, result.stderr);
  const parsed = JSON.parse(result.stdout);
  assert.deepEqual(parsed.saved, [out]);
  assert.equal(parsed.operation.id, "WF-JOB-1");
  const list = JSON.parse((await run(["documents", "list", "--json"])).stdout);
  assert.equal(list[0].id, "doc_input0001");
});

test("exit codes: 1 for an operation failure, 2 for usage errors, 3 for authentication", async () => {
  const failed = await run(["compress-pdf", input, "-o", join(scratch, "x.pdf"), "--param", "level=fail"]);
  assert.equal(failed.code, 1);
  assert.match(failed.stderr, /The PDF is damaged\. \(PDF_DAMAGED\)/);
  const failedJson = await run(["compress-pdf", input, "--param", "level=fail", "--json"]);
  assert.equal(failedJson.code, 1);
  assert.equal(JSON.parse(failedJson.stderr).error.code, "PDF_DAMAGED");
  assert.equal((await run(["frobnicate"])).code, 2);
  assert.equal((await run(["compress-pdf"])).code, 2);
  assert.equal((await run(["compress-pdf", input, "--param", "noequals"])).code, 2);
  assert.equal((await run(["compress-pdf", join(scratch, "missing.pdf")])).code, 2);
  const noKey = await run(["documents", "list"], { env: { WELLFRIEND_API_KEY: "" } });
  assert.equal(noKey.code, 3);
  assert.match(noKey.stderr, /wellfriend login/);
  assert.equal((await run(["whoami"], { env: { WELLFRIEND_API_KEY: "wf_v2_test_bad" } })).code, 3);
});

test("login stores the key readable only by the user; whoami and logout", async () => {
  const login = await run(["login"], { env: { WELLFRIEND_API_KEY: "" }, stdin: "wf_v2_test_stored\n" });
  assert.equal(login.code, 0, login.stderr);
  const file = join(configDir, "config.json");
  assert.equal(JSON.parse(await readFile(file, "utf8")).apiKey, "wf_v2_test_stored");
  if (process.platform !== "win32") assert.equal((await stat(file)).mode & 0o777, 0o600);
  const whoami = await run(["whoami", "--json"], { env: { WELLFRIEND_API_KEY: "" } });
  assert.equal(whoami.code, 0, whoami.stderr);
  assert.equal(JSON.parse(whoami.stdout).environment, "test");
  assert.equal(api.requests.at(-1).headers.authorization, "Bearer wf_v2_test_stored");
  assert.equal((await run(["logout"])).code, 0);
  assert.equal((await run(["documents", "list"], { env: { WELLFRIEND_API_KEY: "" } })).code, 3);
});

test("webhooks verify checks a delivery from stdin", async () => {
  const vector = JSON.parse(readFileSync(join(here, "../../../shared/contracts/webhooks/signature-vectors.json"), "utf8")).standardWebhooks.vectors.find((v) => v.name === "standard-base64-secret");
  const args = ["webhooks", "verify", "--secret", vector.secret, "--id", vector.id, "--timestamp", String(Math.floor(Date.now() / 1000))];
  // A fresh timestamp: sign the vector body again with the vector secret.
  const { createHmac } = await import("node:crypto");
  const key = Buffer.from(vector.secret.slice(6), "base64");
  const signature = "v1," + createHmac("sha256", key).update(`${vector.id}.${args.at(-1)}.${vector.body}`).digest("base64");
  const ok = await run([...args, "--signature", signature], { stdin: vector.body });
  assert.equal(ok.code, 0, ok.stderr);
  assert.match(ok.stdout, /Verified com\.wellfriend\.document\.version\.created\.v2/);
  const bad = await run([...args, "--signature", signature], { stdin: vector.body + " " });
  assert.equal(bad.code, 1);
});

test("secrets never go through arguments, and api never leaves the base URL", async () => {
  const login = await run(["login", "--key", "wf_v2_test_secret"]);
  assert.equal(login.code, 2);
  assert.match(login.stderr, /Do not pass secrets through command arguments/);
  const away = await run(["api", "GET", "https://example.com/steal"]);
  assert.equal(away.code, 2);
});

test("api is the escape hatch for any endpoint", async () => {
  const result = await run(["api", "GET", "/usage"]);
  assert.equal(result.code, 0, result.stderr);
  assert.equal(JSON.parse(result.stdout).units, 2);
  const prefixed = await run(["api", "get", "/api/v2/documents", "--query", "limit=1"]);
  assert.equal(prefixed.code, 0, prefixed.stderr);
  assert.equal(api.requests.at(-1).query.limit, "1");
});
