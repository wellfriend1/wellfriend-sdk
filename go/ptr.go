package wellfriend

import (
	"encoding/json"
	"fmt"
)

// Ptr returns a pointer to v, for optional fields:
//
//	&wellfriend.CompressPDFParams{Profile: wellfriend.Ptr(wellfriend.CompressPDFProfileMedium)}
func Ptr[T any](v T) *T { return &v }

// String returns a pointer to s.
func String(s string) *string { return &s }

// Int64 returns a pointer to n.
func Int64(n int64) *int64 { return &n }

// Float64 returns a pointer to f.
func Float64(f float64) *float64 { return &f }

// Bool returns a pointer to b.
func Bool(b bool) *bool { return &b }

// Object is a JSON object the API documents as free-form. Decode it into a
// type of your own, or read Raw.
type Object struct {
	Raw json.RawMessage
}

// UnmarshalJSON keeps the raw bytes.
func (o *Object) UnmarshalJSON(data []byte) error {
	o.Raw = append(json.RawMessage(nil), data...)
	return nil
}

// MarshalJSON returns the raw bytes.
func (o Object) MarshalJSON() ([]byte, error) {
	if len(o.Raw) == 0 {
		return []byte("null"), nil
	}
	return o.Raw, nil
}

// Decode unmarshals the object into v.
func (o *Object) Decode(v any) error {
	if len(o.Raw) == 0 {
		return fmt.Errorf("wellfriend: empty object")
	}
	return json.Unmarshal(o.Raw, v)
}

// String returns the object as JSON text.
func (o Object) String() string { return string(o.Raw) }
