package image

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"maps"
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
	in := stage(t, s, d)
	previous := fixture(t, in.outputDir, "shared", "old")
	old := previous.finish(t).Digest
	check(t, in.Publish(t.Context(), old))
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
	publish(t, s, d, "shared", "updated")
	check(t, s.Collect(ctx))
	shared := previous.manifest.Layers[0].Digest
	retired := []digest.Digest{old, previous.manifest.Config.Digest, previous.manifest.Layers[1].Digest}
	for _, id := range append(retired, shared) {
		data, err := os.ReadFile(blob(s.dir, id))
		if err != nil || sum(data) != id {
			t.Errorf("missing or corrupt pinned blob %s: %v", id, err)
		}
	}
	check(t, release.Close())
	check(t, cmd.Wait())
	check(t, s.Collect(t.Context()))
	for _, id := range retired {
		absent(t, blob(s.dir, id))
	}
	stat(t, blob(s.dir, shared))
}

func TestConcurrentPublication(t *testing.T) {
	root := temp(t)
	s, err := Open(root)
	check(t, err)
	d := global(t, root, "a", "FROM alpine")
	other := global(t, root, "b", "FROM alpine")
	want := map[string]digest.Digest{}
	for _, same := range []bool{false, true} {
		if same {
			other = d
		}
		left, right := stage(t, s, d), stage(t, s, other)
		a, b := output(t, left, "left"), output(t, right, "right")
		if same {
			a = output(t, left, "third")
			b = output(t, right, "fourth")
		}
		type result struct {
			id  digest.Digest
			err error
		}
		start := make(chan struct{})
		done := make(chan result, 2)
		go func() { <-start; done <- result{a, left.Publish(t.Context(), a)} }()
		go func() { <-start; done <- result{b, right.Publish(t.Context(), b)} }()
		close(start)
		first, second := <-done, <-done
		if same {
			if (first.err == nil) == (second.err == nil) {
				t.Fatal("expected one winner", first, second)
			}
			if first.err != nil {
				first = second
			}
			want["global/a"] = first.id
		} else {
			check(t, first.err)
			check(t, second.err)
			want["global/a"], want["global/b"] = a, b
		}
		rows, err := s.List(t.Context())
		check(t, err)
		got := map[string]digest.Digest{}
		for _, row := range rows {
			got[row.Reference] = row.Manifest.Digest
		}
		if len(rows) != len(want) || !maps.Equal(got, want) {
			t.Fatalf("published %v, want %v", got, want)
		}
	}
}
