package image

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"

	"github.com/opencontainers/go-digest"
)

func absent(t *testing.T, path string) {
	t.Helper()
	if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected %q absent; got %v", path, err)
	}
}

func TestCollectSharedAndReplaced(t *testing.T) {
	root := temp(t)
	s, err := Open(root)
	check(t, err)
	d := global(t, root, "base", "FROM alpine")
	old := publish(t, s, d, "original")
	base := publish(t, s, d, "shared")
	absent(t, blob(s.dir, old))
	child := global(t, root, "dev", "FROM sbx/base:latest")
	childID := publish(t, s, child, "shared", "extra")
	p, err := s.Pin(t.Context(), d.Reference())
	check(t, err)
	shared, err := p.LayerPath(0)
	check(t, err)
	check(t, p.Close())
	check(t, s.Remove(t.Context(), p.Packed))
	absent(t, blob(s.dir, base))
	stat(t, shared)
	c, err := s.Pin(t.Context(), child.Reference())
	check(t, err)
	check(t, c.Close())
	if c.Manifest.Digest != childID {
		t.Fatal("child disappeared")
	}
	if err := s.Remove(t.Context(), p.Packed); err == nil {
		t.Fatal("removed stale selection")
	}
	check(t, s.Remove(t.Context(), c.Packed))
	absent(t, shared)
	absent(t, blob(s.dir, childID))
}

func TestCollectRecovery(t *testing.T) {
	for _, fault := range []string{"none", "duplicate members", "manifest", "layer", "symlink"} {
		t.Run(fault, func(t *testing.T) {
			root, f, idx := seeded(t)
			s, err := Open(root)
			check(t, err)
			lost := put(t, f.dir, "text/plain", []byte("left from interrupted publish"))
			path := blob(f.dir, lost.Digest)
			outside := temp(t) + "/private"
			write(t, outside, "untouched")
			switch fault {
			case "duplicate members":
				write(t, f.dir+"/index.json", strings.TrimSuffix(string(encoded(t, idx)), "}")+`,"manifests":[]}`)
			case "manifest":
				write(t, blob(f.dir, idx.Manifests[0].Digest), "bad")
			case "layer":
				d := f.manifest.Layers[0]
				write(t, blob(f.dir, d.Digest), strings.Repeat("x", int(d.Size)))
			case "symlink":
				check(t, os.Remove(path))
				check(t, os.Symlink(outside, path))
			}
			err = s.Collect(t.Context())
			if fault == "none" {
				check(t, err)
				absent(t, path)
			} else {
				if err == nil {
					t.Error("silently skipped unsafe state")
				}
				if _, err := os.Lstat(path); err != nil {
					t.Error("removed uncertain content", err)
				}
			}
			if string(load(t, outside)) != "untouched" {
				t.Fatal("modified unrelated file")
			}
		})
	}
}

func TestCollectAcrossProcesses(t *testing.T) {
	if root := os.Getenv("SBX_TEST_PIN_ROOT"); root != "" {
		s, err := Open(root)
		check(t, err)
		p, err := s.Pin(t.Context(), "global/dev")
		check(t, err)
		defer p.Close()
		fmt.Println(p.Manifest.Digest)
		_, err = io.Copy(io.Discard, os.Stdin)
		check(t, err)
		return
	}
	root := temp(t)
	s, err := Open(root)
	check(t, err)
	d := global(t, root, "dev", "FROM alpine")
	old := publish(t, s, d, "old")
	ctx, cancel := context.WithTimeout(t.Context(), 15*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestCollectAcrossProcesses$")
	cmd.Env = append(os.Environ(), "SBX_TEST_PIN_ROOT="+root)
	reader, err := cmd.StdoutPipe()
	check(t, err)
	release, err := cmd.StdinPipe()
	check(t, err)
	cmd.Stderr = os.Stderr
	check(t, cmd.Start())
	line, err := bufio.NewReader(reader).ReadString('\n')
	check(t, err)
	if digest.Digest(strings.TrimSpace(line)) != old {
		t.Fatal(line)
	}
	publish(t, s, d, "updated")
	check(t, s.Collect(ctx))
	stat(t, blob(s.dir, old))
	check(t, release.Close())
	check(t, cmd.Wait())
	check(t, s.Collect(t.Context()))
	absent(t, blob(s.dir, old))
}

func TestConcurrentPublication(t *testing.T) {
	root := temp(t)
	s, err := Open(root)
	check(t, err)
	for _, same := range []bool{false, true} {
		d := global(t, root, "a", "FROM alpine")
		other := global(t, root, "b", "FROM alpine")
		if same {
			other = d
		}
		left, right := stage(t, s, d), stage(t, s, other)
		a, b := output(t, left, "left"), output(t, right, "right")
		if same {
			a = output(t, left, "third")
			b = output(t, right, "fourth")
		}
		start := make(chan struct{})
		done := make(chan error, 2)
		go func() { <-start; done <- left.Publish(t.Context(), a) }()
		go func() { <-start; done <- right.Publish(t.Context(), b) }()
		close(start)
		first, second := <-done, <-done
		if same && ((first == nil) == (second == nil)) {
			t.Fatal("expected one winner", first, second)
		}
		if !same {
			check(t, first)
			check(t, second)
		}
		rows, err := s.List(t.Context())
		check(t, err)
		if len(rows) != 2 {
			t.Fatalf("lost reference: %+v", rows)
		}
	}
}
