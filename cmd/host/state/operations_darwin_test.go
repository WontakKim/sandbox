package state_test

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"sbx/cmd/host/state"
)

func TestPersistBeforeAcknowledgement(t *testing.T) {
	s, home := fixture(t)
	ctx := t.Context()
	o := start(t, s, project(t, s, filepath.Join(home, "project")))
	run := o.Record().RunID
	const id = "op-123"
	second, err := state.Open(home)
	check(t, err)
	starts := make(chan error, 2)
	for _, store := range []*state.Store{s, second} {
		go func() { starts <- store.Begin(ctx, run, id) }()
	}
	a, b := <-starts, <-starts
	if !(a == nil && errors.Is(b, state.ErrDuplicate) || b == nil && errors.Is(a, state.ErrDuplicate)) {
		t.Fatal("ambiguous permission to send request", a, b)
	}
	if _, err := second.Result(run, id); !errors.Is(err, state.ErrUnknown) {
		t.Fatal("pending request has a definitive outcome", err)
	}
	outcome := []byte{0x08, 0x11}
	lost := errors.New("ack lost")
	ack := func() error {
		got, err := second.Result(run, id)
		check(t, err)
		if !bytes.Equal(got, outcome) {
			t.Fatalf("ack before result: %x", got)
		}
		return lost
	}
	if err := s.Complete(ctx, run, id, outcome, ack); !errors.Is(err, lost) {
		t.Fatal("ack failure not reported", err)
	}
	if err := second.Begin(ctx, run, id); !errors.Is(err, state.ErrDuplicate) {
		t.Fatal("duplicate execution after lost ack", err)
	}
	acked := false
	check(t, second.Complete(ctx, run, id, outcome, func() error { acked = true; return nil }))
	if !acked {
		t.Fatal("did not retry acknowledgement")
	}
	unexpected := func() error { t.Fatal("acknowledged an unverified outcome"); return nil }
	if s.Complete(ctx, run, id, []byte("other"), unexpected) == nil || s.Complete(ctx, run, "unissued", outcome, unexpected) == nil {
		t.Fatal("accepted conflicting or unissued outcome")
	}
	other := start(t, s, project(t, s, filepath.Join(home, "other"))).Record().RunID
	if _, err := s.Result(other, id); err == nil {
		t.Fatal("read outcome from another run")
	}
	check(t, s.Begin(ctx, other, "other"))
	check(t, o.Finish(ctx, nil))
	if _, err := s.Result(run, id); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("outcome leaked beyond teardown", err)
	}
	if err := s.Begin(ctx, other, "other"); !errors.Is(err, state.ErrDuplicate) {
		t.Fatal("lost another run's pending operation", err)
	}
}

func TestFailedPersistenceWithholdsAck(t *testing.T) {
	s, home := fixture(t)
	ctx := t.Context()
	const run = "0123456789abcdef0123456789abcdef"
	check(t, s.Begin(ctx, run, "pending"))
	operations := filepath.Join(home, ".sbx/state/operations")
	check(t, os.Rename(operations, operations+".saved"))
	check(t, os.Symlink(operations+".saved", operations))
	if err := s.Complete(ctx, run, "pending", []byte("exit 9"), func() error {
		t.Fatal("ack after failed persistence")
		return nil
	}); err == nil {
		t.Fatal("trusted redirected operation directory")
	}
	check(t, os.Remove(operations))
	check(t, os.Rename(operations+".saved", operations))
	if err := s.Begin(ctx, run, "pending"); !errors.Is(err, state.ErrDuplicate) {
		t.Fatal("permitted a replay after failed persistence", err)
	}
}
