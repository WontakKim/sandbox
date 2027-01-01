package image

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestPublishFirstLayoutSyncFailures(t *testing.T) {
	for _, fail := range []string{"blob", "blobs/sha256", "blobs", "index.json", "oci-layout", "ingest", "layout", "images parent", "images"} {
		t.Run(fail, func(t *testing.T) {
			root := temp(t)
			s, err := Open(root)
			check(t, err)
			d, err := Builtin("ubuntu")
			check(t, err)
			in := stage(t, s, d)
			id := output(t, in, "first")
			fault := errors.New("injected sync failure")
			s.sync = func(f *os.File) error {
				path := f.Name()
				switch path {
				case root:
					path = "images parent"
				case root + "/images":
					path = "images"
				case filepath.Dir(in.outputDir) + "/verified":
					path = "layout"
				default:
					path = strings.TrimPrefix(path, filepath.Dir(in.outputDir)+"/verified/")
					if strings.HasPrefix(path, "blobs/sha256/") {
						path = "blob"
					}
				}
				if path == fail {
					return fault
				}
				return f.Sync()
			}
			err = in.Publish(t.Context(), id)
			if !errors.Is(err, fault) {
				t.Fatalf("sync failure not surfaced: %v", err)
			}
			if fail == "images" {
				if !errors.Is(err, ErrCommitUncertain) {
					t.Fatal("reported a safe retry after index replacement", err)
				}
				stat(t, s.dir+"/index.json")
			} else {
				absent(t, s.dir)
			}
		})
	}
}

func TestUpdateSyncFailures(t *testing.T) {
	for _, operation := range []string{"replace", "remove"} {
		for _, fail := range []string{"new index", "registered blobs", "committed index"} {
			if operation == "remove" && fail == "registered blobs" {
				continue
			}
			t.Run(operation+"/"+fail, func(t *testing.T) {
				root := temp(t)
				s, err := Open(root)
				check(t, err)
				d := global(t, root, "dev", "FROM alpine")
				old := publish(t, s, d, "previous")
				before := load(t, s.dir+"/index.json")
				p, err := s.Pin(t.Context(), d.Reference())
				check(t, err)
				check(t, p.Close())
				in := stage(t, s, global(t, root, "dev", "FROM alpine\n# changed"))
				id := output(t, in, "replacement")
				fault := errors.New("injected sync failure")
				s.sync = func(f *os.File) error {
					switch {
					case fail == "new index" && filepath.Base(f.Name()) == "index.json":
						return fault
					case fail == "registered blobs" && f.Name() == s.dir+"/blobs/sha256":
						stat(t, blob(s.dir, id))
						return fault
					case fail == "committed index" && f.Name() == s.dir && !bytes.Equal(before, load(t, s.dir+"/index.json")):
						return fault
					}
					return f.Sync()
				}
				if operation == "replace" {
					err = in.Publish(t.Context(), id)
				} else {
					err = s.Remove(t.Context(), p.Packed)
				}
				if !errors.Is(err, fault) {
					t.Fatalf("sync failure not surfaced: %v", err)
				}
				changed := !bytes.Equal(before, load(t, s.dir+"/index.json"))
				if changed != (fail == "committed index") || errors.Is(err, ErrCommitUncertain) != changed {
					t.Fatalf("incorrect durability outcome: changed=%v err=%v", changed, err)
				}
				stat(t, blob(s.dir, old))
				if changed {
					if err := s.Collect(t.Context()); !errors.Is(err, fault) {
						t.Error("recovery ignored unresolved durability", err)
					}
					stat(t, blob(s.dir, old))
					s.sync = (*os.File).Sync
					check(t, s.Collect(t.Context()))
					absent(t, blob(s.dir, old))
				}
			})
		}
	}
}
