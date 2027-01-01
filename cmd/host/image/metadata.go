package image

import (
	"bytes"
	"encoding/json"
	"errors"
	"strings"
	"unicode/utf8"
)

// encoding/json otherwise merges repeated members, including case aliases.
// A hidden reference would make a reachability walk unsafe for deletion.
func checkJSON(dec *json.Decoder, depth int) error {
	if depth > 64 {
		return errors.New("OCI metadata nesting limit exceeded")
	}
	token, err := dec.Token()
	if err != nil {
		return err
	}
	open, ok := token.(json.Delim)
	if !ok {
		return nil
	}
	seen := make(map[string]bool)
	for dec.More() {
		if open == '{' {
			key, err := dec.Token()
			if err != nil {
				return err
			}
			// JSON matches ASCII field names against both long S and Kelvin sign.
			name := strings.ToLower(strings.ToUpper(key.(string)))
			if seen[name] {
				return errors.New("ambiguous OCI metadata member")
			}
			if depth == 0 && name == "moby.buildkit.cache.v0" {
				return errors.New("inline build cache is not allowed")
			}
			seen[name] = true
		}
		if err := checkJSON(dec, depth+1); err != nil {
			return err
		}
	}
	_, err = dec.Token()
	return err
}

func decodeMetadata(data []byte, target any, strict bool) error {
	if !utf8.Valid(data) || !json.Valid(data) {
		return errors.New("invalid OCI metadata JSON")
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	if err := checkJSON(dec, 0); err != nil {
		return err
	}
	dec = json.NewDecoder(bytes.NewReader(data))
	if strict {
		dec.DisallowUnknownFields()
	}
	return dec.Decode(target)
}
