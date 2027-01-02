//go:build vm_live

package vm_test

import (
	"context"
	"errors"
	"io"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"sbx/cmd/host/network"
	"sbx/cmd/host/state"
	"sbx/cmd/host/vm"
)

func TestHostCrash(t *testing.T) {
	if len(os.Args) > 2 && os.Args[len(os.Args)-2] == "vm-child" {
		_, m := runtimeMachine(t, os.Args[len(os.Args)-1], network.Policy{Default: "deny"})
		ready := os.NewFile(3, "ready")
		_, err := ready.WriteString(m.Identity.BootId)
		check(t, err)
		check(t, ready.Close())
		select {
		case <-m.Done():
			t.Fatal(m.Err())
		case <-time.After(30 * time.Second):
			t.Fatal("parent did not terminate test Host")
		}
		return
	}
	home := directory(t)
	ctx, cancel := context.WithTimeout(t.Context(), 40*time.Second)
	defer cancel()
	self, err := os.Executable()
	check(t, err)
	reader, writer, err := os.Pipe()
	check(t, err)
	defer reader.Close()
	defer writer.Close()
	cmd := exec.CommandContext(ctx, self, "-test.run=^TestHostCrash$", "--", "vm-child", home)
	cmd.ExtraFiles = []*os.File{writer}
	cmd.Stderr = os.Stderr
	cmd.Stdout = os.Stdout
	check(t, cmd.Start())
	defer func() {
		if cmd.ProcessState == nil {
			cmd.Process.Kill()
			cmd.Wait()
		}
	}()
	check(t, writer.Close())
	check(t, reader.SetReadDeadline(time.Now().Add(20*time.Second)))
	boot, err := io.ReadAll(reader)
	check(t, err)
	if len(boot) == 0 {
		t.Fatal("Host failed before verified boot")
	}
	s, err := state.Open(home)
	check(t, err)
	rows, err := s.Records(ctx)
	check(t, err)
	if len(rows) != 1 || rows[0].BootID != string(boot) || rows[0].Host.PID != cmd.Process.Pid {
		t.Fatalf("unexpected owner: %+v", rows)
	}
	r := rows[0]
	out, err := exec.CommandContext(ctx, "/usr/sbin/lsof", "-nP", "-t", r.Disk.Path).Output()
	check(t, err)
	pid, err := strconv.Atoi(strings.TrimSpace(string(out)))
	check(t, err)
	if pid <= 1 || pid == cmd.Process.Pid || pid == os.Getpid() {
		t.Fatalf("no independent VZ disk holder: %d", pid)
	}
	if err := vm.Detached(r); !errors.Is(err, vm.ErrDiskInUse) {
		t.Fatalf("expected positive detection of VZ disk holder, got %v", err)
	}
	check(t, cmd.Process.Kill())
	err = cmd.Wait()
	var exit *exec.ExitError
	if !errors.As(err, &exit) || exit.Sys().(syscall.WaitStatus).Signal() != syscall.SIGKILL {
		t.Fatalf("Host not killed: %v", err)
	}
	for {
		err = vm.Detached(r)
		if err == nil {
			break
		}
		select {
		case <-ctx.Done():
			t.Fatalf("no proof of detachment: %v", err)
		case <-time.After(20 * time.Millisecond):
		}
	}
	if !errors.Is(syscall.Kill(pid, 0), syscall.ESRCH) {
		t.Fatalf("VZ process %d still present after successful proof", pid)
	}
	check(t, s.Recover(ctx, r, vm.Detached))
	if _, err := os.Lstat(r.Disk.Path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("runtime disk not reclaimed: %v", err)
	}
}
