# Changelog

## 1.0.0

The first release of the Wellfriend Python SDK.

- One package, `wellfriend-document-sdk`, imported as `wellfriend`, with a sync `Wellfriend` and an async
  `AsyncWellfriend` client of the same surface.
- `wf.tools.<tool>()` for every catalog tool, typed per tool, plus `wf.tools.run()`; results save, stream or
  read the output and chain into the next tool.
- Pipelines chained on the server (`wf.pipeline(steps).run()`), `wf.workflows.define()` and `wf.quote()`.
- Streaming uploads (direct, or resumable with per-part retries) and checksum-verified streaming downloads.
- Automatic idempotency keys, retries with backoff and `Retry-After`, a typed error tree.
- Every API operation as a typed method, with auto-paging lists.
- `verify_webhook()` for Standard Webhooks signatures (HMAC-SHA256 and Ed25519) with typed events.
