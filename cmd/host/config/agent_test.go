package config

import (
	"io"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestAgentOptInAndReplacement(t *testing.T) {
	p := fixture(t)
	dir, err := os.MkdirTemp("", "a")
	must(t, err)
	defer os.RemoveAll(dir)
	root, err := filepath.EvalSymlinks(dir)
	must(t, err)
	path := root + "/s"
	listen := func() *net.UnixListener {
		ln, err := net.ListenUnix("unix", &net.UnixAddr{Name: path, Net: "unix"})
		must(t, err)
		ln.SetUnlinkOnClose(false)
		t.Cleanup(func() { ln.Close() })
		return ln
	}
	ln := listen()
	image := Image{Command: "bash"}
	off := resolved(t, p)
	a, err := off.Authorize(image, path, allow)
	must(t, err)
	if a.Agent != nil || off.WantsAgent() {
		t.Fatal("default forwarded agent")
	}
	put(t, p.Path+"/.sbx/config.yaml", "ssh: {forward_agent: true}")
	if _, err := p.Resolve(Options{}, nil); err == nil {
		t.Fatal("unapproved socket lookup")
	}
	plan := resolved(t, p)
	if !plan.WantsAgent() {
		t.Fatal("missing opt-in")
	}
	must(t, os.Symlink(path, root+"/l"))
	must(t, os.Symlink(root, p.Home+"/linked"))
	put(t, p.Home+"/private-marker", "x")
	for _, bad := range []string{"", "relative", root + "/l", p.Home + "/linked/s", root + "/./s", p.Home + "/private-marker"} {
		if _, err := plan.Authorize(image, bad, allow); err == nil || strings.Contains(err.Error(), "private-marker") {
			t.Fatal(bad, err)
		}
	}
	if _, err := plan.Authorize(image, path, nil); err == nil {
		t.Fatal("unapproved agent target")
	}
	must(t, ln.SetDeadline(time.Now().Add(20*time.Millisecond)))
	if conn, err := ln.Accept(); err == nil {
		conn.Close()
		t.Fatal("connected before approval")
	}
	beforeSocket := saveTrust(t, p)
	a, err = plan.Authorize(image, path, allow)
	must(t, err)
	if a.Agent == nil || a.Agent.Path != path || len(a.Mounts) != 0 {
		t.Fatal("wrong agent grant")
	}
	must(t, ln.SetDeadline(time.Now().Add(time.Second)))
	conn, err := ln.Accept()
	must(t, err)
	defer conn.Close()
	must(t, conn.SetReadDeadline(time.Now().Add(time.Second)))
	if _, err := conn.Read(make([]byte, 1)); err != io.EOF {
		t.Fatal("agent probe sent data or was left open", err)
	}
	must(t, a.Recheck())
	withSocket := saveTrust(t, p)
	beforeSocket()
	if a.Recheck() == nil {
		t.Fatal("live socket retained its withdrawn permission")
	}
	withSocket()
	must(t, a.Recheck())
	must(t, ln.Close())
	if a.Recheck() == nil {
		t.Fatal("stale agent")
	}
	must(t, os.Rename(path, root+"/old"))
	listen()
	if a.Recheck() == nil {
		t.Fatal("replaced socket")
	}
	if _, err := resolved(t, p).Authorize(image, path, nil); err == nil {
		t.Fatal("reused replaced socket")
	}
}
