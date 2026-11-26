package wellfriend

import (
	"crypto/ed25519"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"
)

// The shared signature vectors every Wellfriend verifier must pass.
func TestWebhookSignatureVectors(t *testing.T) {
	data, err := os.ReadFile("testdata/webhook-signature-vectors.json")
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		StandardWebhooks struct {
			Vectors []struct {
				Name, Secret, ID, Timestamp, Body, Signature, Expect string
				Now                                                  int64
			} `json:"vectors"`
		} `json:"standardWebhooks"`
	}
	if err := json.Unmarshal(data, &file); err != nil {
		t.Fatal(err)
	}
	if len(file.StandardWebhooks.Vectors) == 0 {
		t.Fatal("no vectors")
	}
	for _, v := range file.StandardWebhooks.Vectors {
		err := verifySignature([]byte(v.Body), v.ID, v.Timestamp, v.Signature, time.Unix(v.Now, 0), []string{v.Secret})
		var verr *WebhookVerificationError
		switch v.Expect {
		case "valid":
			if err != nil {
				t.Errorf("%s: %v", v.Name, err)
			}
		case "expired":
			if !errors.As(err, &verr) || !strings.Contains(verr.Reason, "tolerance") {
				t.Errorf("%s: want a tolerance failure, got %v", v.Name, err)
			}
		default:
			if !errors.As(err, &verr) {
				t.Errorf("%s: want a verification failure, got %v", v.Name, err)
			}
		}
	}
}

func TestVerifyWebhookReturnsTypedEvent(t *testing.T) {
	secret := "whsec_" + base64.StdEncoding.EncodeToString([]byte("0123456789abcdef0123456789abcdef"))
	body := []byte(`{"specversion":"1.0","id":"evt_1","source":"wellfriend://workspaces/ws_1","type":"com.wellfriend.document-operation.completed.v2","time":"2026-11-24T10:00:00.000Z","datacontenttype":"application/json","data":{"operationId":"op_1","tool":"compress-pdf","state":"completed","outputDocumentId":"doc_2"},"wellfriend":{"occurred_at":"2026-11-24T10:00:00.000Z","resource_revision":null,"sequence":"7"}}`)
	ts := time.Now().Unix()
	header := http.Header{}
	header.Set("webhook-id", "evt_1")
	header.Set("webhook-timestamp", itoa(ts))
	header.Set("webhook-signature", "v1,"+signHMAC(t, secret, "evt_1", ts, body))
	old := "whsec_" + base64.StdEncoding.EncodeToString([]byte("an old secret that was rotated!!"))
	event, err := VerifyWebhook(body, header, old, secret)
	if err != nil {
		t.Fatal(err)
	}
	if event.Type != EventDocumentOperationCompletedV2 || *event.Wellfriend.Sequence != "7" {
		t.Fatalf("event %+v", event)
	}
	data, err := event.DecodeData()
	if err != nil {
		t.Fatal(err)
	}
	payload, ok := data.(*DocumentOperationCompletedV2Data)
	if !ok || payload.OperationID != "op_1" || *payload.OutputDocumentID != "doc_2" {
		t.Fatalf("payload %T %+v", data, data)
	}
	if _, err := VerifyWebhook(append(body, ' '), header, secret); err == nil {
		t.Fatal("a changed body verified")
	}
	if _, err := VerifyWebhook(body, header, old); err == nil {
		t.Fatal("a wrong secret verified")
	}
	stale := header.Clone()
	stale.Set("webhook-timestamp", itoa(ts-400))
	stale.Set("webhook-signature", "v1,"+signHMAC(t, secret, "evt_1", ts-400, body))
	if _, err := VerifyWebhook(body, stale, secret); err == nil {
		t.Fatal("a stale delivery verified")
	}
}

func TestVerifyWebhookEd25519(t *testing.T) {
	pub, priv, _ := ed25519.GenerateKey(rand.Reader)
	body := []byte(`{"specversion":"1.0","id":"evt_2","source":"wellfriend://workspaces/ws_1","type":"com.wellfriend.webhook.test.v2","time":"2026-11-24T10:00:00Z","datacontenttype":"application/json","data":{},"wellfriend":{"occurred_at":"2026-11-24T10:00:00Z","resource_revision":null,"sequence":null}}`)
	ts := time.Now().Unix()
	sig := ed25519.Sign(priv, []byte("evt_2."+itoa(ts)+"."+string(body)))
	header := http.Header{}
	header.Set("webhook-id", "evt_2")
	header.Set("webhook-timestamp", itoa(ts))
	header.Set("webhook-signature", "v1a,"+base64.StdEncoding.EncodeToString(sig))
	if _, err := VerifyWebhook(body, header, base64.StdEncoding.EncodeToString(pub)); err != nil {
		t.Fatal(err)
	}
	other, _, _ := ed25519.GenerateKey(rand.Reader)
	if _, err := VerifyWebhook(body, header, base64.StdEncoding.EncodeToString(other)); err == nil {
		t.Fatal("another public key verified")
	}
}

func signHMAC(t *testing.T, secret, id string, ts int64, body []byte) string {
	t.Helper()
	mac := hmac.New(sha256.New, decodeSecret(strings.TrimPrefix(secret, "whsec_")))
	mac.Write([]byte(id + "." + itoa(ts) + "."))
	mac.Write(body)
	return base64.StdEncoding.EncodeToString(mac.Sum(nil))
}

func itoa(n int64) string { return strconv.FormatInt(n, 10) }
