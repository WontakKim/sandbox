package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const generation = "1234567890abcdef1234567890abcdef"
const instance = "fedcba0987654321fedcba0987654321"
const processID = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

func TestPrivateOperation(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, processID+".json")
	request := `{"action":"prepare","generation":"` + generation + `","container":"` + instance + `","process":"` + processID + `","args":["/bin/bash"],"env":{"VALUE":"a b"}}`
	write := func(data string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write(request)
	if _, err := readOperation(dir, processID, instance); err == nil {
		t.Fatal("accepted a different boot")
	}
	write(request)
	r, err := readOperation(dir, processID, generation)
	if err != nil || r.Env["VALUE"] != "a b" {
		t.Fatalf("unexpected request: %v", err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("left input behind")
	}
	for _, data := range []string{
		request + `{}`, strings.Replace(request, instance, "../bad", 1),
		strings.Replace(request, "prepare", "exec", 1), strings.Replace(request, "VALUE", "HOME", 1),
		strings.Replace(request, "a b", `a\u0000b`, 1),
	} {
		write(data)
		if _, err := readOperation(dir, processID, generation); err == nil {
			t.Fatal("accepted invalid operation")
		}
	}
	write(request)
	if err := os.Chmod(path, 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := readOperation(dir, processID, generation); err == nil {
		t.Fatal("accepted exposed request")
	}
	if _, err := readOperation(dir, "../escape", generation); err == nil {
		t.Fatal("accepted traversal")
	}
}
