// Live tests against https://wellfriend.dev/api/v2 (or WELLFRIEND_BASE_URL). Skipped without WELLFRIEND_API_KEY.
// Use a test-environment key. Real files come from WELLFRIEND_FIXTURES (a directory holding a PDF and a JPEG).
//
//   WELLFRIEND_API_KEY=wf_v2_test_... WELLFRIEND_FIXTURES=./fixtures node --test test/live.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Wellfriend, ValidationError } from "../dist/esm/index.js";

const key = process.env.WELLFRIEND_API_KEY;
const fixtures = process.env.WELLFRIEND_FIXTURES ?? "";
const pdf = join(fixtures, process.env.WELLFRIEND_FIXTURE_PDF ?? "tracemonkey.pdf");
const jpeg = join(fixtures, process.env.WELLFRIEND_FIXTURE_JPEG ?? "jpeg-example-flower.jpg");
const skip = !key ? "WELLFRIEND_API_KEY is not set" : !existsSync(pdf) || !existsSync(jpeg) ? "WELLFRIEND_FIXTURES has no test PDF and JPEG" : false;
// Test accounts allow a few billed requests a minute: wait out 429s instead of failing.
const wf = new Wellfriend({ maxRetries: 10, timeout: 120_000 });
const out = await mkdtemp(join(tmpdir(), "wf-live-"));
let stored;

test("compress a real PDF to a file: a valid, smaller PDF", { skip, timeout: 600_000 }, async () => {
  const target = join(out, "compressed.pdf");
  const result = await wf.tools.compressPdf(pdf, { profile: "medium" });
  stored = { documentId: result.operation.data.documentId };
  const [saved] = await result.save(target);
  const bytes = await readFile(saved);
  assert.equal(bytes.subarray(0, 5).toString("latin1"), "%PDF-");
  assert.match(bytes.subarray(-1024).toString("latin1"), /%%EOF/);
  const before = (await stat(pdf)).size;
  assert.ok(bytes.length < before, `expected smaller than ${before}, got ${bytes.length}`);
  console.log(`compress-pdf: ${before} -> ${bytes.length} bytes (${result.operation.id})`);
});

test("an image tool: resize a JPEG", { skip, timeout: 600_000 }, async () => {
  const result = await wf.tools.resizeImage(jpeg, { width: 200 });
  const bytes = await result.bytes();
  assert.equal(bytes[0], 0xff);
  assert.equal(bytes[1], 0xd8);
  assert.equal(result.outputs[0].contentType, "image/jpeg");
  console.log(`resize-image: ${result.outputs[0].filename}, ${bytes.length} bytes (${result.operation.id})`);
});

test("a 2-step pipeline: compress, then rotate", { skip, timeout: 900_000 }, async () => {
  const input = stored ?? pdf;
  const result = await wf.pipeline([{ tool: "compress-pdf" }, { tool: "rotate-pdf", params: { angle: 90 } }]).run(input, { waitTimeout: 5 * 60_000 });
  const [saved] = await result.save(join(out, "pipeline.pdf"));
  assert.equal((await readFile(saved)).subarray(0, 5).toString("latin1"), "%PDF-");
  console.log(`pipeline: compress-pdf then rotate-pdf, last operation ${result.operation.id} (${result.operation.toolId}), ${result.outputs[0].sizeBytes} bytes`);
});

test("a list call", { skip, timeout: 300_000 }, async () => {
  const page = await wf.documents.list({ limit: 5 });
  assert.ok(Array.isArray(page.items));
  assert.ok(page.items.length > 0);
  assert.match(page.items[0].id, /^doc_/);
  console.log(`documents.list: ${page.items.length} items, next page: ${page.hasNextPage()}`);
});

test("a bad tool parameter raises ValidationError", { skip, timeout: 300_000 }, async () => {
  const input = stored ?? pdf;
  const error = await wf.tools.compressPdf(input, { level: "nope-level" }).catch((caught) => caught);
  assert.ok(error instanceof ValidationError, `got ${error?.name}: ${error?.message}`);
  assert.equal(error.code, "OPERATION_INPUT_INVALID");
  assert.match(error.message, /\(reference ref_/);
  console.log(`ValidationError: ${error.status} ${error.code}: ${error.message}`);
});
