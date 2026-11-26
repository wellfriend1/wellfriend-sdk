package wellfriend

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"sync"
	"time"
)

// directUploadLimit is the most one POST /documents request carries.
// Larger files use the resumable upload.
var directUploadLimit int64 = 100 << 20

// partConcurrency is how many parts of a resumable upload are in flight.
const partConcurrency = 3

// DocumentUploadParams are the optional settings of Documents.Upload.
type DocumentUploadParams struct {
	// Title is the document's title; the default is its filename.
	Title string
}

// DocumentCreateResult is the result of storing a document.
type DocumentCreateResult struct {
	Document Document `json:"document"`
	// Created is false when the idempotency key matched an earlier upload,
	// whose document is returned.
	Created bool `json:"created"`
}

// UploadCompleteResult is the result of completing a resumable upload: the
// stored document (201, or 200 when it was completed before), or the upload
// itself while it is still being assembled (202).
type UploadCompleteResult struct {
	Document *Document
	Created  bool
	// Upload is set while the file is still being assembled; poll
	// Uploads.Get until its Status is completed.
	Upload *Upload
}

// Upload stores a file as a document and returns it. Files up to 100 MiB go
// in one streamed request; larger files use the resumable upload, whose part
// size the API sets and whose parts are retried one by one. Content is
// streamed from its source and never held in memory whole. An existing
// document is returned as it is.
func (s *DocumentsService) Upload(ctx context.Context, input FileInput, params *DocumentUploadParams, opts ...Option) (*Document, error) {
	switch in := input.(type) {
	case *Document:
		return in, nil
	case *documentRef:
		return s.Get(ctx, in.documentID, opts...)
	case fileList:
		return nil, errors.New("wellfriend: Upload takes one file; upload each file of a Files group separately")
	case nil:
		return nil, errors.New("wellfriend: input is required")
	}
	src, err := openSource(input)
	if err != nil {
		return nil, err
	}
	defer src.close()
	title := ""
	if params != nil {
		title = params.Title
	}
	if src.size <= directUploadLimit {
		res, err := s.create(ctx, src, title, opts)
		if err != nil {
			return nil, err
		}
		return &res.Document, nil
	}
	return s.c.Uploads.uploadResumable(ctx, src, title, opts)
}

// Create stores body as a document in one request (at most 100 MiB). Most
// callers want Upload, which also handles larger files. size must be the
// exact body length.
func (s *DocumentsService) Create(ctx context.Context, filename string, body io.Reader, size int64, params *DocumentUploadParams, opts ...Option) (*DocumentCreateResult, error) {
	src, err := openSource(&streamFile{name: filename, r: body, size: size})
	if err != nil {
		return nil, err
	}
	defer src.close()
	title := ""
	if params != nil {
		title = params.Title
	}
	return s.create(ctx, src, title, opts)
}

func (s *DocumentsService) create(ctx context.Context, src *source, title string, opts []Option) (*DocumentCreateResult, error) {
	header := http.Header{}
	header.Set("X-Wellfriend-Filename", src.name)
	if title != "" {
		header.Set("X-Wellfriend-Title", title)
	}
	if src.sha256 != "" {
		header.Set("X-Content-SHA256", src.sha256)
	}
	var out DocumentCreateResult
	err := s.c.do(ctx, &apiRequest{
		method: http.MethodPost, path: "/documents", idempotent: true, header: header,
		raw: &rawBody{open: src.open, size: src.size, contentType: src.contentType},
	}, &out, opts)
	if err != nil {
		return nil, err
	}
	return &out, nil
}

// PartsPut uploads one part of a resumable upload. Every part is exactly the
// upload's PartSizeBytes long except the last. Uploading a part again is
// harmless. Documents.Upload calls this for you.
func (s *UploadsService) PartsPut(ctx context.Context, uploadID string, index int, body io.Reader, size int64, opts ...Option) (*UploadPart, error) {
	id, err := pathEscape("uploadID", uploadID)
	if err != nil {
		return nil, err
	}
	src, err := openSource(&streamFile{name: "part", r: body, size: size})
	if err != nil {
		return nil, err
	}
	defer src.close()
	return s.putPart(ctx, id, index, src.open, size, opts)
}

func (s *UploadsService) putPart(ctx context.Context, escapedID string, index int, open func() (io.ReadCloser, error), size int64, opts []Option) (*UploadPart, error) {
	var out UploadPart
	err := s.c.do(ctx, &apiRequest{
		method: http.MethodPut, path: "/uploads/" + escapedID + "/parts/" + strconv.Itoa(index),
		raw: &rawBody{open: open, size: size, contentType: "application/octet-stream"},
	}, &out, opts)
	if err != nil {
		return nil, err
	}
	return &out, nil
}

// Complete assembles an upload whose parts are all uploaded into a document.
func (s *UploadsService) Complete(ctx context.Context, uploadID string, opts ...Option) (*UploadCompleteResult, error) {
	id, err := pathEscape("uploadID", uploadID)
	if err != nil {
		return nil, err
	}
	var raw json.RawMessage
	if err := s.c.do(ctx, &apiRequest{method: http.MethodPost, path: "/uploads/" + id + "/complete", hasBody: true}, &raw, opts); err != nil {
		return nil, err
	}
	var probe struct {
		Document *Document `json:"document"`
		Created  bool      `json:"created"`
		UploadID string    `json:"uploadId"`
	}
	if err := json.Unmarshal(raw, &probe); err != nil {
		return nil, fmt.Errorf("wellfriend: decoding upload completion: %w", err)
	}
	if probe.Document != nil {
		return &UploadCompleteResult{Document: probe.Document, Created: probe.Created}, nil
	}
	var up Upload
	if err := json.Unmarshal(raw, &up); err != nil {
		return nil, fmt.Errorf("wellfriend: decoding upload completion: %w", err)
	}
	return &UploadCompleteResult{Upload: &up}, nil
}

// uploadResumable runs the resumable upload: create, the missing parts, then
// complete, polling while the file is assembled.
func (s *UploadsService) uploadResumable(ctx context.Context, src *source, title string, opts []Option) (*Document, error) {
	sum, err := src.hash()
	if err != nil {
		return nil, err
	}
	params := &UploadsCreateParams{Filename: src.name, ContentType: src.contentType, SizeBytes: src.size, SHA256: &sum}
	if title != "" {
		params.Title = &title
	}
	up, err := s.Create(ctx, params, opts...)
	if err != nil {
		return nil, err
	}
	if up.Status == UploadStatusCompleted && up.DocumentID != nil {
		return s.c.Documents.Get(ctx, *up.DocumentID, opts...)
	}
	id, _ := pathEscape("uploadID", up.UploadID)
	partOpts := withoutKey(opts)
	if err := s.sendParts(ctx, id, up, src, partOpts); err != nil {
		if ctx.Err() == nil && !isRetryableFailure(err) {
			abortCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
			_, _ = s.Abort(abortCtx, up.UploadID, partOpts...)
			cancel()
		}
		return nil, err
	}
	done, err := s.Complete(ctx, up.UploadID, partOpts...)
	if err != nil {
		return nil, err
	}
	if done.Document != nil {
		return done.Document, nil
	}
	return s.waitAssembled(ctx, up.UploadID, partOpts)
}

func (s *UploadsService) sendParts(ctx context.Context, escapedID string, up *Upload, src *source, opts []Option) error {
	if up.PartSizeBytes <= 0 || up.PartCount <= 0 {
		return errors.New("wellfriend: the upload has no part layout")
	}
	received := make(map[int64]bool, len(up.ReceivedParts))
	for _, idx := range up.ReceivedParts {
		received[idx] = true
	}
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	var (
		wg       sync.WaitGroup
		mu       sync.Mutex
		firstErr error
		slots    = make(chan struct{}, partConcurrency)
	)
	for index := int64(0); index < up.PartCount; index++ {
		if received[index] {
			continue
		}
		offset := index * up.PartSizeBytes
		size := min(up.PartSizeBytes, src.size-offset)
		select {
		case slots <- struct{}{}:
		case <-ctx.Done():
		}
		if ctx.Err() != nil {
			break
		}
		wg.Add(1)
		go func(index, offset, size int64) {
			defer wg.Done()
			defer func() { <-slots }()
			open := func() (io.ReadCloser, error) {
				return io.NopCloser(io.NewSectionReader(src.readerAt, offset, size)), nil
			}
			if _, err := s.putPart(ctx, escapedID, int(index), open, size, opts); err != nil {
				mu.Lock()
				if firstErr == nil {
					firstErr = err
					cancel()
				}
				mu.Unlock()
			}
		}(index, offset, size)
	}
	wg.Wait()
	if firstErr != nil {
		return firstErr
	}
	return ctx.Err()
}

func (s *UploadsService) waitAssembled(ctx context.Context, uploadID string, opts []Option) (*Document, error) {
	delay := 500 * time.Millisecond
	for {
		if err := sleepCtx(ctx, delay); err != nil {
			return nil, err
		}
		up, err := s.Get(ctx, uploadID, opts...)
		if err != nil {
			return nil, err
		}
		switch up.Status {
		case UploadStatusCompleted:
			if up.DocumentID == nil {
				return nil, errors.New("wellfriend: the completed upload names no document")
			}
			return s.c.Documents.Get(ctx, *up.DocumentID, opts...)
		case UploadStatusFailed, UploadStatusCancelled, UploadStatusExpired:
			msg := "the upload ended " + string(up.Status)
			return nil, &OperationFailedError{State: string(up.Status), Code: "UPLOAD_" + string(up.Status), Message: msg}
		}
		delay = min(delay*2, 5*time.Second)
	}
}

// withoutKey drops a caller's idempotency key for the follow-up requests of
// one logical call, which carry their own.
func withoutKey(opts []Option) []Option {
	return append(append([]Option(nil), opts...), WithIdempotencyKey(""))
}

func isRetryableFailure(err error) bool { return shouldRetry(err) }
