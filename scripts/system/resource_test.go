package main

import (
	"archive/tar"
	"bytes"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

const abcSHA256 = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"

func TestRejectInvalidGuest(t *testing.T) {
	bad := filepath.Join(t.TempDir(), "sbx-guest")
	if err := os.WriteFile(bad, []byte("not a Go executable"), 0755); err != nil {
		t.Fatal(err)
	}
	if data, err := readGuest(bad); err == nil || len(data) != 0 {
		t.Fatal("accepted a non-executable guest")
	}
	if runtime.GOOS != "linux" || runtime.GOARCH != "arm64" {
		host, err := os.Executable()
		if err != nil {
			t.Fatal(err)
		}
		if data, err := readGuest(host); err == nil || len(data) != 0 {
			t.Fatalf("accepted a %s/%s guest", runtime.GOOS, runtime.GOARCH)
		}
	}
}

func TestStagedResource(t *testing.T) {
	base := t.TempDir()
	if err := os.Mkdir(filepath.Join(base, "tool"), 0700); err != nil {
		t.Fatal(err)
	}
	source := resource{"tool", "https://example.invalid/v1/tool.bin", 3, abcSHA256}
	name := filepath.Join(base, "tool", "tool.bin")
	if err := os.WriteFile(name, []byte("abc"), 0600); err != nil {
		t.Fatal(err)
	}
	if data, err := source.load(base); err != nil || string(data) != "abc" {
		t.Fatalf("staged bytes = %q, %v", data, err)
	}
	if err := os.WriteFile(name, []byte("abd"), 0600); err != nil {
		t.Fatal(err)
	}
	if data, err := source.load(base); err == nil || len(data) != 0 {
		t.Fatal("accepted a modified staged tool")
	}
}

func TestKernelMember(t *testing.T) {
	for _, tc := range []struct {
		name, member, data string
		valid              bool
	}{
		{"pinned", "./boot/Image", "abc", true},
		{"mismatched checksum", "./boot/Image", "abd", false},
		{"wrong kernel", "./boot/Image-debug", "abc", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var archive bytes.Buffer
			w := tar.NewWriter(&archive)
			if err := w.WriteHeader(&tar.Header{Name: tc.member, Size: int64(len(tc.data))}); err != nil {
				t.Fatal(err)
			}
			if _, err := w.Write([]byte(tc.data)); err != nil {
				t.Fatal(err)
			}
			if err := w.Close(); err != nil {
				t.Fatal(err)
			}
			data, err := readMember(&archive, "boot/Image", 3, abcSHA256)
			if tc.valid && (err != nil || string(data) != "abc") {
				t.Fatalf("kernel = %q, %v", data, err)
			}
			if !tc.valid && (err == nil || len(data) != 0) {
				t.Fatalf("returned %q, %v for unverified kernel", data, err)
			}
		})
	}
}

func TestVerifiedResource(t *testing.T) {
	data, err := readVerified(strings.NewReader("abc"), 3, abcSHA256)
	if err != nil || string(data) != "abc" {
		t.Fatalf("verified bytes = %q, %v", data, err)
	}
	for _, tc := range []struct {
		name, data, digest string
	}{
		{"tampered", "abd", abcSHA256},
		{"unverified", "abc", ""},
		{"truncated", "ab", abcSHA256},
		{"trailing bytes", "abcd", abcSHA256},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if data, err := readVerified(strings.NewReader(tc.data), 3, tc.digest); err == nil || len(data) != 0 {
				t.Fatalf("returned %q, %v for unverified input", data, err)
			}
		})
	}
}
