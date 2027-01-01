package main

import (
	"errors"
	"fmt"
	"regexp"
	"strings"
)

const versionPattern = `(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}`

var validVersion = regexp.MustCompile(`^` + versionPattern + `$`)

func parseVersion(text string) (string, error) {
	version := strings.TrimSuffix(text, "\n")
	if !validVersion.MatchString(version) {
		return "", errors.New("expected a plain X.Y.Z version in cmd/cli/VERSION")
	}
	return version, nil
}

func isNewer(version, previous string) bool {
	old := strings.Split(previous, ".")
	for i, part := range strings.Split(version, ".") {
		if len(part) != len(old[i]) {
			return len(part) > len(old[i])
		}
		if part != old[i] {
			return part > old[i]
		}
	}
	return false
}

var stableRelease = regexp.MustCompile(`^  url "[^"\n]+/archive/[0-9a-f]{40}\.tar\.gz"
  version "(` + versionPattern + `)"
  sha256 "[0-9a-f]{64}"
$`)

func splitFormula(text, version string) (string, string, error) {
	const start = "  # Begin stable release (scripts/release)\n"
	const end = "  # End stable release\n"
	prefix, rest, _ := strings.Cut(text, start)
	previous, suffix, found := strings.Cut(rest, end)
	if !found || strings.Count(text, start) != 1 || strings.Count(text, end) != 1 {
		return "", "", errors.New("expected one stable release section in Formula/sbx.rb")
	}
	if previous != "" {
		match := stableRelease.FindStringSubmatch(previous)
		if match == nil {
			return "", "", errors.New("unrecognized stable release in Formula/sbx.rb")
		}
		if !isNewer(version, match[1]) {
			return "", "", fmt.Errorf("release must be newer than %s", match[1])
		}
	}
	return prefix + start, end + suffix, nil
}
