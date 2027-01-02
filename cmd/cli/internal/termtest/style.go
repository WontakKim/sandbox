// Package termtest observes the CLI's text styles in terminal tests.
package termtest

import (
	"regexp"
	"strconv"
	"strings"
	"testing"
)

type Style struct {
	Bold, Dim bool
	Color     int
}

var sgr = regexp.MustCompile(`^\x1b\[([0-9;]*)m`)

// Styles returns one state per byte so callers can use offsets in plain text.
func Styles(t *testing.T, text string) (string, []Style) {
	t.Helper()
	var style Style
	var styles []Style
	var plain strings.Builder
	for len(text) > 0 {
		match := sgr.FindStringSubmatch(text)
		if match == nil {
			plain.WriteByte(text[0])
			styles = append(styles, style)
			text = text[1:]
			continue
		}
		text = text[len(match[0]):]
		parameters := strings.Split(match[1], ";")
		for len(parameters) > 0 {
			parameter := parameters[0]
			parameters = parameters[1:]
			code, err := strconv.Atoi(parameter)
			if err != nil && parameter != "" {
				t.Fatal(err)
			}
			switch code {
			case 0:
				style = Style{}
			case 1:
				style.Bold = true
			case 2:
				style.Dim = true
			case 22:
				style.Bold, style.Dim = false, false
			case 30, 31, 32, 33, 34, 35, 36, 37:
				style.Color = code
			case 38:
				// Palette entries 0–7 are the same terminal colors as SGR 30–37.
				if len(parameters) < 2 || parameters[0] != "5" {
					t.Fatalf("expected indexed color in %q", match[0])
				}
				index, err := strconv.Atoi(parameters[1])
				if err != nil || index > 7 {
					t.Fatalf("expected a basic foreground color in %q", match[0])
				}
				style.Color = 30 + index
				parameters = parameters[2:]
			case 39:
				style.Color = 0
			default:
				t.Fatalf("unexpected SGR parameter %q in %q", parameter, match[0])
			}
		}
	}
	if style != (Style{}) {
		t.Errorf("style leaked after %q: %+v", plain.String(), style)
	}
	return plain.String(), styles
}
