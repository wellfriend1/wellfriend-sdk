package wellfriend

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"
)

// mockAPI is a local stand-in for the API.
type mockAPI struct {
	t   *testing.T
	mux *http.ServeMux
	srv *httptest.Server

	mu       sync.Mutex
	requests []recorded
}

type recorded struct {
	Method, Path string
	Header       http.Header
	Body         []byte
}

func newMockAPI(t *testing.T) *mockAPI {
	t.Helper()
	m := &mockAPI{t: t, mux: http.NewServeMux()}
	m.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		m.mu.Lock()
		m.requests = append(m.requests, recorded{Method: r.Method, Path: r.URL.Path, Header: r.Header.Clone(), Body: body})
		m.mu.Unlock()
		r.Body = io.NopCloser(&byteReader{data: body})
		m.mux.ServeHTTP(w, r)
	}))
	t.Cleanup(m.srv.Close)
	return m
}

type byteReader struct {
	data []byte
	off  int
}

func (b *byteReader) Read(p []byte) (int, error) {
	if b.off >= len(b.data) {
		return 0, io.EOF
	}
	n := copy(p, b.data[b.off:])
	b.off += n
	return n, nil
}

func (m *mockAPI) handle(pattern string, h http.HandlerFunc) { m.mux.HandleFunc(pattern, h) }

func (m *mockAPI) client(opts ...Option) *Client {
	all := append([]Option{WithAPIKey("wf_test_key"), WithBaseURL(m.srv.URL + "/api/v2")}, opts...)
	return New(all...)
}

func (m *mockAPI) calls(method, path string) []recorded {
	m.mu.Lock()
	defer m.mu.Unlock()
	var out []recorded
	for _, r := range m.requests {
		if r.Method == method && r.Path == path {
			out = append(out, r)
		}
	}
	return out
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func writeError(w http.ResponseWriter, status int, code, message string) {
	writeJSON(w, status, map[string]any{"error": map[string]any{
		"code": code, "message": message, "referenceId": "ref_123", "retryable": status >= 500,
	}})
}

// noSleep makes backoff and polling instant, recording the delays asked for.
func noSleep(t *testing.T) *[]time.Duration {
	t.Helper()
	var mu sync.Mutex
	delays := &[]time.Duration{}
	old := sleepCtx
	sleepCtx = func(ctx context.Context, d time.Duration) error {
		mu.Lock()
		*delays = append(*delays, d)
		mu.Unlock()
		return ctx.Err()
	}
	t.Cleanup(func() { sleepCtx = old })
	return delays
}

func documentJSON(id, version string) map[string]any {
	return map[string]any{
		"id": id, "title": "in.pdf", "classification": "private", "lifecycleState": "READY", "environment": "test",
		"createdAt": "2026-11-24T10:00:00Z", "updatedAt": "2026-11-24T10:00:00Z",
		"currentVersion": map[string]any{
			"id": version, "versionNumber": 1, "operation": "ingest", "mimeType": "application/pdf",
			"sizeBytes": "1234", "sha256": "ab", "pageCount": nil, "validationState": "VALID", "createdAt": "2026-11-24T10:00:00Z",
		},
	}
}

func operationJSON(id, state string) map[string]any {
	op := map[string]any{"id": id, "toolId": "compress-pdf", "state": state, "documentId": "doc_1", "inputVersionId": "ver_1",
		"parameters": map[string]any{}, "result": map[string]any{}, "createdAt": "2026-11-24T10:00:00Z"}
	if state == "completed" {
		op["outputDocumentId"], op["outputVersionId"] = "doc_1", "ver_2"
	}
	if state == "failed" {
		op["errorCode"], op["errorMessage"] = "PDF_ENCRYPTED", "The PDF is password protected."
	}
	return op
}
