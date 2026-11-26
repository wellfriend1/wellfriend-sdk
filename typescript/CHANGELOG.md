# Changelog

## 1.0.0

First stable release.

- One client, `new Wellfriend()`, configured from `WELLFRIEND_API_KEY` and `WELLFRIEND_BASE_URL` or options
  (`apiKey`, `baseUrl`, `timeout`, `maxRetries`, `waitTimeout`, `fetch`).
- `wf.tools.<tool>(input, params?, options?)` for every tool, with typed parameters: uploads the input, runs the
  tool, waits and returns a `ToolResult` (`save`, `bytes`, `text`, `stream`, `outputs`, `operation`, `usage`).
  `wf.tools.run(toolId, ...)` runs any tool; `{ wait: false }` returns an `Operation` to `wait()` on later.
- Pipelines: `wf.pipeline([{ tool, params }, ...]).run(input)` runs up to 10 tools on one file on the server,
  each step reading the previous step's output; the file is uploaded once.
- `wf.quote(...)` prices a tool run or a pipeline before you send it.
- Streamed uploads (one request up to 100 MiB, resumable 8 MiB parts above) and streamed downloads.
- Automatic idempotency keys on every write the API keys, reused across retries; retries with backoff and
  `Retry-After`; a per-request timeout that never cuts off a transfer that is still moving.
- One error tree: `WellfriendError`, `APIError` and its subclasses, `ConnectionError`, `TimeoutError`,
  `OperationFailedError`, `WaitTimeoutError`, `WebhookVerificationError`.
- Every API operation as a typed method (`wf.documents.list()`, `wf.secureLinks.create()`, ...), with auto-paging
  lists.
- `verifyWebhook` / `wf.webhooks.verify` check a delivery's signature and return the typed event.
- The `wellfriend` command: every tool, `pipeline`, `quote`, `documents`, `operations`, `webhooks verify`,
  `api`, `login`, `logout` and `whoami`, with `--json` output and stable exit codes.
- ES modules and CommonJS, with type definitions. No runtime dependencies. Node.js 20 or later.
