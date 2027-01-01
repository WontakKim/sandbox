package process

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestFrozenMembershipUntilReap(t *testing.T) {
	proc, dir := t.TempDir(), t.TempDir()
	write := func(name, data string) {
		t.Helper()
		if err := os.MkdirAll(filepath.Dir(name), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(name, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	stat := "321 (command with ) spaces) Z " + strings.Repeat("0 ", 18)
	write(proc+"/321/stat", stat+"31 0")
	write(proc+"/321/cgroup", "0::/\n")
	write(dir+"/cgroup.procs", "321\n")
	write(dir+"/cgroup.events", "frozen 1\npopulated 1\n")
	group := newGroup(dir, proc)
	if err := group.kill(); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"cgroup.freeze", "cgroup.kill"} {
		if b, err := os.ReadFile(dir + "/" + name); err != nil || string(b) != "1" {
			t.Fatalf("%s: %q %v", name, b, err)
		}
	}
	write(dir+"/cgroup.procs", "")
	write(dir+"/cgroup.events", "populated 0\nfrozen 1\n")
	if ok, err := group.reaped(); err != nil || ok {
		t.Fatalf("ignored a recorded zombie: %t %v", ok, err)
	}
	write(proc+"/321/stat", stat+"32 0")
	if ok, err := group.reaped(); err != nil || !ok {
		t.Fatalf("waited for reused PID: %t %v", ok, err)
	}
	write(proc+"/333/cgroup", "0::"+dir+"\n")
	if ok, err := group.reaped(); err != nil || ok {
		t.Fatalf("missed zombie absent from cgroup.procs: %t %v", ok, err)
	}
}
