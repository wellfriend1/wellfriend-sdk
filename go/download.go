package wellfriend

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"hash"
	"io"
	"mime"
	"net/http"
	"os"
	"path/filepath"
	"strings"
)

// Download is a streamed response body: the bytes of a document version, a
// rendered page or a certificate. Read it like any io.Reader, or call Save.
// Close it when done. Only the request timeout's idle limit applies while it
// streams, never an overall deadline.
type Download struct {
	// ContentType is the media type of the body.
	ContentType string
	// ContentLength is the body length in bytes, or -1 when unknown.
	ContentLength int64
	// Filename is the name the API suggests for the file.
	Filename string
	// SHA256 is the hex digest the API reports for the body, when it does.
	SHA256 string
	// Header holds the response headers.
	Header http.Header

	body io.ReadCloser
	hash hash.Hash
	read int64
}

func newDownload(resp *response) *Download {
	d := &Download{
		ContentType:   resp.Header.Get("Content-Type"),
		ContentLength: resp.ContentLength,
		Header:        resp.Header,
		body:          resp.body,
	}
	if mediaType, _, err := mime.ParseMediaType(d.ContentType); err == nil {
		d.ContentType = mediaType
	}
	if _, params, err := mime.ParseMediaType(resp.Header.Get("Content-Disposition")); err == nil {
		d.Filename = filepath.Base(params["filename"])
		if d.Filename == "." || d.Filename == "/" {
			d.Filename = ""
		}
	}
	if etag := strings.Trim(resp.Header.Get("ETag"), `"`); strings.HasPrefix(etag, "sha256:") {
		d.SHA256 = strings.TrimPrefix(etag, "sha256:")
		d.hash = sha256.New()
	}
	return d
}

// Read reads the body.
func (d *Download) Read(p []byte) (int, error) {
	n, err := d.body.Read(p)
	if n > 0 {
		d.read += int64(n)
		if d.hash != nil {
			d.hash.Write(p[:n])
		}
	}
	if err == io.EOF {
		if verr := d.verify(); verr != nil {
			return n, verr
		}
	}
	return n, err
}

// Close releases the response.
func (d *Download) Close() error { return d.body.Close() }

func (d *Download) verify() error {
	if d.ContentLength >= 0 && d.read != d.ContentLength {
		return fmt.Errorf("wellfriend: download ended after %d of %d bytes", d.read, d.ContentLength)
	}
	if d.hash != nil && d.SHA256 != "" {
		if got := hex.EncodeToString(d.hash.Sum(nil)); !strings.EqualFold(got, d.SHA256) {
			return errors.New("wellfriend: downloaded bytes do not match the reported SHA-256")
		}
	}
	return nil
}

// Save streams the body to path and closes the download. When path is an
// existing directory, the file is written inside it under Filename. The file
// appears only once it is complete and verified.
func (d *Download) Save(path string) (err error) {
	defer d.Close()
	if info, statErr := os.Stat(path); statErr == nil && info.IsDir() {
		name := d.Filename
		if name == "" {
			name = "download"
		}
		path = filepath.Join(path, name)
	}
	dir := filepath.Dir(path)
	tmp, err := os.CreateTemp(dir, "."+filepath.Base(path)+".*.part")
	if err != nil {
		return fmt.Errorf("wellfriend: %w", err)
	}
	defer func() {
		if err != nil {
			tmp.Close()
			os.Remove(tmp.Name())
		}
	}()
	if _, err = io.Copy(tmp, d); err != nil {
		return err
	}
	_ = tmp.Chmod(0o644)
	if err = tmp.Close(); err != nil {
		return fmt.Errorf("wellfriend: %w", err)
	}
	if err = os.Rename(tmp.Name(), path); err != nil {
		return fmt.Errorf("wellfriend: %w", err)
	}
	return nil
}

// Bytes reads the whole body into memory and closes the download.
func (d *Download) Bytes() ([]byte, error) {
	defer d.Close()
	return io.ReadAll(d)
}
