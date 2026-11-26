# Changelog

## 1.0.1 (2026-11-27)

- First release from the module path `wellfriend.dev/go/wellfriend`. Same API as 1.0.0.

## 1.0.0

The first stable release of `wellfriend.dev/go/wellfriend`.

- One client, `wellfriend.New`, configured with options (`WithAPIKey`, `WithBaseURL`, `WithHTTPClient`,
  `WithTimeout`, `WithMaxRetries`, `WithWaitTimeout`); the same options apply to a single call.
- A typed method and options struct for every tool (`wf.Tools.CompressPDF`, ...), and `wf.Tools.Run` for
  any tool id, returning a `ToolResult` with `Save`, `Stream`, `Bytes`, `Outputs` and `Operation`.
- Pipelines of up to 10 steps that chain operations on the server (`wf.Pipeline`), and `wf.Workflows.Define`.
- A typed method for every API operation, with typed parameters and responses, and a `Pager` with
  `iter.Seq2` support for every list.
- Streamed uploads of any size (direct, or resumable with parts retried one by one) and streamed, verified
  downloads.
- Retries with backoff, `Retry-After` and automatic idempotency keys; per-request timeouts that never cut
  a moving transfer short.
- `*APIError` with sentinel errors and `IsNotFound`-style helpers, plus typed connection, timeout,
  operation and wait errors.
- `VerifyWebhook` with typed webhook events.
