package main

import (
	"os"
	"strings"
	"testing"
)

const (
	beginStable = "  # Begin stable release (scripts/release)\n"
	endStable   = "  # End stable release\n"
)

func emptyFormula(t *testing.T) string {
	t.Helper()
	text, err := os.ReadFile("../../Formula/sbx.rb")
	if err != nil {
		t.Fatal(err)
	}
	prefix, rest, hasStart := strings.Cut(string(text), beginStable)
	_, suffix, hasEnd := strings.Cut(rest, endStable)
	if !hasStart || !hasEnd || strings.Count(string(text), beginStable) != 1 || strings.Count(string(text), endStable) != 1 {
		t.Fatal("expected one stable release section in the project formula")
	}
	return prefix + beginStable + endStable + suffix
}

func TestReleaseFormula(t *testing.T) {
	empty := emptyFormula(t)
	previous := `  url "https://github.com/Example-Org/Sandbox/archive/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.tar.gz"
  version "1.2.8"
  sha256 "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
`
	stable := strings.Replace(empty, endStable, previous+endStable, 1)
	for _, text := range []string{empty, stable} {
		prefix, suffix, err := splitFormula(text, "1.2.9")
		if err != nil || prefix+suffix != empty || !strings.HasSuffix(prefix, beginStable) || !strings.HasPrefix(suffix, endStable) {
			t.Fatalf("wrong stable release section: %v", err)
		}
	}
	for name, text := range map[string]string{
		"missing": "", "duplicate": empty + empty, "reversed": endStable + beginStable,
		"unrecognized": beginStable + "  invalid\n" + endStable,
		"equal":        strings.Replace(stable, "1.2.8", "1.2.9", 1),
		"older":        strings.Replace(stable, "1.2.8", "1.2.10", 1),
	} {
		if _, _, err := splitFormula(text, "1.2.9"); err == nil {
			t.Errorf("accepted %s formula", name)
		}
	}
}

func TestReleaseVersion(t *testing.T) {
	for input, want := range map[string]string{"1.2.9": "1.2.9", "1.2.9\n": "1.2.9", "0.10.0\n": "0.10.0"} {
		if version, err := parseVersion(input); err != nil || version != want {
			t.Errorf("parseVersion(%q) = %q, %v", input, version, err)
		}
	}
	for _, input := range []string{"", "v1.2.9", "01.2.9", "1.2", "1.2.9-rc1", "1.２.9", "1.2.9/..", "1.2.9\nextra", "1.2.08"} {
		if _, err := parseVersion(input); err == nil {
			t.Errorf("accepted %q", input)
		}
	}
	for _, test := range []struct {
		version, previous string
		newer             bool
	}{
		{"1.2.9", "1.2.9", false},
		{"1.2.9", "1.2.10", false},
		{"1.2.10", "1.2.9", true},
		{"1.10.0", "1.9.9", true},
		{"1.9.9", "2.0.0", false},
	} {
		if isNewer(test.version, test.previous) != test.newer {
			t.Errorf("%s newer than %s: want %t", test.version, test.previous, test.newer)
		}
	}
}
