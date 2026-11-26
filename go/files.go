package wellfriend

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"mime"
	"os"
	"path/filepath"
	"strings"
)

// FileInput is the input of a tool, pipeline or upload: a local file, bytes,
// a stream, or a document already stored in Wellfriend. Build one with File,
// Bytes, Reader, ExistingDocument, Files or Inputs; a *Document is one too.
type FileInput interface {
	fileInput()
}

// File is a local file, streamed from disk when it is uploaded.
func File(path string) FileInput { return &localFile{path: path} }

// Bytes is in-memory content. The name sets the stored filename and the
// content type, which is detected from its extension.
func Bytes(name string, data []byte) FileInput { return &memoryFile{name: name, data: data} }

// Reader is content read from r. The name sets the stored filename and the
// content type. A stream of unknown length is first copied to a temporary
// file, never into memory. Use ReaderSize when the length is known.
func Reader(name string, r io.Reader) FileInput { return &streamFile{name: name, r: r, size: -1} }

// ReaderSize is content read from r, exactly size bytes long. When r is also
// an io.ReaderAt (an *os.File, for example) it is streamed without a copy.
func ReaderSize(name string, r io.Reader, size int64) FileInput {
	return &streamFile{name: name, r: r, size: size}
}

// ExistingDocument is a document already stored in Wellfriend, by its id.
// An empty versionID means its current version.
func ExistingDocument(documentID, versionID string) FileInput {
	return &documentRef{documentID: documentID, versionID: versionID}
}

// Files is several local files, in processing order, for a tool that reads
// more than one, such as merge-pdf.
func Files(paths ...string) FileInput {
	list := make(fileList, len(paths))
	for i, p := range paths {
		list[i] = File(p)
	}
	return list
}

// Inputs groups inputs of any kind (files, bytes, stored documents), in
// processing order, for a tool that reads more than one.
func Inputs(inputs ...FileInput) FileInput { return fileList(inputs) }

// WithContentType overrides the content type detected from the filename.
func WithContentType(input FileInput, contentType string) FileInput {
	return &typedFile{FileInput: input, contentType: contentType}
}

type localFile struct{ path string }
type memoryFile struct {
	name string
	data []byte
}
type streamFile struct {
	name string
	r    io.Reader
	size int64
}
type documentRef struct{ documentID, versionID string }
type fileList []FileInput
type typedFile struct {
	FileInput
	contentType string
}

func (*localFile) fileInput()   {}
func (*memoryFile) fileInput()  {}
func (*streamFile) fileInput()  {}
func (*documentRef) fileInput() {}
func (fileList) fileInput()     {}
func (*Document) fileInput()    {}

// flatten expands Files groups.
func flatten(inputs []FileInput) []FileInput {
	var out []FileInput
	for _, in := range inputs {
		if list, ok := in.(fileList); ok {
			out = append(out, flatten(list)...)
			continue
		}
		if in != nil {
			out = append(out, in)
		}
	}
	return out
}

// source is an opened upload source: it can be read from the start again,
// as retries and parts need.
type source struct {
	name        string
	contentType string
	size        int64
	readerAt    io.ReaderAt
	open        func() (io.ReadCloser, error)
	sha256      string // filled when computed while spooling
	cleanup     func()
}

func (s *source) close() {
	if s.cleanup != nil {
		s.cleanup()
	}
}

// openSource prepares a local input for upload.
func openSource(in FileInput) (*source, error) {
	contentType := ""
	if typed, ok := in.(*typedFile); ok {
		in, contentType = typed.FileInput, typed.contentType
	}
	var src *source
	switch f := in.(type) {
	case *localFile:
		info, err := os.Stat(f.path)
		if err != nil {
			return nil, fmt.Errorf("wellfriend: %w", err)
		}
		if info.IsDir() {
			return nil, fmt.Errorf("wellfriend: %s is a directory", f.path)
		}
		file, err := os.Open(f.path)
		if err != nil {
			return nil, fmt.Errorf("wellfriend: %w", err)
		}
		path := f.path
		src = &source{
			name: filepath.Base(path), size: info.Size(), readerAt: file,
			open:    func() (io.ReadCloser, error) { return os.Open(path) },
			cleanup: func() { file.Close() },
		}
	case *memoryFile:
		data := f.data
		src = &source{
			name: f.name, size: int64(len(data)), readerAt: bytes.NewReader(data),
			open: func() (io.ReadCloser, error) { return io.NopCloser(bytes.NewReader(data)), nil },
		}
	case *streamFile:
		if ra, ok := f.r.(io.ReaderAt); ok && f.size >= 0 {
			size := f.size
			src = &source{
				name: f.name, size: size, readerAt: ra,
				open: func() (io.ReadCloser, error) { return io.NopCloser(io.NewSectionReader(ra, 0, size)), nil },
			}
			break
		}
		spooled, err := spool(f.name, f.r)
		if err != nil {
			return nil, err
		}
		src = spooled
	default:
		return nil, errors.New("wellfriend: unsupported file input")
	}
	if src.name == "" {
		src.name = "upload"
	}
	if contentType == "" {
		contentType = contentTypeFor(src.name)
	}
	src.contentType = contentType
	return src, nil
}

// spool copies a stream of unknown length to a temporary file, hashing it on
// the way.
func spool(name string, r io.Reader) (*source, error) {
	tmp, err := os.CreateTemp("", "wellfriend-upload-*")
	if err != nil {
		return nil, fmt.Errorf("wellfriend: spooling upload: %w", err)
	}
	remove := func() { tmp.Close(); os.Remove(tmp.Name()) }
	h := sha256.New()
	size, err := io.Copy(io.MultiWriter(tmp, h), r)
	if err != nil {
		remove()
		return nil, fmt.Errorf("wellfriend: reading upload: %w", err)
	}
	path := tmp.Name()
	return &source{
		name: name, size: size, readerAt: tmp, sha256: hex.EncodeToString(h.Sum(nil)),
		open:    func() (io.ReadCloser, error) { return os.Open(path) },
		cleanup: remove,
	}, nil
}

// hash returns the source's SHA-256, reading it once if needed.
func (s *source) hash() (string, error) {
	if s.sha256 != "" {
		return s.sha256, nil
	}
	h := sha256.New()
	if _, err := io.Copy(h, io.NewSectionReader(s.readerAt, 0, s.size)); err != nil {
		return "", fmt.Errorf("wellfriend: hashing upload: %w", err)
	}
	s.sha256 = hex.EncodeToString(h.Sum(nil))
	return s.sha256, nil
}

var contentTypes = map[string]string{
	".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
	".gif": "image/gif", ".webp": "image/webp", ".avif": "image/avif", ".bmp": "image/bmp",
	".tif": "image/tiff", ".tiff": "image/tiff", ".svg": "image/svg+xml", ".heic": "image/heic",
	".txt": "text/plain", ".csv": "text/csv", ".tsv": "text/tab-separated-values",
	".md": "text/markdown", ".markdown": "text/markdown", ".html": "text/html", ".htm": "text/html",
	".json": "application/json", ".xml": "application/xml", ".url": "text/uri-list",
	".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
	".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
	".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
	".odt":  "application/vnd.oasis.opendocument.text",
	".ods":  "application/vnd.oasis.opendocument.spreadsheet",
	".odp":  "application/vnd.oasis.opendocument.presentation",
	".eml":  "message/rfc822", ".msg": "application/vnd.ms-outlook", ".zip": "application/zip",
	".epub": "application/epub+zip", ".p12": "application/x-pkcs12", ".pfx": "application/x-pkcs12",
}

// contentTypeFor detects a content type from a filename's extension.
func contentTypeFor(name string) string {
	ext := strings.ToLower(filepath.Ext(name))
	if ct, ok := contentTypes[ext]; ok {
		return ct
	}
	if ct := mime.TypeByExtension(ext); ct != "" {
		if mediaType, _, err := mime.ParseMediaType(ct); err == nil {
			return mediaType
		}
	}
	return "application/octet-stream"
}
