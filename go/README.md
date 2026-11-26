# Wellfriend Go SDK

The Go client for the [Wellfriend document API](https://wellfriend.dev/docs/developer-api): every tool,
pipelines, uploads and downloads of any size, typed results and errors, and webhook verification.
It has no dependencies outside the Go standard library.

## Install

```sh
go get wellfriend.dev/go/wellfriend@latest
```

Go 1.25 or later. Create an API key at <https://wellfriend.dev/dashboard/developer-api/keys> and put it
in `WELLFRIEND_API_KEY`.

## Quickstart

```go
wf := wellfriend.New()
res, err := wf.Tools.CompressPDF(ctx, wellfriend.File("in.pdf"), nil)
err = res.Save(ctx, "out.pdf")
```

`New` reads `WELLFRIEND_API_KEY` (and `WELLFRIEND_BASE_URL`, default `https://wellfriend.dev/api/v2`).
Configure it with options:

```go
wf := wellfriend.New(
	wellfriend.WithAPIKey(key),
	wellfriend.WithTimeout(30*time.Second), // per request, never a whole transfer
	wellfriend.WithMaxRetries(3),
	wellfriend.WithHTTPClient(httpClient),  // leave its Timeout at zero
)
```

A client is safe for concurrent use; create one and reuse it. Every method takes a `context.Context`
first, and the same options as its last arguments, for that call only:
`wf.Documents.Get(ctx, id, wellfriend.WithTimeout(5*time.Second))`.

## Tools

Every tool has a typed method on `wf.Tools` and a typed options struct, `<Tool>Params`. Every option is a
pointer, so an option you leave out is left to the API's default. `wellfriend.Ptr`, `String`, `Bool`,
`Float64` and `Int64` make the pointers.

```go
res, err := wf.Tools.CompressPDF(ctx, wellfriend.File("report.pdf"), &wellfriend.CompressPDFParams{
	Profile:     wellfriend.Ptr(wellfriend.CompressPDFProfileAggressiveLossless),
	FastWebView: wellfriend.Bool(true),
})

res, err = wf.Tools.MergePDF(ctx, []wellfriend.FileInput{
	wellfriend.File("a.pdf"), wellfriend.File("b.pdf"),
}, nil)

res, err = wf.Tools.ResizeImage(ctx, wellfriend.File("photo.jpg"), &wellfriend.ResizeImageParams{Width: wellfriend.Float64(800)})
```

Each tool method uploads its input when needed, starts the operation, waits for it (polling with backoff
for up to 15 minutes, see `WithWaitTimeout`) and returns a `*ToolResult`:

| | |
|---|---|
| `res.Save(ctx, path)` | streams the result to a file; given a directory, writes each file of a multi-file result under its own name |
| `res.Stream(ctx)` | an `io.ReadCloser` of the result |
| `res.Bytes(ctx)` | the result in memory |
| `res.Outputs` | the stored outputs: document id, version id, name, media type, size |
| `res.Operation` | the operation (`ID`, `State`, `Result`, ...) |
| `res.Usage` | what the run cost, when the API reports it |

`wf.Tools.Run(ctx, wellfriend.ToolCompressPDF, input, params)` runs any tool by id; `params` is `nil`, a
`wellfriend.Params` map, or the tool's typed struct.

To start work and come back later, pass `wellfriend.WithoutWait()` and call `res.Wait(ctx)`, or resume
from another process with `wf.DocumentOperations.Wait(ctx, operationID)`.

`wf.Quote(ctx, &wellfriend.PricingQuoteParams{...})` returns what a run costs before you send it.

## Pipelines

A pipeline runs several tools on one file, each step reading the previous step's output:

```go
res, err := wf.Pipeline(
	&wellfriend.CompressPDFParams{},
	wellfriend.Step{Tool: "rotate-pdf", Params: wellfriend.Params{"angle": "90"}},
).Run(ctx, wellfriend.File("scan.pdf"))
```

The input is uploaded once. Every step starts at once: the first reads the input, each next one reads the
previous step's output on the server (it waits there until that output exists), and the client waits only
for the last step and returns its result; `res.Steps` lists every step's operation. A failed step returns an
`*OperationFailedError` whose `Step` and `ToolID` name it. A pipeline has at most 10 steps. Each step's
idempotency key is the call's key plus the step number.

`wf.Workflows.Define(ctx, name, steps...)` saves the same steps as a published workflow, for runs started
with `wf.WorkflowRuns.Create`.

## Files

A `FileInput` is any of:

| | |
|---|---|
| `wellfriend.File("in.pdf")` | a local file, streamed from disk |
| `wellfriend.Files("a.pdf", "b.pdf")` | several local files, for tools that read more than one |
| `wellfriend.Bytes("in.pdf", data)` | bytes in memory |
| `wellfriend.Reader("in.pdf", r)` / `ReaderSize(name, r, n)` | a stream |
| `wellfriend.ExistingDocument(docID, versionID)` or a `*Document` | a document already stored |
| `wellfriend.Inputs(...)` | a group of any of these |

The content type comes from the file name's extension (override it with `wellfriend.WithContentType`).

`wf.Documents.Upload(ctx, input, nil)` stores a file and returns its `*Document`. Up to 100 MiB it is one
streamed request; above that it is a resumable upload whose part size the API sets, with each part retried
on its own and the SHA-256 sent for the API to check. Files are never held in memory whole; a stream of
unknown length is first copied to a temporary file.

`wf.DocumentVersions.Download(ctx, docID, versionID)` returns a `*Download`: an `io.ReadCloser` with
`ContentType`, `ContentLength` and `Filename`, and `Save(path)`, which writes the file only once it is
complete and matches the SHA-256 the API reports.

## Errors

A response with an error status is an `*APIError` with `StatusCode`, `Code`, `Message`, `ReferenceID`,
`Details`, `RetryAfter` and `Header`. Its message ends with `(reference <id>)`; quote it to support.

```go
_, err := wf.Documents.Get(ctx, "doc_missing")
var apiErr *wellfriend.APIError
switch {
case wellfriend.IsNotFound(err): // also errors.Is(err, wellfriend.ErrNotFound)
case errors.As(err, &apiErr):
	log.Printf("%d %s: %v", apiErr.StatusCode, apiErr.Code, err)
}
```

| check | status |
|---|---|
| `IsBadRequest` / `ErrBadRequest` | 400 |
| `IsAuthentication` / `ErrAuthentication` | 401, or no API key |
| `IsPermissionDenied` / `ErrPermissionDenied` | 403 |
| `IsNotFound` / `ErrNotFound` | 404 |
| `IsConflict` / `ErrConflict` | 409 |
| `IsValidation` / `ErrValidation` | 422, and 400 `OPERATION_INPUT_INVALID` (an invalid tool option) |
| `IsRateLimited` / `ErrRateLimited` | 429 |
| `IsServerError` / `ErrServer` | 5xx |

Other failures have their own types: `*ConnectionError` (network or TLS), `*TimeoutError` (no progress
within the timeout), `*OperationFailedError` (an operation or pipeline that ended failed or cancelled, with
`Code`, `Message` and the `Operation` or `Run`), `*WaitTimeoutError` (waiting ran out; it carries the
operation or run id to resume with) and `*WebhookVerificationError`. Go has no exception hierarchy, so the
error kinds the other Wellfriend SDKs model as subclasses of `APIError` are the sentinel errors above.

## Retries and timeouts

Failed requests are retried up to `WithMaxRetries` times (default 2) after network errors and 408, 429,
500, 502, 503, 504 and 520 to 524 responses, with exponential backoff and full jitter (0.5 s base, 8 s
cap), or after the delay a `Retry-After` header asks for. Reads are retried; a write is retried only when
it carries an idempotency key.

The client generates an idempotency key for every write the API deduplicates and reuses it for each retry
of that call, so a retried write never runs twice. Set your own to make a repeated call return the
original result: `wellfriend.WithIdempotencyKey("order-1234")`.

`WithTimeout` (default 60 s) bounds an ordinary call as a whole. For uploads and downloads it bounds
connecting, waiting for the response and each pause in the stream, never the whole transfer, so a large
file can take as long as it needs while it keeps moving. The default HTTP client has no overall timeout
for the same reason.

## Webhooks

```go
func handle(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body) // the raw bytes, before any JSON parsing
	event, err := wellfriend.VerifyWebhook(body, r.Header, os.Getenv("WELLFRIEND_WEBHOOK_SECRET"))
	if err != nil {
		http.Error(w, "invalid signature", http.StatusBadRequest)
		return
	}
	w.WriteHeader(http.StatusNoContent) // answer first, then do the work
	data, _ := event.DecodeData()
	if done, ok := data.(*wellfriend.DocumentOperationCompletedV2Data); ok {
		log.Println("operation", done.OperationID, "finished")
	}
}
```

`VerifyWebhook` (also `wf.Webhooks.Verify`) checks the `webhook-id`, `webhook-timestamp` and
`webhook-signature` headers and a timestamp within 5 minutes. During a secret rotation pass both secrets.
A secret is the endpoint's `whsec_...` signing secret, or, for an endpoint signed with Ed25519, its public
key. `event.Type` is an `EventType` with a constant per event (`wellfriend.EventDocumentOperationCompletedV2`),
and `DecodeData` returns the typed payload of each.

## All resources

Every API operation is a method named after it: operation `<group>.<action>` is
`wf.<Group>.<Action>`, for example `documents.list` is `wf.Documents.List` and `document-versions.download`
is `wf.DocumentVersions.Download`. Parameters are typed structs, `<Group><Action>Params`. Responses are
typed where the API describes them; every response struct keeps the raw JSON in `Raw`, and an undocumented
response is an `*Object` you can `Decode` into your own type.

List methods return a `*Pager` that fetches further pages only as needed:

```go
for doc, err := range wf.Documents.List(ctx, &wellfriend.DocumentsListParams{Q: wellfriend.String("invoice")}).All() {
	if err != nil {
		return err
	}
	fmt.Println(doc.ID, doc.Title)
}
```

or `pager.Next()`, `pager.Current()` and `pager.Err()`.

Services: `Documents`, `DocumentVersions`, `DocumentOperations`, `DocumentAnalytics`, `Uploads`,
`Workflows`, `WorkflowRuns`, `WorkflowApprovals`, `Webhooks`, `SecureLinks`, `EmbedSessions`, `Embeds`,
`Templates`, `Forms`, `Annotations`, `SignatureRequests`, `DealRooms`, `Rooms`, `Portals`, `Esign`,
`Connectors`, `Keys`, `Usage`, `Logs`, `Pricing` and `Platform`. The full list is in
[`sdk-methods.json`](sdk-methods.json) and on [pkg.go.dev](https://pkg.go.dev/wellfriend.dev/go/wellfriend). A TOOL
embed session (one tool workspace in your page) is `wf.EmbedSessions.CreateTool(ctx, &wellfriend.ToolEmbedSessionParams{...})`.

The command-line tool is the `wellfriend` binary of the npm package `wellfriend-document-sdk`.
