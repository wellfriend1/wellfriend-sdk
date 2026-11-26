package wellfriend

import (
	"crypto/ed25519"
	"crypto/hmac"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"strconv"
	"strings"
	"time"
)

// WebhookTolerance is how far a delivery's webhook-timestamp may be from
// the current time.
const WebhookTolerance = 5 * time.Minute

// WebhookEvent is a verified webhook delivery: a CloudEvents 1.0 envelope.
// DecodeData returns its payload as the typed model of its Type.
type WebhookEvent struct {
	SpecVersion     string    `json:"specversion"`
	ID              string    `json:"id"`
	Source          string    `json:"source"`
	Type            EventType `json:"type"`
	Subject         *string   `json:"subject,omitempty"`
	Time            time.Time `json:"time"`
	DataContentType string    `json:"datacontenttype"`
	// Data is the raw payload; DecodeData decodes it.
	Data       json.RawMessage `json:"data"`
	Wellfriend struct {
		OccurredAt       time.Time `json:"occurred_at"`
		ResourceRevision *int64    `json:"resource_revision"`
		Sequence         *string   `json:"sequence"`
	} `json:"wellfriend"`
	// Raw is the delivery body exactly as received.
	Raw json.RawMessage `json:"-"`
}

// VerifyWebhook checks a webhook delivery and returns its event. payload
// must be the raw request body, before any JSON parsing; header holds the
// request headers (webhook-id, webhook-timestamp, webhook-signature).
//
// Pass every secret that may sign the delivery: during a secret rotation
// both the old and new secret are valid. A secret is the endpoint's
// whsec_... signing secret or, for an endpoint signed with Ed25519, its
// public key as the API returns it. The timestamp must be within
// WebhookTolerance of now. On failure it returns a
// *WebhookVerificationError.
func VerifyWebhook(payload []byte, header http.Header, secrets ...string) (*WebhookEvent, error) {
	return verifyWebhookAt(payload, header, time.Now(), secrets)
}

// Verify is VerifyWebhook.
func (s *WebhooksService) Verify(payload []byte, header http.Header, secrets ...string) (*WebhookEvent, error) {
	return VerifyWebhook(payload, header, secrets...)
}

func verifyWebhookAt(payload []byte, header http.Header, now time.Time, secrets []string) (*WebhookEvent, error) {
	if err := verifySignature(payload, header.Get("webhook-id"), header.Get("webhook-timestamp"), header.Get("webhook-signature"), now, secrets); err != nil {
		return nil, err
	}
	var event WebhookEvent
	if err := json.Unmarshal(payload, &event); err != nil {
		return nil, &WebhookVerificationError{Reason: "the body is not a JSON event: " + err.Error()}
	}
	event.Raw = append(json.RawMessage(nil), payload...)
	return &event, nil
}

func verifySignature(payload []byte, id, timestamp, signature string, now time.Time, secrets []string) error {
	id, timestamp = strings.TrimSpace(id), strings.TrimSpace(timestamp)
	if id == "" || timestamp == "" || strings.TrimSpace(signature) == "" {
		return &WebhookVerificationError{Reason: "missing webhook-id, webhook-timestamp or webhook-signature header"}
	}
	if len(secrets) == 0 {
		return &WebhookVerificationError{Reason: "no secret given"}
	}
	seconds, err := strconv.ParseInt(timestamp, 10, 64)
	if err != nil {
		return &WebhookVerificationError{Reason: "webhook-timestamp is not Unix seconds"}
	}
	delta := now.Sub(time.Unix(seconds, 0))
	if delta > WebhookTolerance || delta < -WebhookTolerance {
		return &WebhookVerificationError{Reason: "webhook-timestamp is outside the tolerance"}
	}
	signed := make([]byte, 0, len(id)+len(timestamp)+2+len(payload))
	signed = append(append(append(append(signed, id...), '.'), timestamp...), '.')
	signed = append(signed, payload...)
	var hmacSigs, edSigs [][]byte
	for _, entry := range strings.Fields(signature) {
		version, encoded, ok := strings.Cut(entry, ",")
		if !ok {
			continue
		}
		decoded, err := base64.StdEncoding.DecodeString(encoded)
		if err != nil {
			continue
		}
		switch version {
		case "v1":
			hmacSigs = append(hmacSigs, decoded)
		case "v1a":
			edSigs = append(edSigs, decoded)
		}
	}
	for _, secret := range secrets {
		secret = strings.TrimSpace(secret)
		prefixed := strings.HasPrefix(secret, "whsec_")
		key := decodeSecret(strings.TrimPrefix(secret, "whsec_"))
		if len(key) < 16 {
			continue
		}
		mac := hmac.New(sha256.New, key)
		mac.Write(signed)
		expected := mac.Sum(nil)
		for _, sig := range hmacSigs {
			if subtle.ConstantTimeCompare(expected, sig) == 1 {
				return nil
			}
		}
		if !prefixed && len(key) == ed25519.PublicKeySize {
			for _, sig := range edSigs {
				if len(sig) == ed25519.SignatureSize && ed25519.Verify(ed25519.PublicKey(key), signed, sig) {
					return nil
				}
			}
		}
	}
	return &WebhookVerificationError{Reason: "no signature matches"}
}

// decodeSecret reads standard base64, with or without padding, and the
// URL-safe alphabet older endpoints used; both give the same key bytes.
func decodeSecret(encoded string) []byte {
	normalized := strings.NewReplacer("-", "+", "_", "/", "\r", "", "\n", "").Replace(strings.TrimRight(encoded, "="))
	key, err := base64.RawStdEncoding.DecodeString(normalized)
	if err != nil {
		return nil
	}
	return key
}
