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

func readTestOperation(t *testing.T, fields string) (request, error) {
	t.Helper()
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, processID+".json"), []byte(`{"generation":"`+generation+`",`+fields+`}`), 0600); err != nil {
		t.Fatal(err)
	}
	return readOperation(dir, processID, generation)
}

func TestSeedAdmission(t *testing.T) {
	const bootstrap = `"action":"bootstrap","seed":true`
	r, err := readTestOperation(t, bootstrap+`,"mounts":[],"ssh":false`)
	if err != nil || !r.Seed {
		t.Fatalf("seed bootstrap: %v", err)
	}
	for _, extra := range []string{`"ssh":true`, `"mounts":[{"destination":"/datasets","kind":"directory"}]`} {
		if _, err := readTestOperation(t, bootstrap+`,`+extra); err == nil {
			t.Fatalf("allowed seed grant %s", extra)
		}
	}
	for _, action := range []string{"prepare-image", "inventory", "shutdown"} {
		if !canInvoke(action, true) {
			t.Errorf("seed rejected %s", action)
		}
	}
	for _, action := range []string{"ensure", "prepare", "release", "status", "clean", "retire"} {
		if canInvoke(action, true) || !canInvoke(action, false) {
			t.Errorf("expected %s only on runtime boots", action)
		}
	}
	if canInvoke("prepare-image", false) {
		t.Fatal("allowed promotion of a runtime boot")
	}
}

func TestPrepareImageRequest(t *testing.T) {
	const action = `"action":"prepare-image"`
	pin := `"sha256:` + strings.Repeat("a", 64) + `"`
	fields := action + `,"identity":{"index":` + pin + `,"manifest":` + pin + `,"layers":[` + pin + `],"command":["bash"]}`
	if _, err := readTestOperation(t, fields); err != nil {
		t.Fatal(err)
	}
	for _, invalid := range []string{
		action, strings.Replace(fields, pin, `"latest"`, 1), strings.Replace(fields, `[`+pin+`]`, `[]`, 1),
		fields + `,"slot":"` + instance + `"`, fields + `,"container":"` + instance + `"`,
		fields + `,"create":true`, fields + `,"previous":{}`, fields + `,"process":"` + instance + `"`,
		fields + `,"args":["bash"]`, fields + `,"env":{"KEY":"value"}`, fields + `,"ssh":true`,
		fields + `,"mounts":[{"destination":"/datasets","kind":"directory"}]`, fields + `,"seed":true`,
	} {
		if _, err := readTestOperation(t, invalid); err == nil {
			t.Fatalf("accepted %s", invalid)
		}
	}
}

func TestPreparedEnsureRequest(t *testing.T) {
	pin := `"sha256:` + strings.Repeat("b", 64) + `"`
	identity := `"identity":{"index":` + pin + `,"manifest":` + pin + `,"layers":[` + pin + `],"command":["bash"]}`
	fields := `"action":"ensure","slot":"` + processID + `","container":"` + instance + `",` + identity
	create := fields + `,"create":true,"previous":{}`
	if r, err := readTestOperation(t, create); err != nil || !r.Create || r.Prepared {
		t.Fatalf("archive create: %v", err)
	}
	if r, err := readTestOperation(t, create+`,"prepared":true`); err != nil || !r.Create || !r.Prepared {
		t.Fatalf("prepared create: %v", err)
	}
	for _, invalid := range []string{
		strings.Replace(create, pin, `"latest"`, 1) + `,"prepared":true`,
		fields + `,"create":false,"previous":{}`,
		fields + `,"create":true,"previous":{"/mnt/share":"file"}`,
		fields + `,"prepared":true,"create":false,"previous":{}`,
		fields + `,"prepared":true,"create":true,"previous":{"/mnt/share":"file"}`,
		`"action":"prepare-image","prepared":true,` + identity,
	} {
		if _, err := readTestOperation(t, invalid); err == nil {
			t.Fatalf("accepted %s", invalid)
		}
	}
}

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
