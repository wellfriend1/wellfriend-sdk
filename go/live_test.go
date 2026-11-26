//go:build live

// Live tests against the real API. Run with:
//
//	WELLFRIEND_API_KEY=... go test -tags live -run Live -v ./...
//
// WELLFRIEND_KEY_FILE may name a file holding the key instead, and
// WELLFRIEND_FIXTURES a directory of sample files (tracemonkey.pdf,
// dummy.pdf, jpeg-example-flower.jpg).
package wellfriend

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func liveClient(t *testing.T) (*Client, string) {
	t.Helper()
	key := os.Getenv("WELLFRIEND_API_KEY")
	if key == "" {
		if file := os.Getenv("WELLFRIEND_KEY_FILE"); file != "" {
			data, err := os.ReadFile(file)
			if err != nil {
				t.Fatalf("reading the key file: %v", err)
			}
			key = strings.TrimSpace(string(data))
		}
	}
	if key == "" {
		t.Skip("set WELLFRIEND_API_KEY or WELLFRIEND_KEY_FILE")
	}
	fixtures := os.Getenv("WELLFRIEND_FIXTURES")
	if fixtures == "" {
		fixtures = "testdata/fixtures"
	}
	return New(WithAPIKey(key)), fixtures
}

func checkPDF(t *testing.T, path string) int64 {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.HasPrefix(data, []byte("%PDF-")) || !bytes.Contains(data[max(0, len(data)-1024):], []byte("%%EOF")) {
		t.Fatalf("%s is not a complete PDF (%d bytes)", path, len(data))
	}
	return int64(len(data))
}

func TestLive(t *testing.T) {
	wf, fixtures := liveClient(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Minute)
	defer cancel()
	out := t.TempDir()
	var compressed *ToolResult

	t.Run("CompressPDF", func(t *testing.T) {
		in := filepath.Join(fixtures, "tracemonkey.pdf")
		info, err := os.Stat(in)
		if err != nil {
			t.Fatal(err)
		}
		start := time.Now()
		res, err := wf.Tools.CompressPDF(ctx, File(in), nil)
		if err != nil {
			t.Fatal(err)
		}
		target := filepath.Join(out, "compressed.pdf")
		if err := res.Save(ctx, target); err != nil {
			t.Fatal(err)
		}
		size := checkPDF(t, target)
		t.Logf("compress-pdf: %s %d bytes -> %d bytes (%.1f%%), operation %s %s, output %q, %v",
			filepath.Base(in), info.Size(), size, 100*float64(size)/float64(info.Size()), res.Operation.ID, res.Operation.State,
			res.Output().Name, time.Since(start).Round(time.Millisecond))
		if size >= info.Size() {
			t.Fatalf("output is not smaller: %d >= %d", size, info.Size())
		}
		compressed = res
	})

	t.Run("ResizeImage", func(t *testing.T) {
		in := filepath.Join(fixtures, "jpeg-example-flower.jpg")
		res, err := wf.Tools.ResizeImage(ctx, File(in), &ResizeImageParams{Width: Float64(120)})
		if err != nil {
			t.Fatal(err)
		}
		data, err := res.Bytes(ctx)
		if err != nil {
			t.Fatal(err)
		}
		if len(data) < 3 || data[0] != 0xFF || data[1] != 0xD8 {
			t.Fatalf("output is not a JPEG: % x", data[:min(4, len(data))])
		}
		t.Logf("resize-image: %s -> %d bytes %s (%q)", filepath.Base(in), len(data), res.Output().MimeType, res.Output().Name)
	})

	t.Run("Pipeline", func(t *testing.T) {
		in := filepath.Join(fixtures, "dummy.pdf")
		start := time.Now()
		res, err := wf.Pipeline(
			&CompressPDFParams{Profile: Ptr(CompressPDFProfileMedium)},
			&RotatePDFParams{Angle: Ptr(RotatePDFAngle90)},
		).Run(ctx, File(in))
		if err != nil {
			t.Fatal(err)
		}
		target := filepath.Join(out, "pipeline.pdf")
		if err := res.Save(ctx, target); err != nil {
			t.Fatal(err)
		}
		size := checkPDF(t, target)
		t.Logf("pipeline compress-pdf -> rotate-pdf: operations %s (%s) -> %s (%s) %s, output %q %d bytes, %v",
			res.Steps[0].ID, res.Steps[0].ToolID, res.Steps[1].ID, res.Steps[1].ToolID, res.Operation.State, res.Output().Name, size, time.Since(start).Round(time.Millisecond))
	})

	t.Run("List", func(t *testing.T) {
		pager := wf.Documents.List(ctx, &DocumentsListParams{Limit: Int64(5)})
		if !pager.NextPage() {
			t.Fatal(pager.Err())
		}
		page := pager.Page()
		if len(page) == 0 {
			t.Fatal("no documents listed")
		}
		t.Logf("documents.list: %d items on the first page, more pages: %v, first %s (%s, version %d)",
			len(page), pager.Cursor() != "", page[0].ID, page[0].CurrentVersion.MimeType, page[0].CurrentVersion.VersionNumber)
	})

	t.Run("BadParam", func(t *testing.T) {
		if compressed == nil {
			t.Skip("needs the compressed document")
		}
		doc := ExistingDocument(*compressed.Output().DocumentID, *compressed.Output().VersionID)
		_, err := wf.Tools.Run(ctx, ToolCompressPDF, doc, Params{"profile": "smallest-possible"})
		var apiErr *APIError
		if !errors.As(err, &apiErr) {
			t.Fatalf("want *APIError, got %T %v", err, err)
		}
		t.Logf("bad parameter: HTTP %d %s: %s (IsValidation=%v IsBadRequest=%v)", apiErr.StatusCode, apiErr.Code, apiErr.Error(), IsValidation(err), IsBadRequest(err))
		if apiErr.StatusCode != 400 || apiErr.Code != "OPERATION_INPUT_INVALID" || !IsValidation(err) || !IsBadRequest(err) {
			t.Fatalf("want 400 OPERATION_INPUT_INVALID in the validation family, got %d %s", apiErr.StatusCode, apiErr.Code)
		}
	})
}
