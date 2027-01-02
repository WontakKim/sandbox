//go:build vm_live

package vm_test

import (
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"

	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
	"sbx/proto"
	"sbx/proto/guest"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func directory(t *testing.T) string {
	t.Helper()
	path, err := filepath.EvalSymlinks(t.TempDir())
	check(t, err)
	check(t, os.Chmod(path, 0700))
	return path
}

func disk(t *testing.T) storage.Disk {
	t.Helper()
	d, err := storage.CreateDisk(filepath.Join(directory(t), "working.ext4"), 256<<20, 64<<20)
	check(t, err)
	return d
}

func runID() string {
	var b [16]byte
	rand.Read(b[:])
	return fmt.Sprintf("%x", b)
}

func boot(t *testing.T, c vm.Config) *vm.Machine {
	t.Helper()
	c.SystemDir = os.Getenv("SBX_TEST_SYSTEM")
	if c.SystemDir == "" {
		t.Fatal("set SBX_TEST_SYSTEM to a private make system-image output directory")
	}
	m, err := vm.Start(t.Context(), c)
	check(t, err)
	t.Cleanup(func() {
		if err := m.Close(); err != nil {
			t.Error(err)
		}
	})
	if m.Identity.GetMode() != c.Mode || m.Identity.GetRunId() != c.RunID || m.Identity.GetBootId() == "" {
		t.Fatalf("unexpected Guest identity: %v", m.Identity)
	}
	if m.Configure.Disk.GetSizeBytes() != uint64(c.Disk.Size) || m.Configure.Disk.GetKind() != c.Kind {
		t.Fatalf("working device mismatch: %v", m.Configure.Disk)
	}
	if c.Mode != guest.Mode_RUNTIME {
		if _, err := m.ListenSSH(3333); err == nil {
			t.Fatal("non-runtime SSH listener")
		}
	}
	if c.Mode != guest.Mode_BUILDER {
		if _, err := m.DialBuildKit(t.Context()); err == nil {
			t.Fatal("non-builder BuildKit connection")
		}
	}
	if vm.CheckDetached(c.Disk) == nil {
		t.Fatal("running VZ disk reported detached")
	}
	return m
}

func operation(m *vm.Machine) *guest.Operation {
	return &guest.Operation{RunId: m.Identity.RunId, BootId: m.Identity.BootId, Id: runID()}
}

func apply(t *testing.T, m *vm.Machine, request *guest.Mutation) {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), 20*time.Second)
	defer cancel()
	request.Operation = operation(m)
	r, err := m.Client.Apply(ctx, request)
	check(t, err)
	if r.GetDone() == nil || !proto.Equal(r.Operation, request.Operation) {
		t.Fatalf("%T: %v", request.Action, r)
	}
	_, err = m.Client.Acknowledge(ctx, r.Operation)
	check(t, err)
}

func configure(t *testing.T, m *vm.Machine) {
	t.Helper()
	apply(t, m, &guest.Mutation{Action: &guest.Mutation_Configure{Configure: m.Configure}})
}

func stop(t *testing.T, m *vm.Machine, d storage.Disk) {
	t.Helper()
	apply(t, m, &guest.Mutation{Action: &guest.Mutation_Shutdown{Shutdown: &rpc.Empty{}}})
	check(t, m.Close())
	check(t, vm.CheckDetached(d))
}

func TestPreparation(t *testing.T) {
	f, err := os.CreateTemp(directory(t), "stderr")
	check(t, err)
	defer f.Close()
	old := os.Stderr
	os.Stderr = f
	defer func() { os.Stderr = old }()
	defer func() {
		info, err := f.Stat()
		check(t, err)
		if info.Size() != 0 {
			t.Fatal("raw Guest diagnostics reached Host stderr")
		}
	}()
	c := vm.Config{Mode: guest.Mode_PREPARATION, Disk: disk(t), Kind: guest.Disk_NEW, Layers: directory(t), RunID: runID()}
	m := boot(t, c)
	if m.Configure.Network != nil {
		t.Fatal("network configured for offline preparation")
	}
	configure(t, m)
	stop(t, m, c.Disk)
	c.Kind = guest.Disk_PARENT
	c.RunID = runID()
	c.Disk = mustGrow(t, c.Disk)
	log, err := os.CreateTemp(directory(t), "console")
	check(t, err)
	defer log.Close()
	c.Console = log
	p := boot(t, c)
	if p.Configure.Disk.Id == m.Configure.Disk.Id {
		t.Fatal("reused device serial")
	}
	configure(t, p)
	stop(t, p, c.Disk)
	info, err := log.Stat()
	check(t, err)
	if info.Size() == 0 {
		t.Fatal("missing filesystem diagnostics in private console")
	}
}

func TestStartupDeadline(t *testing.T) {
	c := vm.Config{SystemDir: os.Getenv("SBX_TEST_SYSTEM"), Mode: guest.Mode_PREPARATION, Disk: disk(t), Kind: guest.Disk_NEW, RunID: runID(), Layers: directory(t)}
	ctx, cancel := context.WithDeadline(t.Context(), time.Now().Add(-time.Second))
	defer cancel()
	m, err := vm.Start(ctx, c)
	if err == nil {
		m.Close()
		t.Fatal("accepted machine beyond startup deadline")
	}
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("expected startup deadline, got %v", err)
	}
	check(t, vm.CheckDetached(c.Disk))
}

func TestInvalidSerial(t *testing.T) {
	c := vm.Config{Mode: guest.Mode_PREPARATION, Disk: disk(t), Kind: guest.Disk_NEW, Layers: directory(t), RunID: runID()}
	before, err := storage.SparseHash(c.Disk.Path)
	check(t, err)
	m := boot(t, c)
	cfg := proto.Clone(m.Configure).(*guest.Configure)
	cfg.Disk.Id = "other-disk"
	r, err := m.Client.Apply(t.Context(), &guest.Mutation{Operation: operation(m), Action: &guest.Mutation_Configure{Configure: cfg}})
	check(t, err)
	if r.GetFailure() == nil {
		t.Fatalf("expected serial mismatch, got %v", r)
	}
	_, err = m.Client.Acknowledge(t.Context(), r.Operation)
	check(t, err)
	stop(t, m, c.Disk)
	after, err := storage.SparseHash(c.Disk.Path)
	check(t, err)
	if before != after {
		t.Fatal("formatted a disk with a mismatched serial")
	}
}

func TestBuilder(t *testing.T) {
	c := vm.Config{Mode: guest.Mode_BUILDER, Disk: disk(t), Kind: guest.Disk_NEW, RunID: runID()}
	m := boot(t, c)
	if m.Gateway == nil || m.Configure.Network == nil || len(m.Configure.Network.Forward) != 0 {
		t.Fatal("expected independent builder gateway")
	}
	configure(t, m)
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	conn, err := rpc.NewClient(m.DialBuildKit)
	check(t, err)
	defer conn.Close()
	check(t, conn.Invoke(ctx, "/moby.buildkit.v1.Control/Info", &rpc.Empty{}, &rpc.Empty{}))
	check(t, conn.Close())
	stop(t, m, c.Disk)
	select {
	case <-m.Gateway.Done():
	default:
		t.Fatal("builder network remains open")
	}
	if _, err := m.DialBuildKit(ctx); err == nil {
		t.Fatal("dial succeeded after stop")
	}
}

func mustGrow(t *testing.T, d storage.Disk) storage.Disk {
	t.Helper()
	grown, err := d.Grow(d.Size*2, 64<<20)
	check(t, err)
	return grown
}
