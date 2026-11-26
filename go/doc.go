// Package wellfriend is the Go client for the Wellfriend document API.
//
// Create one client and reuse it; it is safe for concurrent use:
//
//	wf, err := wellfriend.New() // reads WELLFRIEND_API_KEY
//	res, err := wf.Tools.CompressPDF(ctx, wellfriend.File("in.pdf"), nil)
//	err = res.Save(ctx, "out.pdf")
//
// Every tool has a typed method on [Client.Tools]. Each one uploads its input
// when needed, starts the operation, waits for it and returns a [ToolResult].
// Several tools in a row run as one pipeline with [Client.Pipeline].
//
// Every other endpoint is a method on a resource service, named after the
// operation: wf.Documents.List, wf.DocumentVersions.Download,
// wf.Webhooks.EndpointsCreate and so on. List methods return a [Pager] that
// fetches further pages on demand.
//
// Failed requests return an *[APIError]. Check its kind with errors.Is and
// the sentinel errors ([ErrNotFound], [ErrRateLimited], ...) or with the
// helpers ([IsNotFound], [IsRateLimited], ...).
//
// Requests are retried on network errors, 408, 429 and 5xx responses when it
// is safe: reads, and writes that carry an idempotency key, which the client
// generates for every write the API deduplicates.
package wellfriend
