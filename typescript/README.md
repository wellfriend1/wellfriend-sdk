# Wellfriend for Node.js

The official TypeScript and JavaScript SDK for the Wellfriend document API, and the `wellfriend` command line.
Every PDF and image tool is one typed call: the SDK uploads your file, runs the tool, waits for it and hands you
the result.

## Install

```sh
npm install wellfriend-document-sdk
```

Node.js 20 or later. No runtime dependencies. ES modules and CommonJS both work, with full type definitions.

Create an API key at https://wellfriend.dev/dashboard/developer-api/keys and set it as `WELLFRIEND_API_KEY`.
A test key (`wf_v2_test_...`) works on test data and is never charged.

## Quickstart

```ts
import { Wellfriend } from "wellfriend-document-sdk";

const wf = new Wellfriend();
await wf.tools.compressPdf("in.pdf").then((r) => r.save("out.pdf"));
```

```js
const { Wellfriend } = require("wellfriend-document-sdk"); // CommonJS
```

`new Wellfriend()` reads `WELLFRIEND_API_KEY` (and `WELLFRIEND_BASE_URL`, default
`https://wellfriend.dev/api/v2`). Pass options to set them in code:

```ts
const wf = new Wellfriend({ apiKey: process.env.MY_KEY, timeout: 30_000, maxRetries: 3 });
```

## Tools

`wf.tools` has one method per tool, with its parameters typed from the tool catalog:

```ts
const result = await wf.tools.compressPdf("report.pdf", { profile: "medium" });
await result.save("report-small.pdf");

await wf.tools.mergePdf(["a.pdf", "b.pdf", "c.pdf"]).then((r) => r.save("merged.pdf"));
await wf.tools.resizeImage("photo.jpg", { width: 800 }).then((r) => r.save("photo-800.jpg"));
const text = await wf.tools.pdfToText("scan.pdf").then((r) => r.text());

// Any tool by id:
await wf.tools.run("rotate-pdf", "in.pdf", { angle: 90 });
```

Every tool method is `tools.<tool>(input, params?, options?)`:

- `input` is a path, bytes (`Uint8Array`/`Buffer`), a `Blob`, a stream (`fs.createReadStream(path)`, or
  `{ data: stream, filename }`), or a stored document (`"doc_..."`, `{ documentId, versionId? }`, or a `Document`).
  Tools that read several files (merge) take an array. The content type comes from the filename.
- `params` are the tool's options. `wf.tools.spec("compress-pdf")` lists them at run time; the
  [tool reference](https://wellfriend.dev/docs/developer-api/tools) documents every one.
- `options` is the request options (below) plus `wait`, `waitTimeout`, `assets` (a tool's extra files, such as
  `{ watermarkImage: "logo.png" }`), `filename` and `onProgress`.

The result is a `ToolResult`:

| | |
| --- | --- |
| `result.save(path)` | Streams the output to a file. With several outputs (split, PDF to images), a directory receives each file under its own name. Returns the paths written. |
| `result.bytes()`, `result.text()`, `result.stream()` | The output in memory, as text, or as a stream. |
| `result.outputs` | Each output: `documentId`, `versionId`, `filename`, `contentType`, `sizeBytes`. |
| `result.operation` | The `Operation` that ran (`id`, `state`, `toolId`, `data`). |
| `result.usage` | Request units and credits, when the API reports them. |

To start a long job and come back later:

```ts
const operation = await wf.tools.ocrPdf("big-scan.pdf", { language: "eng" }, { wait: false });
// ... later, even in another process:
const result = await wf.documentOperations.wait(operation.id);
```

Ask what a run costs before you send it (free, no key needed):

```ts
const quote = await wf.quote("ocr-pdf", {}, { pages: 40 });
console.log(quote.requestUnits, quote.credits);
```

## Pipelines

Run several tools on one file, on the server. The file is uploaded once, and each step reads the previous
step's output where it is stored, so nothing moves in between:

```ts
const result = await wf
  .pipeline([{ tool: "compress-pdf" }, { tool: "rotate-pdf", params: { angle: 90 } }])
  .run("in.pdf");
await result.save("out.pdf");
```

All steps are queued at once; each one starts when the step before completes. If a step fails, the steps after
it are not run (and not charged), and `OperationFailedError` names the step. A pipeline has at most 10 steps.
Retrying `run` with the same `{ idempotencyKey }` never runs a step twice.

## Files

Uploads stream from disk and never hold the whole file in memory. Files up to 100 MiB go in one request; larger
files use the resumable upload: 8 MiB parts, each with its own checksum, each retried on its own.

```ts
const document = await wf.documents.upload("annual-report.pdf", { title: "Annual report" });
const result = await wf.tools.compressPdf(document); // reuse the stored document: nothing is uploaded again
```

Downloads stream too:

```ts
const file = await wf.documents.download("doc_...");          // the current version
await file.save("copy.pdf");
const version = await wf.documentVersions.download("doc_...", "ver_...");
```

Lists return a page you can `await`, or walk to the end with `for await`:

```ts
const page = await wf.documents.list({ limit: 20 });
for await (const document of wf.documents.list({ q: "invoice" })) console.log(document.id, document.title);
```

## Errors

Every error is a `WellfriendError`. Errors from the API carry the HTTP status, the API's code, its message and a
reference id to quote to Support:

```
WellfriendError
├─ APIError            status, code, message, referenceId, details, headers
│  ├─ BadRequestError (400) / ValidationError (422, and 400 *_INVALID codes)
│  ├─ AuthenticationError (401)    PermissionDeniedError (403)
│  ├─ NotFoundError (404)          ConflictError (409)
│  ├─ RateLimitError (429, retryAfter)
│  └─ ServerError (5xx)
├─ ConnectionError     (network or TLS; `cause` holds the original error)
├─ TimeoutError        (a request timed out)
├─ OperationFailedError (the tool or pipeline failed or was cancelled; code, message, operation)
├─ WaitTimeoutError    (still running after the wait limit; `id` resumes)
└─ WebhookVerificationError
```

```ts
import { ValidationError, OperationFailedError } from "wellfriend-document-sdk";

try {
  await wf.tools.compressPdf("in.pdf", { level: "ebook" });
} catch (error) {
  if (error instanceof ValidationError) console.error("Fix the request:", error.message);
  else if (error instanceof OperationFailedError) console.error("The tool failed:", error.code);
  else throw error;
}
```

## Retries and timeouts

- Network errors and 408, 429, 500, 502, 503, 504 and 520-524 answers are retried twice by default (`maxRetries`), with
  exponential backoff and full jitter (0.5 s base, 8 s cap), waiting out `Retry-After` when the API sends it.
- Reads are always retried. A write is retried only when it carries an idempotency key, and the SDK gives every
  write the API keys an automatic one (a UUID), reused for each retry of that call. Set your own with
  `{ idempotencyKey }`.
- `timeout` (default 60 s) limits connecting, waiting for the response headers and each pause in a transfer. It
  never cuts off a large upload or download that is still moving.
- Tool and pipeline calls wait up to 15 minutes (`waitTimeout`), polling from 0.5 s to 5 s.

Every method takes the same last argument:

```ts
await wf.documents.get("doc_...", { timeout: 10_000, maxRetries: 5, signal: AbortSignal.timeout(20_000), headers: {} });
await wf.tools.compressPdf("in.pdf", {}, { idempotencyKey: "nightly-2026-11-24-report" });
```

## Webhooks

Verify each delivery with the endpoint's signing secret and get the typed event. Pass the raw body exactly as
received:

```ts
import express from "express";
import { verifyWebhook, WebhookVerificationError } from "wellfriend-document-sdk";

app.post("/wellfriend/webhooks", express.raw({ type: "*/*" }), (req, res) => {
  try {
    const event = verifyWebhook(req.body, req.headers, process.env.WELLFRIEND_WEBHOOK_SECRET!);
    if (event.type === "com.wellfriend.document-operation.completed.v2") console.log(event.data.outputDocumentId);
    res.sendStatus(204);
  } catch (error) {
    if (error instanceof WebhookVerificationError) return res.sendStatus(400);
    throw error;
  }
});
```

`wf.webhooks.verify(...)` is the same function. During a secret rotation pass both secrets as an array. Timestamps
more than 5 minutes from your clock are refused. For an endpoint signed with Ed25519, pass `{ publicKey }`.

## All resources

Every API operation has a method, named after its operation id: `documents.list` is `wf.documents.list()`,
`document-versions.download` is `wf.documentVersions.download()`, `webhooks.endpoints.create` is
`wf.webhooks.endpoints.create()`. Path parameters come first, then the request parameters, then the options:

```ts
await wf.secureLinks.create({ documentId: "doc_...", authenticationMode: "PUBLIC_UNLISTED" });
await wf.webhooks.endpoints.list();
await wf.workflowRuns.get("wfrun_...");
await wf.usage.get();
```

The namespaces: `annotations`, `connectors`, `dealRooms`, `documentAnalytics`, `documentOperations`,
`documentVersions`, `documents`, `embedSessions`, `embeds`, `esign`, `forms`, `keys`, `logs`, `platform`,
`portals`, `pricing`, `rooms`, `secureLinks`, `signatureRequests`, `templates`, `uploads`, `usage`, `webhooks`,
`workflowApprovals`, `workflowRuns`, `workflows`. The server-side signature check is
`wf.webhooks.verifyRemote()`. A TOOL embed session (one tool workspace in your page) is
`wf.embedSessions.createTool({ toolId, parentOrigin, preset, lockedParameters })`. Request and response types are
exported for each method.

The browser loader for embedding a tool in your page is `wellfriend-document-sdk/embed`.

## Command line

The package installs the `wellfriend` command:

```sh
npm install -g wellfriend-document-sdk
wellfriend login                                   # stores your key, readable only by you
wellfriend compress-pdf in.pdf -o out.pdf
wellfriend resize-image photo.jpg --param width=800
wellfriend merge-pdf a.pdf b.pdf -o merged.pdf
wellfriend pipeline in.pdf --step compress-pdf --step rotate-pdf --param angle=90 -o out.pdf
wellfriend quote ocr-pdf --pages 40
wellfriend documents list
wellfriend operations wait WF-JOB-123 -o result.pdf
wellfriend api GET /usage                          # any other endpoint
```

`wellfriend --help` lists everything, and `wellfriend <command> --help` (for example
`wellfriend compress-pdf --help`) shows a command's options. Results always go to a file: `-o`, or
`<input>-<tool>.<ext>` by default. Add `--json` for machine-readable output. Progress goes to stderr.

Exit codes: `0` success, `1` API or tool failure, `2` usage error, `3` authentication error.

The key comes from `WELLFRIEND_API_KEY`, else from `wellfriend login`. The command never takes a key as an
argument, so it never lands in your shell history.

## License

MIT
