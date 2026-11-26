package wellfriend

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestDirectUploadStreamsTheFile(t *testing.T) {
	api := newMockAPI(t)
	api.handle("POST /api/v2/documents", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusCreated, map[string]any{"document": documentJSON("doc_1", "ver_1"), "created": true})
	})
	path := filepath.Join(t.TempDir(), "scan.png")
	content := bytes.Repeat([]byte("png!"), 1000)
	if err := os.WriteFile(path, content, 0o600); err != nil {
		t.Fatal(err)
	}
	doc, err := api.client().Documents.Upload(context.Background(), File(path), &DocumentUploadParams{Title: "Scan"})
	if err != nil {
		t.Fatal(err)
	}
	if doc.ID != "doc_1" {
		t.Fatalf("document %+v", doc)
	}
	c := api.calls("POST", "/api/v2/documents")[0]
	if !bytes.Equal(c.Body, content) {
		t.Fatalf("body differs: %d bytes", len(c.Body))
	}
	if c.Header.Get("Content-Type") != "image/png" || c.Header.Get("X-Wellfriend-Filename") != "scan.png" ||
		c.Header.Get("X-Wellfriend-Title") != "Scan" || c.Header.Get("Idempotency-Key") == "" {
		t.Fatalf("headers %v", c.Header)
	}
}

func TestChunkedUploadResumesAndRetriesParts(t *testing.T) {
	noSleep(t)
	old := directUploadLimit
	directUploadLimit = 1000
	t.Cleanup(func() { directUploadLimit = old })

	const partSize = 1024
	content := make([]byte, 5*partSize+300)
	for i := range content {
		content[i] = byte(i * 7)
	}
	sum := sha256.Sum256(content)
	partCount := 6
	var (
		mu       sync.Mutex
		parts    = map[int][]byte{0: content[:partSize]} // part 0 arrived in an earlier attempt
		failures atomic.Int32
		polls    atomic.Int32
	)
	api := newMockAPI(t)
	upload := func(status string) map[string]any {
		mu.Lock()
		defer mu.Unlock()
		received := []int{}
		for i := range parts {
			received = append(received, i)
		}
		sort.Ints(received)
		u := map[string]any{"uploadId": "upl_1", "status": status, "filename": "big.pdf", "contentType": "application/pdf",
			"sizeBytes": len(content), "partSizeBytes": partSize, "partCount": partCount, "receivedParts": received,
			"createdAt": "2026-11-24T10:00:00Z", "expiresAt": "2026-11-25T10:00:00Z", "documentId": nil, "versionId": nil}
		if status == "completed" {
			u["documentId"], u["versionId"] = "doc_big", "ver_big"
		}
		return u
	}
	api.handle("POST /api/v2/uploads", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, upload("uploading"))
	})
	api.handle("PUT /api/v2/uploads/upl_1/parts/{index}", func(w http.ResponseWriter, r *http.Request) {
		index, _ := strconv.Atoi(r.PathValue("index"))
		body, _ := io.ReadAll(r.Body)
		if index == 3 && failures.Add(1) == 1 {
			writeError(w, http.StatusServiceUnavailable, "PLATFORM_TEMPORARILY_UNAVAILABLE", "Retry.")
			return
		}
		mu.Lock()
		parts[index] = body
		mu.Unlock()
		writeJSON(w, http.StatusOK, map[string]any{"uploadId": "upl_1", "partIndex": index, "sizeBytes": len(body), "alreadyReceived": false})
	})
	api.handle("POST /api/v2/uploads/upl_1/complete", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusAccepted, upload("processing"))
	})
	api.handle("GET /api/v2/uploads/upl_1", func(w http.ResponseWriter, r *http.Request) {
		if polls.Add(1) < 2 {
			writeJSON(w, http.StatusOK, upload("processing"))
			return
		}
		writeJSON(w, http.StatusOK, upload("completed"))
	})
	api.handle("GET /api/v2/documents/doc_big", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"document": documentJSON("doc_big", "ver_big")})
	})

	doc, err := api.client().Documents.Upload(context.Background(), Reader("big.pdf", bytes.NewBuffer(content)), nil)
	if err != nil {
		t.Fatal(err)
	}
	if doc.ID != "doc_big" {
		t.Fatalf("document %+v", doc)
	}
	var create map[string]any
	_ = json.Unmarshal(api.calls("POST", "/api/v2/uploads")[0].Body, &create)
	if create["sha256"] != hex.EncodeToString(sum[:]) || create["sizeBytes"].(float64) != float64(len(content)) || create["contentType"] != "application/pdf" {
		t.Fatalf("create body %v", create)
	}
	if n := len(api.calls("PUT", "/api/v2/uploads/upl_1/parts/0")); n != 0 {
		t.Fatalf("the part already received was sent again %d times", n)
	}
	if n := len(api.calls("PUT", "/api/v2/uploads/upl_1/parts/3")); n != 2 {
		t.Fatalf("part 3 should be retried once, sent %d times", n)
	}
	var assembled []byte
	for i := 0; i < partCount; i++ {
		assembled = append(assembled, parts[i]...)
	}
	if !bytes.Equal(assembled, content) {
		t.Fatalf("assembled %d bytes differ from %d", len(assembled), len(content))
	}
}

func TestDownloadStreamsAndVerifies(t *testing.T) {
	content := bytes.Repeat([]byte("%PDF-1.7 data "), 5000)
	sum := sha256.Sum256(content)
	api := newMockAPI(t)
	api.handle("GET /api/v2/documents/doc_1/versions/ver_1/content", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/pdf")
		w.Header().Set("Content-Length", strconv.Itoa(len(content)))
		w.Header().Set("Content-Disposition", `attachment; filename="report.pdf"`)
		w.Header().Set("ETag", `"sha256:`+hex.EncodeToString(sum[:])+`"`)
		_, _ = w.Write(content)
	})
	dir := t.TempDir()
	d, err := api.client().DocumentVersions.Download(context.Background(), "doc_1", "ver_1")
	if err != nil {
		t.Fatal(err)
	}
	if d.Filename != "report.pdf" || d.ContentType != "application/pdf" || d.ContentLength != int64(len(content)) {
		t.Fatalf("download %+v", d)
	}
	if err := d.Save(dir); err != nil {
		t.Fatal(err)
	}
	got, _ := os.ReadFile(filepath.Join(dir, "report.pdf"))
	if !bytes.Equal(got, content) {
		t.Fatal("saved bytes differ")
	}
}

func TestDownloadDetectsCorruption(t *testing.T) {
	api := newMockAPI(t)
	api.handle("GET /api/v2/documents/doc_1/versions/ver_1/content", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("ETag", `"sha256:`+hex.EncodeToString(make([]byte, 32))+`"`)
		_, _ = w.Write([]byte("not what was promised"))
	})
	d, err := api.client().DocumentVersions.Download(context.Background(), "doc_1", "ver_1")
	if err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(t.TempDir(), "out.pdf")
	if err := d.Save(target); err == nil {
		t.Fatal("want a checksum error")
	}
	if _, err := os.Stat(target); !os.IsNotExist(err) {
		t.Fatal("a corrupt download was left on disk")
	}
}

// A download slower than the timeout succeeds as long as bytes keep coming;
// a stalled one fails with a TimeoutError.
func TestDownloadHasNoOverallDeadline(t *testing.T) {
	api := newMockAPI(t)
	api.handle("GET /api/v2/documents/doc_1/versions/{version}/content", func(w http.ResponseWriter, r *http.Request) {
		flusher := w.(http.Flusher)
		for i := 0; i < 8; i++ {
			fmt.Fprintf(w, "chunk-%d;", i)
			flusher.Flush()
			if r.PathValue("version") == "stall" && i == 2 {
				<-r.Context().Done()
				return
			}
			time.Sleep(60 * time.Millisecond)
		}
	})
	wf := api.client(WithTimeout(200*time.Millisecond), WithMaxRetries(0))
	start := time.Now()
	d, err := wf.DocumentVersions.Download(context.Background(), "doc_1", "slow")
	if err != nil {
		t.Fatal(err)
	}
	data, err := d.Bytes()
	if err != nil {
		t.Fatalf("slow but steady download failed after %v: %v", time.Since(start), err)
	}
	if time.Since(start) < 400*time.Millisecond || !bytes.HasSuffix(data, []byte("chunk-7;")) {
		t.Fatalf("unexpected download %q in %v", data, time.Since(start))
	}

	d, err = wf.DocumentVersions.Download(context.Background(), "doc_1", "stall")
	if err != nil {
		t.Fatal(err)
	}
	_, err = d.Bytes()
	var timeoutErr *TimeoutError
	if !errors.As(err, &timeoutErr) {
		t.Fatalf("want *TimeoutError for a stalled download, got %T %v", err, err)
	}
}

func TestPagination(t *testing.T) {
	api := newMockAPI(t)
	api.handle("GET /api/v2/documents", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("q") != "report" || r.URL.Query().Get("limit") != "2" {
			writeError(w, 400, "BAD_QUERY", r.URL.RawQuery)
			return
		}
		switch r.URL.Query().Get("cursor") {
		case "":
			writeJSON(w, 200, map[string]any{"items": []any{documentJSON("doc_1", "v1"), documentJSON("doc_2", "v2")}, "nextCursor": "c2"})
		case "c2":
			writeJSON(w, 200, map[string]any{"items": []any{documentJSON("doc_3", "v3")}, "nextCursor": nil})
		}
	})
	wf := api.client()
	var ids []string
	for doc, err := range wf.Documents.List(context.Background(), &DocumentsListParams{Q: String("report"), Limit: Int64(2)}).All() {
		if err != nil {
			t.Fatal(err)
		}
		ids = append(ids, doc.ID)
	}
	if fmt.Sprint(ids) != "[doc_1 doc_2 doc_3]" {
		t.Fatalf("ids %v", ids)
	}
	if n := len(api.calls("GET", "/api/v2/documents")); n != 2 {
		t.Fatalf("want 2 page requests, got %d", n)
	}
	pager := wf.Documents.List(context.Background(), &DocumentsListParams{Q: String("report"), Limit: Int64(2)})
	count := 0
	for pager.Next() {
		count++
		if count == 2 && pager.Cursor() != "c2" {
			t.Fatalf("cursor %q", pager.Cursor())
		}
	}
	if pager.Err() != nil || count != 3 {
		t.Fatalf("count %d err %v", count, pager.Err())
	}
	_, err := wf.Documents.List(context.Background(), nil).Collect()
	if !IsBadRequest(err) {
		t.Fatalf("want the page error, got %v", err)
	}
}
