package wellfriend

import (
	"net"
	"net/http"
	"os"
	"runtime"
	"strings"
	"time"
)

// Version is the version of this package.
const Version = "1.0.1"

const (
	// DefaultBaseURL is the API root used when neither WithBaseURL nor
	// WELLFRIEND_BASE_URL is set.
	DefaultBaseURL = "https://wellfriend.dev/api/v2"
	// DefaultTimeout bounds connecting, waiting for response headers and
	// each pause while a body streams. It never bounds a whole download or
	// upload.
	DefaultTimeout = 60 * time.Second
	// DefaultMaxRetries is how many times a failed request is retried.
	DefaultMaxRetries = 2
	// DefaultWaitTimeout is how long a tool, pipeline or Wait call waits for
	// an operation to finish.
	DefaultWaitTimeout = 15 * time.Minute
)

const keysURL = "https://wellfriend.dev/dashboard/developer-api/keys"

// settings holds the configuration of a client or of one request. A request
// starts from a copy of its client's settings and applies its own options.
type settings struct {
	apiKey         string
	baseURL        string
	httpClient     *http.Client
	timeout        time.Duration
	maxRetries     int
	waitTimeout    time.Duration
	idempotencyKey string
	headers        http.Header
	noWait         bool
}

// Option configures a client when passed to New, or a single call when
// passed as the last argument of any method. Options that only make sense
// for one call, such as WithIdempotencyKey, are ignored by New.
type Option func(*settings)

// WithAPIKey sets the API key. The default is the WELLFRIEND_API_KEY
// environment variable.
func WithAPIKey(key string) Option {
	return func(s *settings) { s.apiKey = strings.TrimSpace(key) }
}

// WithBaseURL sets the API root, for example https://wellfriend.dev/api/v2.
// The default is the WELLFRIEND_BASE_URL environment variable, else
// DefaultBaseURL.
func WithBaseURL(baseURL string) Option {
	return func(s *settings) { s.baseURL = strings.TrimRight(strings.TrimSpace(baseURL), "/") }
}

// WithHTTPClient sets the HTTP client that sends requests. Leave its Timeout
// at zero: a client-wide timeout would cut long downloads short. The client
// still applies its own per-request timeout.
func WithHTTPClient(client *http.Client) Option {
	return func(s *settings) {
		if client != nil {
			s.httpClient = client
		}
	}
}

// WithTimeout sets the per-request timeout (default 60 s). For an ordinary
// call it bounds the whole exchange. For uploads and downloads it bounds the
// connection, the wait for response headers and every pause in the body
// stream, never the whole transfer.
func WithTimeout(d time.Duration) Option {
	return func(s *settings) {
		if d > 0 {
			s.timeout = d
		}
	}
}

// WithMaxRetries sets how many times a failed request is retried (default 2).
// Zero disables retries.
func WithMaxRetries(n int) Option {
	return func(s *settings) {
		if n >= 0 {
			s.maxRetries = n
		}
	}
}

// WithWaitTimeout sets how long tools, pipelines and Wait calls wait for an
// operation to finish (default 15 min). When it runs out they return a
// *WaitTimeoutError that carries the operation id, so the wait can resume.
func WithWaitTimeout(d time.Duration) Option {
	return func(s *settings) {
		if d > 0 {
			s.waitTimeout = d
		}
	}
}

// WithIdempotencyKey sets the idempotency key of one write. By default the
// client generates a fresh key per call and reuses it for every retry of
// that call. Pass the same key again to make a repeated call return the
// original result instead of doing the work twice.
func WithIdempotencyKey(key string) Option {
	return func(s *settings) { s.idempotencyKey = key }
}

// WithHeader adds a header to requests.
func WithHeader(name, value string) Option {
	return func(s *settings) {
		if s.headers == nil {
			s.headers = http.Header{}
		} else {
			s.headers = s.headers.Clone()
		}
		s.headers.Add(name, value)
	}
}

// WithoutWait makes a tool, pipeline or workflow call return as soon as the
// work has started. The returned result's Operation (or Run) is the started
// one; call its Wait method to finish it later.
func WithoutWait() Option {
	return func(s *settings) { s.noWait = true }
}

// New returns a client. With no options it reads WELLFRIEND_API_KEY and
// WELLFRIEND_BASE_URL. A missing key is reported by the first request, as an
// *APIError for which IsAuthentication is true.
func New(opts ...Option) *Client {
	s := settings{
		apiKey:      strings.TrimSpace(os.Getenv("WELLFRIEND_API_KEY")),
		baseURL:     strings.TrimRight(strings.TrimSpace(os.Getenv("WELLFRIEND_BASE_URL")), "/"),
		timeout:     DefaultTimeout,
		maxRetries:  DefaultMaxRetries,
		waitTimeout: DefaultWaitTimeout,
	}
	if s.baseURL == "" {
		s.baseURL = DefaultBaseURL
	}
	for _, opt := range opts {
		if opt != nil {
			opt(&s)
		}
	}
	s.idempotencyKey = ""
	s.noWait = false
	if s.httpClient == nil {
		s.httpClient = defaultHTTPClient(s.timeout)
	}
	c := &Client{settings: s}
	c.initServices()
	return c
}

// defaultHTTPClient has no overall Timeout. Connecting and the TLS handshake
// are bounded here; waiting for headers and stalled bodies are bounded per
// request.
func defaultHTTPClient(timeout time.Duration) *http.Client {
	dialer := &net.Dialer{Timeout: timeout, KeepAlive: 30 * time.Second}
	transport := &http.Transport{
		Proxy:                 http.ProxyFromEnvironment,
		DialContext:           dialer.DialContext,
		ForceAttemptHTTP2:     true,
		MaxIdleConns:          100,
		MaxIdleConnsPerHost:   16,
		IdleConnTimeout:       90 * time.Second,
		TLSHandshakeTimeout:   min(timeout, 30*time.Second),
		ExpectContinueTimeout: time.Second,
	}
	return &http.Client{Transport: transport}
}

func userAgent() string {
	return "wellfriend-sdk-go/" + Version + " " + runtime.Version() + " (" + runtime.GOOS + "/" + runtime.GOARCH + ")"
}
