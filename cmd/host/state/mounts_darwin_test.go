package state_test

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"sbx/cmd/host/state"
)

func TestWriterOverlap(t *testing.T) {
	s, home := fixture(t)
	a := project(t, s, filepath.Join(home, "a"))
	b := project(t, s, filepath.Join(home, "b"))
	first := start(t, s, a)
	nested := project(t, s, filepath.Join(a.Path, "nested"))
	if _, err := s.Start(t.Context(), nested); !errors.Is(err, state.ErrOverlap) {
		t.Fatal("nested projects admitted", err)
	}
	second := start(t, s, b)
	for _, path := range []string{a.Path, nested.Path, home, filepath.Join(home, ".sbx/cache")} {
		if err := second.AddMounts(t.Context(), state.Mount{Path: path}); !errors.Is(err, state.ErrOverlap) {
			t.Fatalf("unsafe source %s: %v", path, err)
		}
	}
	shared := project(t, s, filepath.Join(home, "shared"))
	file := filepath.Join(shared.Path, "data")
	check(t, os.WriteFile(file, []byte("private"), 0600))
	alias := filepath.Join(home, "alias")
	check(t, os.Symlink(file, alias))
	read := state.Mount{Path: alias}
	check(t, first.AddMounts(t.Context(), read))
	check(t, second.AddMounts(t.Context(), read))
	if _, err := s.Start(t.Context(), shared); !errors.Is(err, state.ErrOverlap) {
		t.Fatal("new project overlapped a previously shared source", err)
	}
	check(t, os.Rename(shared.Path, shared.Path+".moved"))
	check(t, os.Mkdir(shared.Path, 0700))
	check(t, os.WriteFile(file, nil, 0600))
	if err := second.AddMounts(t.Context(), state.Mount{Path: shared.Path + ".moved", Writable: true}); err == nil {
		t.Fatal("moved source hidden by replacement")
	}
}

func TestConcurrentWriters(t *testing.T) {
	s, home := fixture(t)
	first := start(t, s, project(t, s, filepath.Join(home, "a")))
	second := start(t, s, project(t, s, filepath.Join(home, "b")))
	shared := project(t, s, filepath.Join(home, "shared"))
	file := filepath.Join(shared.Path, "data")
	check(t, os.WriteFile(file, nil, 0600))
	result := make(chan error, 2)
	go func() { result <- first.AddMounts(t.Context(), state.Mount{Path: file, Writable: true}) }()
	go func() { result <- second.AddMounts(t.Context(), state.Mount{Path: shared.Path, Writable: true}) }()
	a, b := <-result, <-result
	if !(a == nil && errors.Is(b, state.ErrOverlap) || b == nil && errors.Is(a, state.ErrOverlap)) {
		t.Fatalf("expected one writer: %v / %v", a, b)
	}
}

func TestAdditionalDirectoryException(t *testing.T) {
	s, home := fixture(t)
	ctx := t.Context()
	first := start(t, s, project(t, s, filepath.Join(home, "a")))
	second := start(t, s, project(t, s, filepath.Join(home, "b")))
	shared := project(t, s, filepath.Join(home, "shared"))
	file := filepath.Join(home, "file")
	check(t, os.WriteFile(file, nil, 0600))
	check(t, first.AddMounts(ctx,
		state.Mount{Path: shared.Path, Writable: true, Additional: true},
		state.Mount{Path: file, Writable: true, Additional: true},
	))
	check(t, second.AddMounts(ctx, state.Mount{Path: shared.Path, Additional: true}))
	check(t, second.AddMounts(ctx, state.Mount{Path: shared.Path, Writable: true, Additional: true}))
	child := project(t, s, filepath.Join(shared.Path, "nested"))
	for _, denied := range []state.Mount{
		{Path: shared.Path},
		{Path: file, Additional: true},
		{Path: child.Path, Additional: true},
		{Path: first.Record().Workspace.Path, Additional: true},
	} {
		if err := second.AddMounts(ctx, denied); !errors.Is(err, state.ErrOverlap) {
			t.Fatalf("unexpected additional directory exception for %+v: %v", denied, err)
		}
	}
}

func TestLinkRoute(t *testing.T) {
	s, home := fixture(t)
	a := start(t, s, project(t, s, filepath.Join(home, "a")))
	target := project(t, s, filepath.Join(home, "target"))
	links := project(t, s, filepath.Join(home, "links"))
	link := filepath.Join(links.Path, "symlink")
	check(t, os.Symlink(target.Path, link))
	check(t, a.AddMounts(t.Context(), state.Mount{Path: link}))
	if _, err := s.Start(t.Context(), links); !errors.Is(err, state.ErrOverlap) {
		t.Fatalf("symlink parent writable: %v", err)
	}
}
