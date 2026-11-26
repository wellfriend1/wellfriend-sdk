// Offline tests of the SDK against a local mock server: retries and idempotency, errors, uploads,
// streaming downloads, waiting, pagination, pipelines and webhook verification.
import { test, after } from "node:test";
import assert from "node:assert/strict";
import { createHash, createHmac, generateKeyPairSync, sign } from "node:crypto";
import { mkdtemp, readFile, writeFile, readdir, stat } from "node:fs/promises";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import {
  Wellfriend, APIError, BadRequestError, ValidationError, AuthenticationError, NotFoundError, RateLimitError, ServerError,
  ConnectionError, TimeoutError, OperationFailedError, WaitTimeoutError, WebhookVerificationError, WellfriendError,
  Operation, ToolResult, verifyWebhook, stepsHash, canonicalJson, TOOL_IDS, VERSION,
} from "../dist/esm/index.js";
import { mockApi, send, apiError, documentOf, operationOf, zipOf } from "./helpers.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const servers = [];
after(() => Promise.all(servers.map((server) => server.close())));
async function setup(routes, options = {}) {
  const api = await mockApi(routes);
  servers.push(api);
  return { api, wf: new Wellfriend({ apiKey: "wf_v2_test_key", baseUrl: api.url, ...options }) };
}
const scratch = await mkdtemp(join(tmpdir(), "wf-sdk-test-"));
const pdfPath = join(scratch, "in.pdf");
await writeFile(pdfPath, "%PDF-1.7 test document\n%%EOF\n");
const PDF_OUT = Buffer.from("%PDF-1.7 compressed\n%%EOF\n");

const happyTool = (overrides = {}) => ({
  "POST /documents": (req, res) => send(res, 201, { document: documentOf("doc_input0001"), created: true }),
  "POST /document-operations": (req, res) => send(res, 202, { operation: operationOf("queued"), accepted: true }),
  "GET /document-operations/{id}": (req, res) => send(res, 200, { operation: operationOf("completed") }),
  "GET /document-operations/{id}/outputs": (req, res) => send(res, 200, { operationId: "WF-JOB-1", outputs: [{ index: 0, documentId: "doc_input0001", versionId: "ver_output001", name: "in.pdf", mimeType: "application/pdf", sizeBytes: PDF_OUT.length }] }),
  "GET /documents/{id}/versions/{v}/content": (req, res) => { res.writeHead(200, { "content-type": "application/pdf" }); res.write(PDF_OUT.subarray(0, 8)); setTimeout(() => res.end(PDF_OUT.subarray(8)), 20); },
  ...overrides,
});

test("client basics: version, user agent, tool methods for every tool", async () => {
  assert.equal(VERSION, JSON.parse(readFileSync(join(here, "../package.json"), "utf8")).version);
  const { api, wf } = await setup({ "GET /documents": (req, res) => send(res, 200, { items: [], nextCursor: null }) });
  await wf.documents.list();
  assert.match(api.requests[0].headers["user-agent"], /^wellfriend-sdk-typescript\/1\.0\.0 node\//);
  assert.equal(api.requests[0].headers.authorization, "Bearer wf_v2_test_key");
  for (const id of TOOL_IDS) assert.equal(typeof wf.tools[id.replace(/-([a-z0-9])/g, (_, c) => c.toUpperCase())], "function", id);
  const cjs = createRequire(import.meta.url)("../dist/cjs/index.js");
  assert.equal(typeof new cjs.Wellfriend({ apiKey: "x" }).tools.compressPdf, "function");
});

test("compressPdf: upload, run, wait and stream the result to disk", async () => {
  const { api, wf } = await setup(happyTool());
  const out = join(scratch, "out.pdf");
  const result = await wf.tools.compressPdf(pdfPath, { profile: "medium" });
  assert.ok(result instanceof ToolResult);
  assert.deepEqual(await result.save(out), [out]);
  assert.deepEqual(await readFile(out), PDF_OUT);
  const upload = api.of("POST /documents")[0];
  assert.equal(upload.headers["content-type"], "application/pdf");
  assert.equal(upload.headers["x-wellfriend-filename"], "in.pdf");
  assert.equal(upload.headers["content-length"], String((await stat(pdfPath)).size));
  assert.ok(upload.headers["idempotency-key"]);
  const create = api.of("POST /document-operations")[0];
  assert.deepEqual(create.json.parameters, { profile: "medium" });
  assert.equal(create.json.toolId, "compress-pdf");
  assert.equal(create.json.documentId, "doc_input0001");
  assert.equal(create.json.idempotencyKey, create.headers["idempotency-key"]);
  assert.equal(result.outputs[0].filename, "in.pdf");
  assert.equal(result.operation.id, "WF-JOB-1");
});

test("content type comes from the filename, never hard-coded to PDF", async () => {
  const { api, wf } = await setup(happyTool());
  await wf.tools.resizeImage({ data: Buffer.from([0x89, 0x50, 0x4e, 0x47, 1, 2, 3]), filename: "photo.png" }, { width: 100 });
  assert.equal(api.of("POST /documents")[0].headers["content-type"], "image/png");
  await wf.tools.resizeImage(new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 1]), { width: 100 });
  assert.equal(api.of("POST /documents")[1].headers["content-type"], "image/jpeg");
  assert.equal(api.of("POST /documents")[1].headers["x-wellfriend-filename"], "file.jpg");
});

test("a stored document is used without uploading; merge sends further inputs", async () => {
  const { api, wf } = await setup(happyTool());
  await wf.tools.mergePdf(["doc_aaaaaaaa", { documentId: "doc_bbbbbbbb", versionId: "ver_b" }, pdfPath]);
  const body = api.of("POST /document-operations")[0].json;
  assert.equal(body.documentId, "doc_aaaaaaaa");
  assert.deepEqual(body.inputs, [{ documentId: "doc_bbbbbbbb", versionId: "ver_b" }, { documentId: "doc_input0001", versionId: "ver_input0001" }]);
  assert.equal(api.of("POST /documents").length, 1);
  await assert.rejects(wf.tools.compressPdf([pdfPath, pdfPath]), /takes 1 input file; got 2/);
});

test("retries reuse one idempotency key; non-keyed writes are not retried", async () => {
  const { api, wf } = await setup(happyTool({
    "POST /document-operations": [apiError(503, "PLATFORM_TEMPORARILY_UNAVAILABLE", "Try again."), apiError(524, "EDGE_TIMEOUT", "A timeout occurred."), apiError(429, "RATE_LIMITED", "Slow down.", { headers: { "retry-after": "0" } }), (req, res) => send(res, 202, { operation: operationOf("completed"), accepted: true })],
    "POST /workflows/validate": apiError(503, "PLATFORM_TEMPORARILY_UNAVAILABLE", "Try again."),
  }));
  await new Wellfriend({ apiKey: "k", baseUrl: api.url, maxRetries: 3 }).tools.compressPdf("doc_input0001");
  const attempts = api.of("POST /document-operations");
  assert.equal(attempts.length, 4);
  assert.equal(new Set(attempts.map((r) => r.headers["idempotency-key"])).size, 1);
  assert.equal(new Set(attempts.map((r) => r.json.idempotencyKey)).size, 1);
  await assert.rejects(wf.workflows.validate({ schemaVersion: "x" }), ServerError);
  assert.equal(api.of("POST /workflows/validate").length, 1);
  await wf.tools.compressPdf("doc_input0001", {}, { idempotencyKey: "my-key-0001" });
  assert.equal(api.of("POST /document-operations").at(-1).headers["idempotency-key"], "my-key-0001");
});

test("GET requests retry network errors; maxRetries bounds them", async () => {
  let calls = 0;
  const { api, wf } = await setup({ "GET /documents": (req, res) => { calls++; if (calls < 3) return req && res.socket.destroy(); send(res, 200, { items: [{ id: "doc_1" }], nextCursor: null }); } });
  const page = await wf.documents.list();
  assert.equal(page.items[0].id, "doc_1");
  assert.equal(calls, 3);
  const strict = new Wellfriend({ apiKey: "k", baseUrl: api.url, maxRetries: 0 });
  calls = 0;
  await assert.rejects(strict.documents.list(), ConnectionError);
});

test("errors are typed and carry the API's code, message and reference", async () => {
  const { wf } = await setup({
    "POST /document-operations": apiError(400, "OPERATION_INPUT_INVALID", "parameters.level must be one of screen, ebook"),
    "GET /documents/{id}": apiError(404, "DOCUMENT_NOT_FOUND", "The document was not found."),
    "GET /documents": apiError(401, "AUTHENTICATION_REQUIRED", "Use an active key."),
    "GET /usage": apiError(429, "RATE_LIMITED", "Retry after 39 s.", { headers: { "retry-after": "39" }, details: { retryAfterSeconds: 39 } }),
    "GET /keys": apiError(500, "INTERNAL", "Boom."),
    "POST /workflows/{id}/publish": (req, res) => send(res, 422, { valid: false, errors: [{ code: "WORKFLOW_MAPPING_FIELD_UNKNOWN", path: "edges[0]", message: "Mappings must reference declared fields." }] }),
  }, { maxRetries: 0 });
  const invalid = await wf.tools.compressPdf("doc_input0001", { level: "nope" }).catch((error) => error);
  assert.ok(invalid instanceof ValidationError && invalid instanceof BadRequestError && invalid instanceof APIError && invalid instanceof WellfriendError);
  assert.equal(invalid.status, 400);
  assert.equal(invalid.code, "OPERATION_INPUT_INVALID");
  assert.equal(invalid.message, "parameters.level must be one of screen, ebook (reference ref_test123)");
  assert.equal(invalid.referenceId, "ref_test123");
  await assert.rejects(wf.documents.get("doc_missing1"), NotFoundError);
  await assert.rejects(wf.documents.list(), AuthenticationError);
  const limited = await wf.usage.get().catch((error) => error);
  assert.ok(limited instanceof RateLimitError);
  assert.equal(limited.retryAfter, 39);
  await assert.rejects(wf.keys.list(), ServerError);
  const publish = await wf.workflows.publish("wf_1").catch((error) => error);
  assert.ok(publish instanceof ValidationError);
  assert.match(publish.message, /edges\[0\]: Mappings must reference declared fields/);
});

test("a missing key fails at the first request and says where to create one", async () => {
  const api = await mockApi({});
  servers.push(api);
  const previous = process.env.WELLFRIEND_API_KEY;
  delete process.env.WELLFRIEND_API_KEY;
  const wf = new Wellfriend({ baseUrl: api.url });
  if (previous !== undefined) process.env.WELLFRIEND_API_KEY = previous;
  const error = await wf.documents.list().catch((e) => e);
  assert.ok(error instanceof AuthenticationError);
  assert.match(error.message, /dashboard\/developer-api\/keys/);
  assert.equal(api.requests.length, 0);
});

test("timeouts: a slow response raises TimeoutError; a stalled download raises it too", async () => {
  const { wf } = await setup({
    "GET /documents": (req, res) => setTimeout(() => send(res, 200, { items: [], nextCursor: null }), 600),
    "GET /documents/{id}/versions/{v}/content": (req, res) => { res.writeHead(200, { "content-type": "application/pdf" }); res.write("%PDF"); },
  }, { timeout: 150, maxRetries: 0 });
  await assert.rejects(wf.documents.list(), TimeoutError);
  const file = await wf.documentVersions.download("doc_1", "ver_1");
  await assert.rejects(file.bytes(), TimeoutError);
});

test("a slow but steady download is not cut off by the request timeout", async () => {
  const { wf } = await setup({
    "GET /documents/{id}/versions/{v}/content": (req, res) => {
      res.writeHead(200, { "content-type": "application/octet-stream" });
      let n = 0;
      const timer = setInterval(() => { res.write(Buffer.alloc(1000, n)); if (++n === 8) { clearInterval(timer); res.end(); } }, 60);
    },
  }, { timeout: 200, maxRetries: 0 });
  const file = await wf.documentVersions.download("doc_1", "ver_1");
  const path = await file.save(join(scratch, "slow.bin"));
  assert.equal((await stat(path)).size, 8000);
});

test("resumable upload: parts in order, per-part checksums, one failed part retried alone", async () => {
  const size = 2500;
  const content = Buffer.alloc(size);
  for (let i = 0; i < size; i++) content[i] = i % 251;
  const big = join(scratch, "big.pdf");
  await writeFile(big, content);
  const parts = new Map();
  let failedOnce = false;
  const { api, wf } = await setup(happyTool({
    "POST /uploads": (req, res) => send(res, 201, { uploadId: "upload_1", status: "uploading", filename: req.json.filename, contentType: req.json.contentType, sizeBytes: req.json.sizeBytes, partSizeBytes: 1024, partCount: 3, receivedParts: [], expiresAt: "x" }),
    "GET /uploads/{id}": (req, res) => send(res, 200, { uploadId: "upload_1", status: "uploading", partSizeBytes: 1024, partCount: 3, receivedParts: [], sizeBytes: size, expiresAt: "x" }),
    "PUT /uploads/{id}/parts/{n}": (req, res) => {
      const index = Number(req.path.split("/").at(-1));
      if (index === 1 && !failedOnce) { failedOnce = true; return apiError(503, "UPLOAD_STORAGE_UNAVAILABLE", "Retry.")(req, res); }
      assert.equal(req.headers["x-part-sha256"], createHash("sha256").update(req.body).digest("hex"));
      parts.set(index, req.body);
      send(res, 200, { uploadId: "upload_1", receivedParts: [...parts.keys()] });
    },
    "POST /uploads/{id}/complete": (req, res) => send(res, 201, { document: documentOf("doc_big00001"), created: true }),
  }), { uploadThreshold: 1000 });
  const document = await wf.documents.upload(big);
  assert.equal(document.id, "doc_big00001");
  assert.equal(api.of("POST /documents").length, 0);
  const create = api.of("POST /uploads")[0].json;
  assert.equal(create.sha256, createHash("sha256").update(content).digest("hex"));
  assert.equal(create.sizeBytes, size);
  assert.deepEqual(Buffer.concat([parts.get(0), parts.get(1), parts.get(2)]), content);
  assert.equal(api.of("PUT /uploads/{id}/parts/{n}").length, 4);
});

test("waiting: success through states, failure raises OperationFailedError, timeout raises WaitTimeoutError", async () => {
  const { wf } = await setup(happyTool({
    "GET /document-operations/{id}": [(req, res) => send(res, 200, { operation: operationOf("queued") }), (req, res) => send(res, 200, { operation: operationOf("running") }), (req, res) => send(res, 200, { operation: operationOf("completed") })],
  }));
  const states = [];
  const result = await wf.tools.compressPdf("doc_input0001", {}, { onProgress: (event) => states.push(event.state) });
  assert.deepEqual(states, ["queued", "running", "completed"]);
  assert.equal(result.operation.state, "completed");

  const failing = await setup(happyTool({ "GET /document-operations/{id}": (req, res) => send(res, 200, { operation: operationOf("failed", { errorCode: "PDF_ENCRYPTED", errorMessage: "The PDF needs a password." }) }) }));
  const failure = await failing.wf.tools.compressPdf("doc_input0001").catch((error) => error);
  assert.ok(failure instanceof OperationFailedError);
  assert.equal(failure.code, "PDF_ENCRYPTED");
  assert.equal(failure.operation.id, "WF-JOB-1");

  const slow = await setup(happyTool({ "GET /document-operations/{id}": (req, res) => send(res, 200, { operation: operationOf("running") }) }));
  const timeout = await slow.wf.tools.compressPdf("doc_input0001", {}, { waitTimeout: 400 }).catch((error) => error);
  assert.ok(timeout instanceof WaitTimeoutError);
  assert.equal(timeout.id, "WF-JOB-1");
});

test("wait: false returns the Operation; operation.wait() resumes", async () => {
  const { wf } = await setup(happyTool());
  const operation = await wf.tools.compressPdf("doc_input0001", {}, { wait: false });
  assert.ok(operation instanceof Operation);
  assert.equal(operation.state, "queued");
  const result = await operation.wait();
  assert.equal(result.operation.state, "completed");
  const again = await wf.documentOperations.wait("WF-JOB-1");
  assert.equal(again.outputs.length, 1);
});

test("several outputs: save(dir) writes each file, save(file) writes the archive", async () => {
  const zip = zipOf({ "parts/part-001.pdf": "%PDF-one", "parts/part-002.pdf": "%PDF-two" });
  const { wf } = await setup(happyTool({
    "GET /document-operations/{id}/outputs": (req, res) => send(res, 200, { operationId: "WF-JOB-1", outputs: [
      { index: 0, documentId: "doc_zip00001", versionId: "ver_zip00001", name: "split.zip", mimeType: "application/zip", sizeBytes: zip.length },
      { index: 1, documentId: null, versionId: null, name: "part-001.pdf", mimeType: "application/pdf", sizeBytes: 8 },
      { index: 2, documentId: null, versionId: null, name: "part-002.pdf", mimeType: "application/pdf", sizeBytes: 8 },
    ] }),
    "GET /documents/{id}/versions/{v}/content": (req, res) => { res.writeHead(200, { "content-type": "application/zip" }); res.end(zip); },
  }));
  const result = await wf.tools.splitPdf("doc_input0001");
  assert.equal(result.outputs.length, 2);
  assert.equal(result.archive.filename, "split.zip");
  const dir = join(scratch, "parts") + "/";
  const saved = await result.save(dir);
  assert.equal(saved.length, 2);
  assert.deepEqual((await readdir(dir)).sort(), ["part-001.pdf", "part-002.pdf"]);
  assert.equal(await readFile(join(dir, "part-002.pdf"), "utf8"), "%PDF-two");
  const archive = join(scratch, "split.zip");
  await result.save(archive);
  assert.deepEqual(await readFile(archive), zip);
});

test("pagination: await gives the first page, for await walks every page", async () => {
  const pages = { "": { items: [{ id: "doc_1" }, { id: "doc_2" }], nextCursor: "c2" }, c2: { items: [{ id: "doc_3" }], nextCursor: "c3" }, c3: { items: [{ id: "doc_4" }], nextCursor: null } };
  const { api, wf } = await setup({ "GET /documents": (req, res) => send(res, 200, pages[req.query.cursor ?? ""]) });
  const first = await wf.documents.list({ limit: 2 });
  assert.deepEqual(first.items.map((d) => d.id), ["doc_1", "doc_2"]);
  assert.ok(first.hasNextPage());
  const ids = [];
  for await (const document of wf.documents.list({ limit: 2 })) ids.push(document.id);
  assert.deepEqual(ids, ["doc_1", "doc_2", "doc_3", "doc_4"]);
  assert.deepEqual(api.requests.slice(1).map((r) => r.query.cursor ?? null), [null, "c2", "c3"]);
  assert.equal(api.requests[1].query.limit, "2");
  const keys = await setup({ "GET /keys": (req, res) => send(res, 200, { items: [{ id: "key_1" }] }) });
  assert.deepEqual(await keys.wf.keys.list().toArray(), [{ id: "key_1" }]);
});

test("pipelines chain operations by source: one upload, every step queued at once, wait on the last", async () => {
  let n = 0;
  const { api, wf } = await setup(happyTool({
    "POST /document-operations": (req, res) => { n++; send(res, 202, { operation: operationOf(req.json.source ? "waiting" : "queued", { id: `WF-JOB-${n}`, toolId: req.json.toolId }), accepted: true }); },
    "GET /document-operations/{id}": [(req, res) => send(res, 200, { operation: operationOf("waiting", { id: "WF-JOB-2" }) }), (req, res) => send(res, 200, { operation: operationOf("completed", { id: "WF-JOB-2", toolId: "rotate-pdf" }) })],
  }));
  const result = await wf.pipeline([{ tool: "compress-pdf" }, { tool: "rotate-pdf", params: { angle: 90 } }]).run(pdfPath, { idempotencyKey: "run-key-0001" });
  assert.equal(result.operation.id, "WF-JOB-2", "the result is the last step's operation");
  assert.equal(api.of("POST /documents").length, 1, "uploaded once");
  const [first, second] = api.of("POST /document-operations").map((request) => request.json);
  assert.deepEqual(first, { documentId: "doc_input0001", versionId: "ver_input0001", toolId: "compress-pdf", parameters: {}, idempotencyKey: "run-key-0001:step-1" });
  assert.deepEqual(second, { source: { operationId: "WF-JOB-1" }, toolId: "rotate-pdf", parameters: { angle: 90 }, idempotencyKey: "run-key-0001:step-2" });
  assert.ok(api.requests.filter((request) => request.route.startsWith("GET /document-operations/")).every((request) => request.path.startsWith("/document-operations/WF-JOB-2")), "only the last operation is polled");
  assert.equal(api.requests.filter((request) => request.path.startsWith("/workflows")).length, 0, "no workflow is created");
  assert.throws(() => wf.pipeline(["compress-pdf"]), /must be \{ tool, params\? \}/);
  assert.throws(() => wf.pipeline(Array(11).fill({ tool: "compress-pdf" })), /at most 10 steps/);
});

test("a failed pipeline step raises OperationFailedError naming the step and tool", async () => {
  let n = 0;
  const { wf } = await setup(happyTool({
    "POST /document-operations": (req, res) => { n++; send(res, 202, { operation: operationOf(req.json.source ? "waiting" : "queued", { id: `WF-JOB-${n}`, toolId: req.json.toolId }), accepted: true }); },
    "GET /document-operations/{id}": (req, res) => {
      const id = req.path.split("/")[2];
      if (id === "WF-JOB-1") return send(res, 200, { operation: operationOf("completed", { id, toolId: "compress-pdf" }) });
      if (id === "WF-JOB-2") return send(res, 200, { operation: operationOf("failed", { id, toolId: "protect-pdf", errorCode: "PASSWORD_INVALID", errorMessage: "The password is too short." }) });
      send(res, 200, { operation: operationOf("failed", { id, toolId: "rotate-pdf", errorCode: "SOURCE_FAILED", errorMessage: "The step before failed." }) });
    },
  }));
  const error = await wf.pipeline([{ tool: "compress-pdf" }, { tool: "protect-pdf" }, { tool: "rotate-pdf" }]).run("doc_input0001").catch((e) => e);
  assert.ok(error instanceof OperationFailedError);
  assert.equal(error.code, "PASSWORD_INVALID");
  assert.match(error.message, /^Step 2 \(protect-pdf\) failed: The password is too short\./);
});

test("quote sends a tool or steps and needs no key", async () => {
  const quote = { kind: "operation", operation: "document-operations.create", requestUnits: 1, credits: 0, steps: [], transfers: {}, withTransfers: { requestUnits: 3, credits: 0 }, notes: [] };
  const api = await mockApi({ "POST /quote": (req, res) => send(res, 200, { quote }) });
  servers.push(api);
  const wf = new Wellfriend({ apiKey: "", baseUrl: api.url });
  assert.equal((await wf.quote("compress-pdf", { profile: "medium" }, { pages: 4 })).requestUnits, 1);
  assert.deepEqual(api.requests[0].json, { toolId: "compress-pdf", parameters: { profile: "medium" }, file: { pages: 4 } });
  assert.equal(api.requests[0].headers.authorization, undefined);
  // The API operation webhooks.verify is verifyRemote; webhooks.verify is the local verifier.
  const named = new Wellfriend({ apiKey: "k", baseUrl: api.url });
  assert.equal(typeof named.webhooks.verifyRemote, "function");
  assert.equal(named.webhooks.verify.length, 4);
  await wf.quote([{ tool: "compress-pdf" }, { tool: "ocr-pdf" }]);
  assert.deepEqual(api.requests[1].json.steps, [{ id: "step-1", toolId: "compress-pdf" }, { id: "step-2", toolId: "ocr-pdf" }]);
});

test("webhook verification: the shared vectors, rotation, tolerance and Ed25519", () => {
  const vectors = JSON.parse(readFileSync(join(here, "../../../shared/contracts/webhooks/signature-vectors.json"), "utf8")).standardWebhooks.vectors;
  assert.ok(vectors.length >= 4);
  for (const vector of vectors) {
    const headers = { "webhook-id": vector.id, "webhook-timestamp": vector.timestamp, "webhook-signature": vector.signature };
    const check = () => verifyWebhook(vector.body, headers, vector.secret, { now: vector.now * 1000 });
    if (vector.expect === "valid") {
      if (vector.body.trim().startsWith("{")) assert.ok(check(), vector.name);
      else assert.throws(check, /not JSON/, vector.name);
    } else assert.throws(check, WebhookVerificationError, vector.name);
  }
  const wf = new Wellfriend({ apiKey: "k" });
  const secret = "whsec_" + Buffer.alloc(32, 7).toString("base64");
  const body = JSON.stringify({ specversion: "1.0", id: "evt_1", type: "com.wellfriend.webhook.test.v2", data: {} });
  const now = 1_800_000_000;
  const signature = "v1," + createHmac("sha256", Buffer.alloc(32, 7)).update(`evt_1.${now}.${body}`).digest("base64");
  const headers = new Headers({ "webhook-id": "evt_1", "webhook-timestamp": String(now), "webhook-signature": signature });
  assert.equal(wf.webhooks.verify(body, headers, ["whsec_" + Buffer.alloc(32, 1).toString("base64"), secret], { now: now * 1000 }).type, "com.wellfriend.webhook.test.v2");
  assert.throws(() => wf.webhooks.verify(body, headers, secret, { now: (now + 301) * 1000 }), /more than 300 seconds/);
  assert.throws(() => wf.webhooks.verify(body + " ", headers, secret, { now: now * 1000 }), WebhookVerificationError);
  const { publicKey, privateKey } = generateKeyPairSync("ed25519");
  const raw = publicKey.export({ format: "der", type: "spki" }).subarray(12).toString("base64");
  const edSignature = "v1a," + sign(null, Buffer.from(`evt_1.${now}.${body}`), privateKey).toString("base64");
  const edHeaders = { "webhook-id": "evt_1", "webhook-timestamp": String(now), "webhook-signature": edSignature };
  assert.equal(verifyWebhook(body, edHeaders, { publicKey: raw }, { now: now * 1000 }).id, "evt_1");
  assert.throws(() => verifyWebhook(body, edHeaders, secret, { now: now * 1000 }), WebhookVerificationError);
});

// The shapes the server stores. Each step's output is the public operation view of its job (no internal
// route, no engine identity); a run that succeeded names its result operation and holds every step's output.
test("a defined workflow run returns the result the run output names, falling back to the last step's operation", async () => {
  const step1 = operationOf("completed", { id: "WF-JOB-1", outputVersionId: "ver_step1", result: { fileName: "in.pdf", mimeType: "application/pdf", sizeBytes: 20 } });
  const step2 = operationOf("completed", { id: "WF-JOB-2", toolId: "rotate-pdf", inputVersionId: "ver_step1", outputVersionId: "ver_step2", result: { fileName: "in.pdf", mimeType: "application/pdf", sizeBytes: 20 } });
  const steps = [
    { id: "wfstep_1", nodeId: "step-1", nodeType: "action", action: "document-operations.create", state: "SUCCEEDED", output: step1 },
    { id: "wfstep_2", nodeId: "step-2", nodeType: "action", action: "document-operations.create", state: "SUCCEEDED", output: step2 },
    { id: "wfstep_3", nodeId: "done", nodeType: "completion", state: "SUCCEEDED", output: { completed: true } },
  ];
  for (const output of [
    { outputDocumentId: "doc_input0001", outputVersionId: "ver_step2", operationId: "WF-JOB-2", steps: { "step-1": step1, "step-2": step2 } },
    { steps: { "step-1": step1, "step-2": step2 } },
  ]) {
    const { api, wf } = await setup(happyTool({
      "POST /workflows": (req, res) => send(res, 201, { workflow: { id: "wf_named", status: "PUBLISHED" }, created: true }),
      "POST /workflows/{id}/runs": (req, res) => send(res, 202, { run: { id: "wfrun_9", state: "RUNNING", steps: [] } }),
      "GET /workflow-runs/{id}": (req, res) => send(res, 200, { run: { id: "wfrun_9", workflowId: "wf_named", state: "SUCCEEDED", input: {}, output, steps } }),
      "GET /document-operations/{id}": (req, res) => send(res, 200, { operation: req.path.includes("WF-JOB-2") ? step2 : step1 }),
      "GET /document-operations/{id}/outputs": (req, res) => send(res, 200, { operationId: "WF-JOB-2", outputs: [{ index: 0, documentId: "doc_input0001", versionId: "ver_step2", name: "in.pdf", mimeType: "application/pdf", sizeBytes: 20 }] }),
    }));
    const result = await wf.workflows.define("Shrink and rotate", [{ tool: "compress-pdf" }, { tool: "rotate-pdf", params: { angle: 90 } }]).run(pdfPath);
    assert.ok(result instanceof ToolResult);
    assert.equal(result.operation.id, "WF-JOB-2", "the result is the run's last operation");
    assert.equal(result.output.versionId, "ver_step2");
    assert.equal(result.run.id, "wfrun_9");
    assert.ok(api.requests.filter((request) => request.route === "GET /document-operations/{id}").every((request) => request.path.endsWith("/WF-JOB-2")), "only the result operation is read");
  }
});
