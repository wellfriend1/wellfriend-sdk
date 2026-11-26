# Changelog

## 1.0.0 (2026-11-24)

A rebuild of all four SDKs to one design.

- One package, one import and one client per language: `wellfriend-document-sdk` on npm, PyPI and crates.io,
  imported as `wellfriend`; Go module `wellfriend.dev/go/wellfriend` (tag `go/v1.0.1`).
- One call per job: `wf.tools.compressPdf("in.pdf")` (and the same in every language) uploads, runs, waits and
  returns the result, which saves to a file.
- Pipelines run several tools on one file; typed resources cover every API operation; one webhook verifier.
- Automatic idempotency keys and retries, one error tree, streamed uploads and downloads.
- One command line tool, `wellfriend`, in the npm package.

Each folder has its own CHANGELOG with the details.
