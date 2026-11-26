package wellfriend

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"
)

// Sentinel errors for the kinds of *APIError. Test with errors.Is:
//
//	if errors.Is(err, wellfriend.ErrNotFound) { ... }
var (
	ErrBadRequest       = errors.New("wellfriend: bad request")       // 400
	ErrAuthentication   = errors.New("wellfriend: authentication")    // 401, or no API key
	ErrPermissionDenied = errors.New("wellfriend: permission denied") // 403
	ErrNotFound         = errors.New("wellfriend: not found")         // 404
	ErrConflict         = errors.New("wellfriend: conflict")          // 409
	ErrValidation       = errors.New("wellfriend: validation failed") // 422, or 400 with an invalid-input code
	ErrRateLimited      = errors.New("wellfriend: rate limited")      // 429
	ErrServer           = errors.New("wellfriend: server error")      // 5xx
	errIdleTimeout      = errors.New("wellfriend: no progress within the request timeout")
	errMissingAPIKeyMsg = "No API key. Pass wellfriend.WithAPIKey or set WELLFRIEND_API_KEY; create a key at " + keysURL + "."
)

// APIError is a response with an error status. Use errors.As to read it and
// errors.Is with the sentinel errors to check its kind.
type APIError struct {
	// StatusCode is the HTTP status.
	StatusCode int
	// Code is the API's machine-readable code, for example
	// OPERATION_INPUT_INVALID.
	Code string
	// Message is the API's explanation.
	Message string
	// ReferenceID identifies the request for support.
	ReferenceID string
	// Retryable reports whether the API says the same request may succeed
	// later.
	Retryable bool
	// Details holds the error's details object as raw JSON, when present.
	Details json.RawMessage
	// RetryAfter is the Retry-After delay the API asked for, if any.
	RetryAfter time.Duration
	// Header holds the response headers.
	Header http.Header
	// Body is the raw response body (at most 1 MiB).
	Body []byte
}

func (e *APIError) Error() string {
	msg := e.Message
	if msg == "" {
		msg = fmt.Sprintf("HTTP %d", e.StatusCode)
		if text := http.StatusText(e.StatusCode); text != "" {
			msg += " " + text
		}
	}
	if e.ReferenceID != "" {
		msg += " (reference " + e.ReferenceID + ")"
	}
	return msg
}

// Is reports whether target is the sentinel error for e's status.
func (e *APIError) Is(target error) bool {
	switch target {
	case ErrBadRequest:
		return e.StatusCode == http.StatusBadRequest
	case ErrAuthentication:
		return e.StatusCode == http.StatusUnauthorized
	case ErrPermissionDenied:
		return e.StatusCode == http.StatusForbidden
	case ErrNotFound:
		return e.StatusCode == http.StatusNotFound
	case ErrConflict:
		return e.StatusCode == http.StatusConflict
	case ErrValidation:
		return e.StatusCode == http.StatusUnprocessableEntity || (e.StatusCode == http.StatusBadRequest && validationCodes[e.Code])
	case ErrRateLimited:
		return e.StatusCode == http.StatusTooManyRequests
	case ErrServer:
		return e.StatusCode >= 500
	}
	return false
}

// IsBadRequest reports whether err is a 400 response.
func IsBadRequest(err error) bool { return errors.Is(err, ErrBadRequest) }

// IsAuthentication reports whether err is a 401 response or a missing key.
func IsAuthentication(err error) bool { return errors.Is(err, ErrAuthentication) }

// IsPermissionDenied reports whether err is a 403 response.
func IsPermissionDenied(err error) bool { return errors.Is(err, ErrPermissionDenied) }

// IsNotFound reports whether err is a 404 response.
func IsNotFound(err error) bool { return errors.Is(err, ErrNotFound) }

// IsConflict reports whether err is a 409 response.
func IsConflict(err error) bool { return errors.Is(err, ErrConflict) }

// validationCodes are the 400 codes that mean an input failed validation;
// such errors are both bad requests and validation errors.
var validationCodes = map[string]bool{
	"OPERATION_INPUT_INVALID": true,
	"REQUEST_BODY_INVALID":    true,
}

// IsValidation reports whether err is a 422 response, or a 400 response
// whose code says an input failed validation (OPERATION_INPUT_INVALID, as an
// invalid tool option is reported).
func IsValidation(err error) bool { return errors.Is(err, ErrValidation) }

// IsRateLimited reports whether err is a 429 response.
func IsRateLimited(err error) bool { return errors.Is(err, ErrRateLimited) }

// IsServerError reports whether err is a 5xx response.
func IsServerError(err error) bool { return errors.Is(err, ErrServer) }

// ConnectionError is a network or TLS failure before a response arrived.
type ConnectionError struct{ Err error }

func (e *ConnectionError) Error() string { return "wellfriend: connection failed: " + e.Err.Error() }
func (e *ConnectionError) Unwrap() error { return e.Err }

// TimeoutError reports that a request made no progress within its timeout.
type TimeoutError struct {
	Timeout time.Duration
	Err     error
}

func (e *TimeoutError) Error() string {
	return "wellfriend: request timed out after " + e.Timeout.String()
}
func (e *TimeoutError) Unwrap() error { return e.Err }

// OperationFailedError reports an operation or workflow run that ended
// failed or cancelled.
type OperationFailedError struct {
	// Code and Message describe the failure, as the API reports it.
	Code    string
	Message string
	// State is the final state, for example failed or cancelled.
	State string
	// Operation is the failed operation, when the failure is an operation's.
	Operation *Operation
	// Run is the failed workflow run, when the failure is a workflow run's.
	Run *WorkflowRun
	// Step is the 1-based number of the pipeline step that failed, and
	// ToolID its tool; zero and empty outside a pipeline.
	Step   int
	ToolID ToolID
}

func (e *OperationFailedError) Error() string {
	subject := "operation"
	id := ""
	switch {
	case e.Operation != nil:
		id = e.Operation.ID
	case e.Run != nil:
		subject, id = "workflow run", e.Run.ID
	}
	msg := "wellfriend: "
	if e.Step > 0 {
		msg += fmt.Sprintf("pipeline step %d (%s): ", e.Step, e.ToolID)
	}
	msg += subject + " " + id + " " + e.State
	if e.Code != "" {
		msg += ": " + e.Code
	}
	if e.Message != "" {
		msg += ": " + e.Message
	}
	return msg
}

// WaitTimeoutError reports that waiting for an operation or run ran out of
// time. The work keeps going; resume with DocumentOperations.Wait or
// WorkflowRuns.Wait and the id carried here.
type WaitTimeoutError struct {
	OperationID string
	RunID       string
	Waited      time.Duration
}

func (e *WaitTimeoutError) Error() string {
	id := e.OperationID
	if id == "" {
		id = e.RunID
	}
	return "wellfriend: " + id + " did not finish within " + e.Waited.String()
}

// WebhookVerificationError reports a webhook delivery whose signature or
// timestamp did not verify.
type WebhookVerificationError struct{ Reason string }

func (e *WebhookVerificationError) Error() string {
	return "wellfriend: webhook verification failed: " + e.Reason
}

type errorEnvelope struct {
	Error *struct {
		Code        string          `json:"code"`
		Message     string          `json:"message"`
		ReferenceID string          `json:"referenceId"`
		Retryable   bool            `json:"retryable"`
		Details     json.RawMessage `json:"details"`
	} `json:"error"`
}

func newAPIError(status int, header http.Header, body []byte) *APIError {
	e := &APIError{StatusCode: status, Header: header, Body: body}
	var env errorEnvelope
	if json.Unmarshal(body, &env) == nil && env.Error != nil {
		e.Code = env.Error.Code
		e.Message = env.Error.Message
		e.ReferenceID = env.Error.ReferenceID
		e.Retryable = env.Error.Retryable
		if len(env.Error.Details) > 0 && string(env.Error.Details) != "null" {
			e.Details = env.Error.Details
		}
	}
	if e.ReferenceID == "" {
		e.ReferenceID = header.Get("X-Wellfriend-Reference-Id")
	}
	if e.Message == "" && len(body) > 0 && len(body) < 512 && !strings.HasPrefix(strings.TrimSpace(string(body)), "<") {
		e.Message = strings.TrimSpace(string(body))
	}
	e.RetryAfter = parseRetryAfter(header.Get("Retry-After"))
	return e
}

func parseRetryAfter(v string) time.Duration {
	v = strings.TrimSpace(v)
	if v == "" {
		return 0
	}
	if secs, err := strconv.ParseFloat(v, 64); err == nil {
		if secs < 0 {
			return 0
		}
		return time.Duration(secs * float64(time.Second))
	}
	if t, err := http.ParseTime(v); err == nil {
		if d := time.Until(t); d > 0 {
			return d
		}
	}
	return 0
}
