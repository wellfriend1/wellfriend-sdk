# Changelog

## 1.0.0

The first stable release.

- `Wellfriend::new()` (key from `WELLFRIEND_API_KEY`) and `Wellfriend::builder()` with base URL, timeout,
  retries, wait limit, upload threshold and a custom `reqwest::Client`.
- One typed method per tool on `wf.tools()`, with typed parameters; `run`, `start`, `request` (assets) and
  `ToolResult` with streaming `save`, `bytes` and `stream`.
- Pipelines: `wf.pipeline(steps).run(input)` chains operations on one upload; `wf.workflows().define(name, steps)`.
- Typed methods for every API operation, typed models, `Page<T>` lists and auto-paging `stream` methods.
- Streaming uploads (direct up to 100 MiB, resumable multipart above, parts retried) and streaming downloads.
- Retries with exponential backoff and full jitter, `Retry-After`, automatic idempotency keys and per-call
  `RequestOptions`.
- One `Error` enum with `status()`, `code()` and `reference_id()`.
- `verify_webhook` and `WebhookVerifier` (secret rotation) returning typed events.
- `wf.quote(...)` prices a run before sending it.
