package wellfriend

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestRetriesReuseOneIdempotencyKey(t *testing.T) {
	noSleep(t)
	api := newMockAPI(t)
	var n atomic.Int32
	api.handle("POST /api/v2/document-operations", func(w http.ResponseWriter, r *http.Request) {
		if n.Add(1) <= 2 {
			writeError(w, http.StatusServiceUnavailable, "PLATFORM_TEMPORARILY_UNAVAILABLE", "Try again.")
			return
		}
		writeJSON(w, http.StatusAccepted, map[string]any{"operation": operationJSON("op_1", "queued"), "accepted": true})
	})
	wf := api.client()
	res, err := wf.DocumentOperations.Create(context.Background(), &DocumentOperationsCreateParams{DocumentID: String("doc_1"), ToolID: ToolCompressPDF})
	if err != nil {
		t.Fatal(err)
	}
	if res.Operation.ID != "op_1" || !res.Accepted {
		t.Fatalf("unexpected result %+v", res)
	}
	calls := api.calls("POST", "/api/v2/document-operations")
	if len(calls) != 3 {
		t.Fatalf("want 3 attempts, got %d", len(calls))
	}
	key := calls[0].Header.Get("Idempotency-Key")
	if len(key) != 36 {
		t.Fatalf("want a UUID key, got %q", key)
	}
	for i, c := range calls {
		var body map[string]any
		if err := json.Unmarshal(c.Body, &body); err != nil {
			t.Fatal(err)
		}
		if c.Header.Get("Idempotency-Key") != key || body["idempotencyKey"] != key {
			t.Fatalf("attempt %d used another key: header %q body %v", i, c.Header.Get("Idempotency-Key"), body["idempotencyKey"])
		}
		if body["toolId"] != "compress-pdf" || body["documentId"] != "doc_1" {
			t.Fatalf("attempt %d body %s", i, c.Body)
		}
	}
}

func TestIdempotencyKeyOverride(t *testing.T) {
	api := newMockAPI(t)
	api.handle("POST /api/v2/document-operations", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"operation": operationJSON("op_1", "queued"), "accepted": false})
	})
	_, err := api.client().DocumentOperations.Create(context.Background(),
		&DocumentOperationsCreateParams{DocumentID: String("doc_1"), ToolID: ToolCompressPDF}, WithIdempotencyKey("order-1234"))
	if err != nil {
		t.Fatal(err)
	}
	c := api.calls("POST", "/api/v2/document-operations")[0]
	if c.Header.Get("Idempotency-Key") != "order-1234" || !strings.Contains(string(c.Body), `"idempotencyKey":"order-1234"`) {
		t.Fatalf("override not used: %s %s", c.Header.Get("Idempotency-Key"), c.Body)
	}
}

func TestWritesWithoutKeyAreNotRetried(t *testing.T) {
	noSleep(t)
	api := newMockAPI(t)
	api.handle("POST /api/v2/keys/{id}/revoke", func(w http.ResponseWriter, r *http.Request) {
		writeError(w, http.StatusInternalServerError, "KEY_REVOKE_FAILED", "Failed.")
	})
	_, err := api.client().Keys.Revoke(context.Background(), "key_1")
	if !IsServerError(err) {
		t.Fatalf("want a server error, got %v", err)
	}
	if n := len(api.calls("POST", "/api/v2/keys/key_1/revoke")); n != 1 {
		t.Fatalf("a write without an idempotency key was sent %d times", n)
	}
}

func TestRetryAfterIsHonoured(t *testing.T) {
	delays := noSleep(t)
	api := newMockAPI(t)
	var n atomic.Int32
	api.handle("GET /api/v2/documents/{id}", func(w http.ResponseWriter, r *http.Request) {
		if n.Add(1) == 1 {
			w.Header().Set("Retry-After", "3")
			writeError(w, http.StatusTooManyRequests, "RATE_LIMITED", "Slow down.")
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"document": documentJSON("doc_1", "ver_1")})
	})
	doc, err := api.client().Documents.Get(context.Background(), "doc_1")
	if err != nil {
		t.Fatal(err)
	}
	if doc.ID != "doc_1" || doc.CurrentVersion.SizeBytes != 1234 {
		t.Fatalf("unexpected document %+v", doc)
	}
	if len(*delays) != 1 || (*delays)[0] != 3*time.Second {
		t.Fatalf("want one 3s delay, got %v", *delays)
	}
}

func TestBackoffIsBoundedWithJitter(t *testing.T) {
	for attempt := 0; attempt < 12; attempt++ {
		for i := 0; i < 50; i++ {
			d := retryDelay(attempt, &ConnectionError{Err: errors.New("x")})
			ceiling := min(retryBase<<attempt, retryCap)
			if d < 0 || d > ceiling {
				t.Fatalf("attempt %d delay %v outside [0, %v]", attempt, d, ceiling)
			}
		}
	}
}

func TestErrorTree(t *testing.T) {
	noSleep(t)
	api := newMockAPI(t)
	statuses := map[string]int{"doc_400": 400, "doc_401": 401, "doc_403": 403, "doc_404": 404, "doc_409": 409, "doc_422": 422, "doc_429": 429, "doc_500": 500}
	api.handle("GET /api/v2/documents/{id}", func(w http.ResponseWriter, r *http.Request) {
		status := statuses[r.PathValue("id")]
		writeError(w, status, "SOME_CODE", "Something is wrong.")
	})
	checks := map[int]func(error) bool{
		400: IsBadRequest, 401: IsAuthentication, 403: IsPermissionDenied, 404: IsNotFound,
		409: IsConflict, 422: IsValidation, 429: IsRateLimited, 500: IsServerError,
	}
	wf := api.client(WithMaxRetries(0))
	for id, status := range statuses {
		_, err := wf.Documents.Get(context.Background(), id)
		var apiErr *APIError
		if !errors.As(err, &apiErr) {
			t.Fatalf("%s: want *APIError, got %T %v", id, err, err)
		}
		if apiErr.StatusCode != status || apiErr.Code != "SOME_CODE" || apiErr.ReferenceID != "ref_123" {
			t.Fatalf("%s: unexpected error %+v", id, apiErr)
		}
		if err.Error() != "Something is wrong. (reference ref_123)" {
			t.Fatalf("%s: message %q", id, err.Error())
		}
		for s, check := range checks {
			if check(err) != (s == status) {
				t.Fatalf("%s: check for %d returned %v", id, s, check(err))
			}
		}
	}
}

func TestMissingKeyFailsAtFirstRequest(t *testing.T) {
	t.Setenv("WELLFRIEND_API_KEY", "")
	wf := New(WithBaseURL("http://127.0.0.1:1"))
	_, err := wf.Documents.Get(context.Background(), "doc_1")
	if !IsAuthentication(err) || !strings.Contains(err.Error(), "dashboard/developer-api/keys") {
		t.Fatalf("want an authentication error naming the keys page, got %v", err)
	}
}

func TestHeaders(t *testing.T) {
	api := newMockAPI(t)
	api.handle("GET /api/v2/documents/{id}", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"document": documentJSON("doc_1", "ver_1")})
	})
	if _, err := api.client().Documents.Get(context.Background(), "doc_1", WithHeader("X-Trace", "abc")); err != nil {
		t.Fatal(err)
	}
	c := api.calls("GET", "/api/v2/documents/doc_1")[0]
	if c.Header.Get("Authorization") != "Bearer wf_test_key" {
		t.Fatalf("authorization %q", c.Header.Get("Authorization"))
	}
	if !strings.HasPrefix(c.Header.Get("User-Agent"), "wellfriend-sdk-go/"+Version+" go") {
		t.Fatalf("user agent %q", c.Header.Get("User-Agent"))
	}
	if c.Header.Get("X-Trace") != "abc" || c.Header.Get("Idempotency-Key") != "" {
		t.Fatalf("headers %v", c.Header)
	}
}

func TestRequestTimeout(t *testing.T) {
	api := newMockAPI(t)
	api.handle("GET /api/v2/documents/{id}", func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-r.Context().Done():
		case <-time.After(2 * time.Second):
		}
	})
	start := time.Now()
	_, err := api.client(WithMaxRetries(0), WithTimeout(150*time.Millisecond)).Documents.Get(context.Background(), "doc_1")
	var timeoutErr *TimeoutError
	if !errors.As(err, &timeoutErr) {
		t.Fatalf("want *TimeoutError, got %T %v", err, err)
	}
	if time.Since(start) > time.Second {
		t.Fatalf("timeout took %v", time.Since(start))
	}
}

func TestCallerCancellationIsReturnedAsIs(t *testing.T) {
	api := newMockAPI(t)
	api.handle("GET /api/v2/documents/{id}", func(w http.ResponseWriter, r *http.Request) {
		<-r.Context().Done()
	})
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	_, err := api.client().Documents.Get(ctx, "doc_1")
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("want the caller's deadline error, got %T %v", err, err)
	}
}

func TestEncodeBodySplicesKey(t *testing.T) {
	cases := map[string]any{"{}": nil, `{"a":1}`: map[string]int{"a": 1}}
	for want, body := range cases {
		got, err := encodeBody(body, "k-12345678", true)
		if err != nil {
			t.Fatal(err)
		}
		var m map[string]any
		if err := json.Unmarshal(got, &m); err != nil {
			t.Fatalf("invalid JSON %s for %s", got, want)
		}
		if m["idempotencyKey"] != "k-12345678" {
			t.Fatalf("key missing in %s", got)
		}
	}
}

func TestRetryableStatuses(t *testing.T) {
	for _, status := range []int{408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524} {
		if !shouldRetry(&APIError{StatusCode: status}) {
			t.Fatalf("%d should be retried", status)
		}
	}
	for _, status := range []int{400, 401, 403, 404, 409, 413, 422, 501, 505} {
		if shouldRetry(&APIError{StatusCode: status}) {
			t.Fatalf("%d should not be retried", status)
		}
	}
}

func TestInvalidInputIsValidation(t *testing.T) {
	err := error(&APIError{StatusCode: 400, Code: "OPERATION_INPUT_INVALID"})
	if !IsValidation(err) || !IsBadRequest(err) || !errors.Is(err, ErrValidation) {
		t.Fatal("400 OPERATION_INPUT_INVALID should be a bad request and a validation error")
	}
	if IsValidation(&APIError{StatusCode: 400, Code: "IDEMPOTENCY_KEY_INVALID"}) {
		t.Fatal("other 400 codes are not validation errors")
	}
}

func TestPlainHTTPOnlyForLoopback(t *testing.T) {
	t.Setenv("WELLFRIEND_API_KEY", "")
	for _, base := range []string{"http://api.example.com/api/v2", "ftp://127.0.0.1/api/v2"} {
		wf := New(WithAPIKey("wf_v2_test.k"), WithBaseURL(base), WithMaxRetries(0))
		_, err := wf.Documents.Get(context.Background(), "doc_1")
		if err == nil || !strings.Contains(err.Error(), "must use https://") {
			t.Fatalf("%s: want the plain-http refusal, got %v", base, err)
		}
	}
	api := newMockAPI(t)
	api.handle("GET /api/v2/documents/doc_1", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"document": documentJSON("doc_1", "ver_1")})
	})
	if _, err := api.client().Documents.Get(context.Background(), "doc_1"); err != nil {
		t.Fatalf("a loopback http:// base URL is allowed: %v", err)
	}
}

func TestCreateToolEmbedSessionSendsTheToolSurface(t *testing.T) {
	api := newMockAPI(t)
	api.handle("POST /api/v2/embed-sessions", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusCreated, map[string]any{"sessionId": "es_1", "frameUrl": "https://wellfriend.dev/embed/tool"})
	})
	session, err := api.client().EmbedSessions.CreateTool(context.Background(), &ToolEmbedSessionParams{ToolID: ToolCompressPDF, ParentOrigin: "https://app.example.com", LockedParameters: []string{"profile"}})
	if err != nil || !strings.Contains(string(session.Raw), "es_1") {
		t.Fatalf("CreateTool: %v %s", err, session.Raw)
	}
	var body map[string]any
	if err := json.Unmarshal(api.calls("POST", "/api/v2/embed-sessions")[0].Body, &body); err != nil {
		t.Fatal(err)
	}
	if body["surface"] != "TOOL" || body["toolId"] != "compress-pdf" || body["parentOrigin"] != "https://app.example.com" {
		t.Fatalf("body %v", body)
	}
}
