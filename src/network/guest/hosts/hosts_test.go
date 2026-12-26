package hosts

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

var singleHostMapping = regexp.MustCompile(`^[ \t\r\n]*192\.168\.127\.1[ \t]+host\.sbx[ \t\r\n]*$`)

func guestEtc(t *testing.T) string {
	t.Helper()
	etc := t.TempDir()
	if err := os.Chmod(etc, 0755); err != nil {
		t.Fatal(err)
	}
	return etc
}

func writeGuestHosts(t *testing.T, path, contents string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(contents), 0644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(path, 0644); err != nil {
		t.Fatal(err)
	}
}

func TestGuestSetup(t *testing.T) {
	etc := guestEtc(t)
	path := filepath.Join(etc, "hosts")
	var output strings.Builder
	if err := Setup(nil, etc, &output); err != nil || output.Len() != 0 {
		t.Fatalf("unexpected hosts setup on plain startup: %q, %v", output.String(), err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatalf("plain startup should not create hosts: %v", err)
	}
	if err := Setup([]string{"--reverse"}, etc, &output); err != nil || output.String() != "host.sbx ready!\n" {
		t.Fatalf("expected reverse setup confirmation: %q, %v", output.String(), err)
	}
	if data, err := os.ReadFile(path); err != nil || !singleHostMapping.Match(data) {
		t.Fatalf("expected only the internal mapping after setup, got %q, %v", data, err)
	}
	output.Reset()
	if err := os.WriteFile(path, []byte("127.0.0.1 host.sbx\n"), 0644); err != nil {
		t.Fatal(err)
	}
	if err := Setup([]string{"--reverse"}, etc, &output); err == nil || output.Len() != 0 {
		t.Fatalf("confirmed conflicting setup: %q, %v", output.String(), err)
	}
}

func TestGuestHosts(t *testing.T) {
	etc := guestEtc(t)
	path := filepath.Join(etc, "hosts")
	const initial = "127.0.0.1 localhost\n192.168.127.1 host.sbx.\n# host.sbx"
	writeGuestHosts(t, path, initial)
	if err := prepareHosts(etc); err != nil {
		t.Fatal(err)
	}
	if err := prepareHosts(etc); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(string(data), initial+"\n") || !singleHostMapping.Match(data[len(initial):]) {
		t.Fatalf("expected only the internal mapping after existing hosts; got %q", data)
	}
}

func TestGuestHostsMissing(t *testing.T) {
	etc := guestEtc(t)
	path := filepath.Join(etc, "hosts")
	if err := prepareHosts(etc); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(path)
	if err != nil || info.Mode()&0004 == 0 || info.Mode()&0022 != 0 {
		t.Fatalf("expected sandbox-readable hosts without shared write access: %v, %v", info, err)
	}
	if data, err := os.ReadFile(path); err != nil || !singleHostMapping.Match(data) {
		t.Fatalf("expected only the internal mapping in the new hosts file, got %q, %v", data, err)
	}
}

func TestGuestHostsConflict(t *testing.T) {
	etc := guestEtc(t)
	path := filepath.Join(etc, "hosts")
	const conflict = "192.168.127.1 host.sbx\n203.0.113.10 other HOST.SBX # alias\n"
	writeGuestHosts(t, path, conflict)
	if err := prepareHosts(etc); err == nil {
		t.Error("accepted conflicting host.sbx alias")
	}
	if data, err := os.ReadFile(path); err != nil || string(data) != conflict {
		t.Fatalf("changed conflicting file: %q, %v", data, err)
	}
}

func TestGuestHostsUnsafePaths(t *testing.T) {
	for _, kind := range []string{"directory symlink", "symlink", "hard link", "writable directory", "writable file", "private directory", "private file"} {
		t.Run(kind, func(t *testing.T) {
			etc := guestEtc(t)
			target := filepath.Join(etc, "hosts")
			writeGuestHosts(t, target, "original")
			var err error
			switch kind {
			case "directory symlink":
				alias := filepath.Join(etc, "alias")
				err = os.Symlink(etc, alias)
				etc = alias
			case "symlink":
				etc = guestEtc(t)
				err = os.Symlink(target, filepath.Join(etc, "hosts"))
			case "hard link":
				err = os.Link(target, filepath.Join(etc, "alias"))
			case "writable directory":
				err = os.Chmod(etc, 0775)
			case "writable file":
				err = os.Chmod(target, 0664)
			case "private directory":
				err = os.Chmod(etc, 0700)
			case "private file":
				err = os.Chmod(target, 0600)
			}
			if err != nil {
				t.Fatal(err)
			}
			if err := prepareHosts(etc); err == nil {
				t.Error("accepted unsafe hosts path")
			}
			if data, err := os.ReadFile(target); err != nil || string(data) != "original" {
				t.Fatalf("changed unsafe target: %q, %v", data, err)
			}
		})
	}
}
