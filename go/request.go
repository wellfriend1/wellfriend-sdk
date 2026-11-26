package wellfriend

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	mathrand "math/rand/v2"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
)

const maxErrorBody = 1 << 20

// apiRequest describes one API call.
type apiRequest struct {
	method string
	path   string // relative to the base URL, starting with "/"
	query  url.Values
	// body is marshalled as JSON when set (nil params send "{}").
	body any
	// hasBody sends a JSON body even when body is nil.
	hasBody bool
	// raw is a streamed request body; it replaces body.
	raw *rawBody
	// idempotent requests get an Idempotency-Key header (generated unless
	// the caller set one) and may be retried.
	idempotent bool
	// keyInBody also writes the key as the body's idempotencyKey member.
	keyInBody bool
	header    http.Header
	// stream hands the response body to the caller instead of decoding it.
	stream bool
}

// rawBody is a request body that can be opened again for a retry.
type rawBody struct {
	open        func() (io.ReadCloser, error)
	size        int64
	contentType string
}

// response is a streamed response; Close releases it.
type response struct {
	*http.Response
	body io.ReadCloser
}

func (c *Client) settingsFor(opts []Option) settings {
	s := c.settings
	for _, opt := range opts {
		if opt != nil {
			opt(&s)
		}
	}
	return s
}

// do sends a request and decodes a JSON response into out (when not nil).
func (c *Client) do(ctx context.Context, r *apiRequest, out any, opts []Option) error {
	s := c.settingsFor(opts)
	resp, err := c.send(ctx, &s, r)
	if err != nil {
		return err
	}
	defer resp.body.Close()
	if out == nil {
		_, _ = io.Copy(io.Discard, resp.body)
		return nil
	}
	data, err := io.ReadAll(resp.body)
	if err != nil {
		return err
	}
	if len(bytes.TrimSpace(data)) == 0 {
		return nil
	}
	if err := json.Unmarshal(data, out); err != nil {
		return fmt.Errorf("wellfriend: decoding %s %s response: %w", r.method, r.path, err)
	}
	return nil
}

// stream sends a request whose response body the caller reads.
func (c *Client) stream(ctx context.Context, r *apiRequest, opts []Option) (*response, settings, error) {
	s := c.settingsFor(opts)
	r.stream = true
	resp, err := c.send(ctx, &s, r)
	return resp, s, err
}

func (c *Client) send(ctx context.Context, s *settings, r *apiRequest) (*response, error) {
	if s.apiKey == "" {
		return nil, &APIError{StatusCode: http.StatusUnauthorized, Code: "API_KEY_MISSING", Message: errMissingAPIKeyMsg}
	}
	target, err := url.Parse(s.baseURL + r.path)
	if err != nil || target.Scheme == "" || target.Host == "" {
		return nil, fmt.Errorf("wellfriend: invalid base URL %q", s.baseURL)
	}
	// The key travels in every request: https:// always, plain http:// only for a loopback host.
	if target.Scheme != "https" && !(target.Scheme == "http" && loopbackHost(target.Hostname())) {
		return nil, fmt.Errorf("wellfriend: base URL %q must use https:// (plain http:// only for a loopback host)", s.baseURL)
	}
	if len(r.query) > 0 {
		target.RawQuery = r.query.Encode()
	}
	key := ""
	if r.idempotent {
		key = s.idempotencyKey
		if key == "" {
			key = newIdempotencyKey()
		}
	}
	var payload []byte
	if r.raw == nil && (r.body != nil || r.hasBody) {
		payload, err = encodeBody(r.body, key, r.keyInBody)
		if err != nil {
			return nil, err
		}
	}
	retryable := key != "" || r.method == http.MethodGet || r.method == http.MethodHead ||
		r.method == http.MethodDelete || r.method == http.MethodPut
	for attempt := 0; ; attempt++ {
		resp, err := c.attempt(ctx, s, r, target.String(), payload, key)
		if err == nil {
			return resp, nil
		}
		if ctx.Err() != nil || !retryable || attempt >= s.maxRetries || !shouldRetry(err) {
			return nil, err
		}
		if werr := sleepCtx(ctx, retryDelay(attempt, err)); werr != nil {
			return nil, err
		}
	}
}

func (c *Client) attempt(ctx context.Context, s *settings, r *apiRequest, target string, payload []byte, key string) (*response, error) {
	var (
		reqCtx context.Context
		cancel context.CancelFunc
		dog    *watchdog
	)
	streamed := r.stream || r.raw != nil
	if streamed {
		reqCtx, dog = newWatchdog(ctx, s.timeout)
		cancel = dog.stop
	} else {
		reqCtx, cancel = context.WithTimeout(ctx, s.timeout)
	}
	var body io.Reader
	var length int64
	contentType := ""
	switch {
	case r.raw != nil:
		rc, err := r.raw.open()
		if err != nil {
			cancel()
			return nil, err
		}
		defer rc.Close()
		body, length, contentType = &kickReader{r: rc, dog: dog}, r.raw.size, r.raw.contentType
	case payload != nil:
		body, length, contentType = bytes.NewReader(payload), int64(len(payload)), "application/json"
	}
	req, err := http.NewRequestWithContext(reqCtx, r.method, target, body)
	if err != nil {
		cancel()
		return nil, err
	}
	if body != nil {
		req.ContentLength = length
		if length == 0 {
			req.Body = http.NoBody
		}
	}
	h := req.Header
	h.Set("Authorization", "Bearer "+s.apiKey)
	h.Set("User-Agent", userAgent())
	h.Set("Accept", "application/json")
	if contentType != "" {
		h.Set("Content-Type", contentType)
	}
	if key != "" {
		h.Set("Idempotency-Key", key)
	}
	for name, values := range r.header {
		h[name] = values
	}
	for name, values := range s.headers {
		for _, v := range values {
			h.Add(name, v)
		}
	}
	resp, err := s.httpClient.Do(req)
	if err != nil {
		cancel()
		return nil, wrapTransportError(ctx, reqCtx, err, s.timeout)
	}
	if resp.StatusCode >= 400 {
		data, rerr := io.ReadAll(io.LimitReader(resp.Body, maxErrorBody))
		resp.Body.Close()
		cancel()
		if rerr != nil && len(data) == 0 {
			return nil, wrapTransportError(ctx, reqCtx, rerr, s.timeout)
		}
		return nil, newAPIError(resp.StatusCode, resp.Header, data)
	}
	if dog != nil {
		dog.kick()
	}
	return &response{Response: resp, body: &responseBody{rc: resp.Body, dog: dog, cancel: cancel, parent: ctx, ctx: reqCtx, timeout: s.timeout}}, nil
}

// encodeBody marshals a JSON body and, when asked, adds the idempotency key
// as its first member.
func encodeBody(body any, key string, keyInBody bool) ([]byte, error) {
	var data []byte
	if body == nil {
		data = []byte("{}")
	} else {
		var err error
		data, err = json.Marshal(body)
		if err != nil {
			return nil, fmt.Errorf("wellfriend: encoding request body: %w", err)
		}
		if string(data) == "null" {
			data = []byte("{}")
		}
	}
	if keyInBody && key != "" && len(data) >= 2 && data[0] == '{' {
		quoted, _ := json.Marshal(key)
		rest := bytes.TrimSpace(data[1:])
		out := append([]byte(`{"idempotencyKey":`), quoted...)
		if len(rest) > 0 && rest[0] != '}' {
			out = append(out, ',')
		}
		data = append(out, rest...)
	}
	return data, nil
}

func shouldRetry(err error) bool {
	var apiErr *APIError
	if errors.As(err, &apiErr) {
		switch apiErr.StatusCode {
		case http.StatusRequestTimeout, http.StatusTooManyRequests, http.StatusInternalServerError,
			http.StatusBadGateway, http.StatusServiceUnavailable, http.StatusGatewayTimeout:
			return true
		}
		// 520 to 524 are gateway failures reported by the network edge in
		// front of the API (origin unreachable or timed out).
		return apiErr.StatusCode >= 520 && apiErr.StatusCode <= 524
	}
	var connErr *ConnectionError
	var timeoutErr *TimeoutError
	return errors.As(err, &connErr) || errors.As(err, &timeoutErr)
}

const (
	retryBase      = 500 * time.Millisecond
	retryCap       = 8 * time.Second
	retryAfterCeil = 60 * time.Second
)

// retryDelay is exponential backoff with full jitter, or the server's
// Retry-After when it asked for one.
func retryDelay(attempt int, err error) time.Duration {
	var apiErr *APIError
	if errors.As(err, &apiErr) && apiErr.RetryAfter > 0 {
		return min(apiErr.RetryAfter, retryAfterCeil)
	}
	ceiling := retryBase << min(attempt, 10)
	if ceiling > retryCap {
		ceiling = retryCap
	}
	return time.Duration(mathrand.Int64N(int64(ceiling) + 1))
}

var sleepCtx = func(ctx context.Context, d time.Duration) error {
	if d <= 0 {
		return ctx.Err()
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-t.C:
		return nil
	}
}

func wrapTransportError(parent, reqCtx context.Context, err error, timeout time.Duration) error {
	if parent.Err() != nil {
		return parent.Err()
	}
	if errors.Is(context.Cause(reqCtx), errIdleTimeout) || errors.Is(reqCtx.Err(), context.DeadlineExceeded) {
		return &TimeoutError{Timeout: timeout, Err: err}
	}
	var netErr interface{ Timeout() bool }
	if errors.As(err, &netErr) && netErr.Timeout() {
		return &TimeoutError{Timeout: timeout, Err: err}
	}
	return &ConnectionError{Err: err}
}

// watchdog cancels a request that makes no progress for its timeout. Every
// chunk read from the request or response body pushes the deadline back.
type watchdog struct {
	mu      sync.Mutex
	timer   *time.Timer
	timeout time.Duration
	cancel  context.CancelCauseFunc
	stopped bool
}

func newWatchdog(parent context.Context, timeout time.Duration) (context.Context, *watchdog) {
	ctx, cancel := context.WithCancelCause(parent)
	w := &watchdog{timeout: timeout, cancel: cancel}
	w.timer = time.AfterFunc(timeout, func() { cancel(errIdleTimeout) })
	return ctx, w
}

func (w *watchdog) kick() {
	if w == nil {
		return
	}
	w.mu.Lock()
	if !w.stopped {
		w.timer.Reset(w.timeout)
	}
	w.mu.Unlock()
}

func (w *watchdog) stop() {
	w.mu.Lock()
	w.stopped = true
	w.timer.Stop()
	w.mu.Unlock()
	w.cancel(context.Canceled)
}

type kickReader struct {
	r   io.Reader
	dog *watchdog
}

func (k *kickReader) Read(p []byte) (int, error) {
	n, err := k.r.Read(p)
	if n > 0 {
		k.dog.kick()
	}
	return n, err
}

// responseBody kicks the watchdog while it is read and releases the
// request when closed.
type responseBody struct {
	rc      io.ReadCloser
	dog     *watchdog
	cancel  context.CancelFunc
	parent  context.Context
	ctx     context.Context
	timeout time.Duration
	once    sync.Once
}

func (b *responseBody) Read(p []byte) (int, error) {
	n, err := b.rc.Read(p)
	if n > 0 {
		b.dog.kick()
	}
	if err != nil && err != io.EOF {
		err = wrapTransportError(b.parent, b.ctx, err, b.timeout)
	}
	return n, err
}

func (b *responseBody) Close() error {
	err := b.rc.Close()
	b.once.Do(b.cancel)
	return err
}

func newIdempotencyKey() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	h := hex.EncodeToString(b[:])
	return h[0:8] + "-" + h[8:12] + "-" + h[12:16] + "-" + h[16:20] + "-" + h[20:32]
}

func pathEscape(name, value string) (string, error) {
	if strings.TrimSpace(value) == "" {
		return "", fmt.Errorf("wellfriend: %s is required", name)
	}
	return url.PathEscape(value), nil
}

// loopbackHost reports whether host is this machine (localhost or a loopback address).
func loopbackHost(host string) bool {
	if host == "localhost" {
		return true
	}
	ip := net.ParseIP(host)
	return ip != nil && ip.IsLoopback()
}
