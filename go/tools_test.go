package wellfriend

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// toolAPI serves uploads, one operation that reaches `final` after two
// polls, its outputs and their content.
func toolAPI(t *testing.T, final string) *mockAPI {
	api := newMockAPI(t)
	var uploads, polls atomic.Int32
	api.handle("POST /api/v2/documents", func(w http.ResponseWriter, r *http.Request) {
		n := uploads.Add(1)
		writeJSON(w, http.StatusCreated, map[string]any{"document": documentJSON("doc_"+string(rune('0'+n)), "ver_"+string(rune('0'+n))), "created": true})
	})
	api.handle("POST /api/v2/document-operations", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusAccepted, map[string]any{"operation": operationJSON("op_1", "queued"), "accepted": true})
	})
	api.handle("GET /api/v2/document-operations/op_1", func(w http.ResponseWriter, r *http.Request) {
		state := []string{"queued", "running"}[min(int(polls.Load()), 1)]
		if polls.Add(1) > 2 {
			state = final
		}
		writeJSON(w, http.StatusOK, map[string]any{"operation": operationJSON("op_1", state)})
	})
	api.handle("GET /api/v2/document-operations/op_1/outputs", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"operationId": "op_1", "outputs": []any{
			map[string]any{"index": 0, "documentId": "doc_1", "versionId": "ver_2", "name": "in-compressed.pdf", "mimeType": "application/pdf", "sizeBytes": 9},
		}})
	})
	api.handle("GET /api/v2/documents/doc_1/versions/ver_2/content", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/pdf")
		_, _ = w.Write([]byte("%PDF-tiny"))
	})
	return api
}

func TestToolRunsAndWaits(t *testing.T) {
	delays := noSleep(t)
	api := toolAPI(t, "completed")
	wf := api.client()
	ctx := context.Background()
	res, err := wf.Tools.CompressPDF(ctx, Bytes("in.pdf", []byte("%PDF-1.7")), &CompressPDFParams{
		Profile: Ptr(CompressPDFProfileAggressiveLossless), FastWebView: Bool(true),
	})
	if err != nil {
		t.Fatal(err)
	}
	if res.Operation.State != OperationStateCompleted || len(res.Outputs) != 1 || res.Output().Name != "in-compressed.pdf" {
		t.Fatalf("result %+v", res)
	}
	var body map[string]any
	_ = json.Unmarshal(api.calls("POST", "/api/v2/document-operations")[0].Body, &body)
	params, _ := json.Marshal(body["parameters"])
	if body["toolId"] != "compress-pdf" || body["documentId"] != "doc_1" || body["versionId"] != "ver_1" ||
		string(params) != `{"fastWebView":true,"profile":"aggressive_lossless"}` || body["idempotencyKey"] == nil {
		t.Fatalf("operation body %v", body)
	}
	if (*delays)[0] != 500*time.Millisecond || (*delays)[1] != 750*time.Millisecond {
		t.Fatalf("poll backoff %v", *delays)
	}
	target := filepath.Join(t.TempDir(), "out.pdf")
	if err := res.Save(ctx, target); err != nil {
		t.Fatal(err)
	}
	if got, _ := os.ReadFile(target); string(got) != "%PDF-tiny" {
		t.Fatalf("saved %q", got)
	}
	if b, err := res.Bytes(ctx); err != nil || string(b) != "%PDF-tiny" {
		t.Fatalf("bytes %q %v", b, err)
	}
}

func TestToolFailureIsTyped(t *testing.T) {
	noSleep(t)
	api := toolAPI(t, "failed")
	_, err := api.client().Tools.CompressPDF(context.Background(), ExistingDocument("doc_1", "ver_1"), nil)
	var failed *OperationFailedError
	if !errors.As(err, &failed) {
		t.Fatalf("want *OperationFailedError, got %T %v", err, err)
	}
	if failed.Code != "PDF_ENCRYPTED" || failed.State != "failed" || failed.Operation.ID != "op_1" {
		t.Fatalf("failure %+v", failed)
	}
	if len(api.calls("POST", "/api/v2/documents")) != 0 {
		t.Fatal("an existing document was uploaded again")
	}
}

func TestToolWaitTimeoutCarriesTheOperation(t *testing.T) {
	noSleep(t)
	api := toolAPI(t, "running")
	wf := api.client()
	_, err := wf.Tools.CompressPDF(context.Background(), ExistingDocument("doc_1", ""), nil, WithWaitTimeout(2*time.Second))
	var timeout *WaitTimeoutError
	if !errors.As(err, &timeout) || timeout.OperationID != "op_1" {
		t.Fatalf("want *WaitTimeoutError for op_1, got %T %v", err, err)
	}
}

func TestWithoutWaitThenWait(t *testing.T) {
	noSleep(t)
	api := toolAPI(t, "completed")
	wf := api.client()
	res, err := wf.Tools.CompressPDF(context.Background(), ExistingDocument("doc_1", ""), nil, WithoutWait())
	if err != nil {
		t.Fatal(err)
	}
	if res.Done() || res.Operation.ID != "op_1" || len(api.calls("GET", "/api/v2/document-operations/op_1")) != 0 {
		t.Fatalf("WithoutWait waited: %+v", res)
	}
	if err := res.Wait(context.Background()); err != nil {
		t.Fatal(err)
	}
	if !res.Done() || len(res.Outputs) != 1 {
		t.Fatalf("after Wait %+v", res)
	}
}

func TestMergeTakesSeveralInputsInOrder(t *testing.T) {
	noSleep(t)
	api := toolAPI(t, "completed")
	wf := api.client()
	_, err := wf.Tools.MergePDF(context.Background(), []FileInput{ExistingDocument("doc_a", ""), ExistingDocument("doc_b", "ver_b"), ExistingDocument("doc_c", "")}, nil)
	if err != nil {
		t.Fatal(err)
	}
	body := string(api.calls("POST", "/api/v2/document-operations")[0].Body)
	if !strings.Contains(body, `"documentId":"doc_a"`) || !strings.Contains(body, `"inputs":[{"documentId":"doc_b","versionId":"ver_b"},{"documentId":"doc_c"}]`) {
		t.Fatalf("merge body %s", body)
	}
	if _, err := wf.Tools.MergePDF(context.Background(), []FileInput{ExistingDocument("doc_a", "")}, nil); err == nil || !strings.Contains(err.Error(), "2 to 30") {
		t.Fatalf("want an input count error, got %v", err)
	}
}

func TestRunChecksParamsMatchTheTool(t *testing.T) {
	wf := New(WithAPIKey("k"))
	_, err := wf.Tools.Run(context.Background(), ToolRotatePDF, ExistingDocument("doc_1", ""), &CompressPDFParams{})
	if err == nil || !strings.Contains(err.Error(), "compress-pdf") {
		t.Fatalf("want a mismatch error, got %v", err)
	}
}

func TestContentTypeFromExtension(t *testing.T) {
	cases := map[string]string{"a.PDF": "application/pdf", "b.jpeg": "image/jpeg", "c.docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "d.unknownext": "application/octet-stream"}
	for name, want := range cases {
		if got := contentTypeFor(name); got != want {
			t.Fatalf("%s: %s, want %s", name, got, want)
		}
	}
}

// pipelineAPI accepts chained operations and finishes the last one in
// lastState; with a failure, step 1 is the one that failed.
func pipelineAPI(t *testing.T, lastState string) *mockAPI {
	api := newMockAPI(t)
	var n atomic.Int32
	api.handle("POST /api/v2/document-operations", func(w http.ResponseWriter, r *http.Request) {
		id := fmt.Sprintf("op_%d", n.Add(1))
		state := "queued"
		if id != "op_1" {
			state = "waiting"
		}
		writeJSON(w, http.StatusAccepted, map[string]any{"operation": operationJSON(id, state), "accepted": true})
	})
	api.handle("GET /api/v2/document-operations/op_1", func(w http.ResponseWriter, r *http.Request) {
		state := "completed"
		if lastState == "failed" {
			state = "failed"
		}
		writeJSON(w, http.StatusOK, map[string]any{"operation": operationJSON("op_1", state)})
	})
	api.handle("GET /api/v2/document-operations/op_2", func(w http.ResponseWriter, r *http.Request) {
		op := operationJSON("op_2", lastState)
		if lastState == "failed" {
			op["errorCode"], op["errorMessage"] = "SOURCE_FAILED", "The operation it reads from failed."
		}
		writeJSON(w, http.StatusOK, map[string]any{"operation": op})
	})
	api.handle("GET /api/v2/document-operations/op_2/outputs", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"operationId": "op_2", "outputs": []any{map[string]any{"index": 0, "documentId": "doc_9", "versionId": "ver_9", "name": "out.pdf", "mimeType": "application/pdf", "sizeBytes": 3}}})
	})
	return api
}

func TestPipelineChainsOperations(t *testing.T) {
	noSleep(t)
	api := pipelineAPI(t, "completed")
	wf := api.client()
	res, err := wf.Pipeline(
		&CompressPDFParams{Profile: Ptr(CompressPDFProfileMedium)},
		Step{Tool: "rotate-pdf", Params: Params{"angle": "90", "pages": "1"}},
	).Run(context.Background(), ExistingDocument("doc_1", "ver_1"), WithIdempotencyKey("order-77"))
	if err != nil {
		t.Fatal(err)
	}
	if len(res.Steps) != 2 || res.Operation.ID != "op_2" || res.Output().Name != "out.pdf" {
		t.Fatalf("result %+v", res)
	}
	calls := api.calls("POST", "/api/v2/document-operations")
	if len(calls) != 2 {
		t.Fatalf("want 2 operations, got %d", len(calls))
	}
	if string(calls[0].Body) != `{"idempotencyKey":"order-77-step-1","documentId":"doc_1","versionId":"ver_1","toolId":"compress-pdf","parameters":{"profile":"medium"}}` {
		t.Fatalf("step 1 body %s", calls[0].Body)
	}
	if string(calls[1].Body) != `{"idempotencyKey":"order-77-step-2","source":{"operationId":"op_1"},"toolId":"rotate-pdf","parameters":{"angle":"90","pages":"1"}}` {
		t.Fatalf("step 2 body %s", calls[1].Body)
	}
	if len(api.calls("GET", "/api/v2/document-operations/op_1")) != 0 {
		t.Fatal("only the last step should be polled")
	}
	if len(api.calls("POST", "/api/v2/workflows")) != 0 {
		t.Fatal("a pipeline creates no workflow")
	}
}

func TestPipelineNamesTheFailedStep(t *testing.T) {
	noSleep(t)
	api := pipelineAPI(t, "failed")
	_, err := api.client().Pipeline(&CompressPDFParams{}, &RotatePDFParams{}).Run(context.Background(), ExistingDocument("doc_1", ""))
	var failed *OperationFailedError
	if !errors.As(err, &failed) {
		t.Fatalf("want *OperationFailedError, got %T %v", err, err)
	}
	if failed.Step != 1 || failed.ToolID != ToolCompressPDF || failed.Code != "PDF_ENCRYPTED" || !strings.Contains(err.Error(), "pipeline step 1 (compress-pdf)") {
		t.Fatalf("failure %+v: %v", failed, err)
	}
}

func TestPipelineStepLimit(t *testing.T) {
	steps := make([]ToolParams, MaxPipelineSteps+1)
	for i := range steps {
		steps[i] = &CompressPDFParams{}
	}
	_, err := New(WithAPIKey("k")).Pipeline(steps...).Run(context.Background(), ExistingDocument("doc_1", ""))
	if err == nil || !strings.Contains(err.Error(), "at most 10 steps") {
		t.Fatalf("want a step limit error, got %v", err)
	}
	_, err = New(WithAPIKey("k")).Pipeline(&MergePDFParams{}).Run(context.Background(), ExistingDocument("doc_1", ""))
	if err == nil {
		t.Fatal("want an error for a multi-input step")
	}
}

func TestQuote(t *testing.T) {
	api := newMockAPI(t)
	api.handle("POST /api/v2/quote", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"quote": map[string]any{"kind": "operation", "operation": "document-operations.create", "requestUnits": 1, "credits": 0,
			"steps": []any{}, "transfers": map[string]any{"upload": map[string]any{"operation": "documents.create", "requestUnits": 1}, "download": map[string]any{"operation": "document-versions.download", "requestUnits": 1}},
			"withTransfers": map[string]any{"requestUnits": 3, "credits": 0}, "notes": []any{}}})
	})
	q, err := api.client().Quote(context.Background(), &PricingQuoteParams{ToolID: Ptr(ToolOCRPDF), File: &PricingQuoteFile{Pages: Int64(40)}})
	if err != nil {
		t.Fatal(err)
	}
	if q.Kind != QuoteKindOperation || q.WithTransfers.RequestUnits != 3 {
		t.Fatalf("quote %+v", q)
	}
	if body := api.calls("POST", "/api/v2/quote")[0].Body; !bytes.Equal(body, []byte(`{"toolId":"ocr-pdf","file":{"pages":40}}`)) {
		t.Fatalf("quote body %s", body)
	}
}
