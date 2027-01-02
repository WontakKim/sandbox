package workspace

import (
	"context"
	"errors"
	"net"
	"os"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/opencontainers/go-digest"
	"google.golang.org/grpc/test/bufconn"

	"sbx/cmd/host/state"
	"sbx/cmd/host/vm"
	"sbx/proto"
	wire "sbx/proto/guest"
)

func TestRuntimeMountOnce(t *testing.T) {
	var mounts atomic.Int32
	boot := &runtimeBoot{}
	mount := func() error { mounts.Add(1); return nil }
	var contenders sync.WaitGroup
	for range 6 {
		contenders.Go(func() {
			if err := boot.mount(containerImage, mount); err != nil {
				t.Error(err)
			}
		})
	}
	contenders.Wait()
	checkRequest(t, boot.mount(digest.FromString("late"), mount))
	if mounts.Load() != 2 {
		t.Fatal("not one mount per digest")
	}
	unknown := digest.FromString("unknown")
	if !errors.Is(boot.mount(unknown, func() error { return state.ErrUnknown }), state.ErrUnknown) {
		t.Fatal("lost uncertainty")
	}
	if boot.mount(unknown, mount) == nil || mounts.Load() != 2 {
		t.Fatal("replayed unknown mount")
	}
	checkRequest(t, boot.mount(containerImage, mount))
}

func TestIndependentMounts(t *testing.T) {
	var boot runtimeBoot
	started, release := make(chan struct{}), make(chan struct{})
	var group sync.WaitGroup
	defer group.Wait()
	defer close(release)
	group.Go(func() {
		check := boot.mount(containerImage, func() error { close(started); <-release; return nil })
		if check != nil {
			t.Error(check)
		}
	})
	<-started
	ready := make(chan error, 1)
	group.Go(func() { ready <- boot.mount(digest.FromString("other"), func() error { return nil }) })
	select {
	case err := <-ready:
		checkRequest(t, err)
	case <-time.After(2 * time.Second):
		t.Fatal("independent image waited for blocked mount")
	}
}

func TestRuntimeJournalAndLoss(t *testing.T) {
	for _, failedClose := range []bool{false, true} {
		h := requestFixture(t)
		ctx, cancel := context.WithTimeout(t.Context(), 8*time.Second)
		defer cancel()
		owner, err := h.store.Start(ctx, h.owner)
		checkRequest(t, err)
		disk, err := owner.CreateDisk(ctx, 1<<20, 1<<20)
		checkRequest(t, err)
		run := owner.Record().RunID
		peer := &containerGuest{store: h.store}
		server, err := wire.NewServer(wire.Mode_RUNTIME, run, "boot", peer)
		checkRequest(t, err)
		socket := bufconn.Listen(65536)
		go server.Serve(socket)
		defer server.Stop()
		conn, err := rpc.NewClient(func(ctx context.Context) (net.Conn, error) { return socket.DialContext(ctx) })
		checkRequest(t, err)
		defer conn.Close()
		raw := wire.NewGuestClient(conn)
		id, err := wire.Verify(ctx, raw, wire.Mode_RUNTIME, run, "boot")
		checkRequest(t, err)
		shutdown := make(chan struct{})
		local := newLocalWorkspace(h.store, owner, func() { close(shutdown) })
		a, err := local.begin(ctx, "pending")
		checkRequest(t, err)
		lost := make(chan struct{})
		closed := false
		boot := &runtimeBoot{}
		peer.onAck = func() error {
			if owner.Record().BootID != "boot" {
				return errors.New("boot not recorded before configure")
			}
			return nil
		}
		machine := &vm.Machine{Identity: id, Client: raw, Configure: &wire.Configure{Disk: &wire.Disk{Id: "owned"}}}
		checkRequest(t, boot.configure(ctx, local, machine))
		go watchRuntime(local, lost)
		close(lost)
		select {
		case <-shutdown:
		case <-ctx.Done():
			t.Fatal("runtime loss did not signal shutdown")
		}
		if a.ctx.Err() == nil {
			t.Fatal("lost runtime still accepting work")
		}
		a.finish()
		err = boot.finish(owner, func() error {
			closed = true
			peer.mu.Lock()
			defer peer.mu.Unlock()
			if len(peer.calls) != 2 || peer.calls[0].GetConfigure().GetDisk().GetId() != "owned" || peer.calls[1].GetShutdown() == nil || peer.acks != 2 {
				t.Errorf("missing journaled configure/shutdown: %v", peer.calls)
			}
			if failedClose {
				return errors.New("stop unconfirmed")
			}
			return nil
		}, vm.Detached)
		if !closed || (err != nil) != failedClose {
			t.Fatalf("close=%t: %v", closed, err)
		}
		_, statErr := os.Stat(disk.Path)
		if failedClose && statErr != nil || !failedClose && !errors.Is(statErr, os.ErrNotExist) {
			t.Fatalf("disk after shutdown: %v", statErr)
		}
	}
}
