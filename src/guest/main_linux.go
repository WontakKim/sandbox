package main

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"

	"github.com/containerd/containerd/v2/pkg/namespaces"
	"golang.org/x/sys/unix"
)

const anchorTools = "/opt/sbx"

type reply map[string]any

func main() {
	args := os.Args[1:]
	if os.Geteuid() != 0 || len(args) == 0 {
		os.Exit(125)
	}
	ctx := namespaces.WithNamespace(context.Background(), "sbx")
	switch args[0] {
	case "init":
		if len(args) == 1 && os.Getpid() == 1 {
			reapChildren()
			return
		}
	case "gate":
		if len(args) == 2 && token.MatchString(args[1]) {
			os.Exit(runGate(ctx, args[1]))
		}
	case "attach":
		if len(args) == 2 && token.MatchString(args[1]) {
			os.Exit(attach(ctx, args[1]))
		}
	case "invoke":
		// Bound the whole invocation to 110s, short of Vminitd's 120s wait. A timeout doesn't
		// prove a mutation failed; without its exact reply, the outcome may remain unresolved.
		timer := time.AfterFunc(110*time.Second, func() { os.Exit(125) })
		defer timer.Stop()
		ctx, cancel := context.WithTimeout(ctx, 100*time.Second)
		defer cancel()
		if len(args) == 3 && invoke(ctx, args[1], args[2]) == nil {
			return
		}
	}
	os.Exit(125)
}

func reapChildren() {
	ch := make(chan os.Signal, 1)
	signal.Notify(ch, syscall.SIGTERM, syscall.SIGCHLD)
	for sig := range ch {
		if sig == syscall.SIGTERM {
			return
		}
		for {
			pid, err := syscall.Wait4(-1, nil, syscall.WNOHANG, nil)
			if err == syscall.EINTR {
				continue
			}
			if pid <= 0 {
				break
			}
		}
	}
}

func runGate(ctx context.Context, id string) int {
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	cmd, err := waitForPermit(ctx, tools+"/"+id)
	if err != nil || cmd.UID <= 0 || cmd.GID <= 0 || len(cmd.Args) == 0 {
		return 125
	}
	// Keep thread-local privilege restrictions in force through execve.
	runtime.LockOSThread()
	if unix.Prctl(unix.PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != nil || syscall.Setgroups(nil) != nil ||
		syscall.Setresgid(cmd.GID, cmd.GID, cmd.GID) != nil || syscall.Setresuid(cmd.UID, cmd.UID, cmd.UID) != nil ||
		os.Geteuid() != cmd.UID || os.Getegid() != cmd.GID || os.Chdir(workspace) != nil {
		return 125
	}
	os.Clearenv()
	for _, entry := range cmd.Env {
		if k, v, ok := strings.Cut(entry, "="); ok && os.Setenv(k, v) != nil {
			return 125
		}
	}
	file, err := exec.LookPath(cmd.Args[0])
	if err != nil {
		return 127
	}
	if syscall.Exec(file, cmd.Args, cmd.Env) != nil {
		return 126
	}
	return 0
}

func lock(ctx context.Context, path string, mode int) (*os.File, error) {
	file, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return nil, err
	}
	for {
		err = unix.Flock(int(file.Fd()), mode|unix.LOCK_NB)
		if err == nil {
			return file, nil
		}
		if err != unix.EWOULDBLOCK || pause(ctx) != nil {
			file.Close()
			return nil, err
		}
	}
}

func invoke(ctx context.Context, anchor, operation string) error {
	generation, ok := strings.CutPrefix(anchor, "sbx-r-")
	if !ok || !token.MatchString(generation) || !token.MatchString(operation) {
		return invalid
	}
	home := "/run/container/" + anchor + "/rootfs" + anchorTools
	info, err := os.Lstat(home)
	if err != nil || !info.IsDir() || info.Mode().Perm() != 0700 || info.Sys().(*syscall.Stat_t).Uid != 0 {
		return invalid
	}
	if self, err := os.Executable(); err != nil || self != home+"/sbx-guest" {
		return invalid
	}
	r, err := readOperation(home, operation, generation)
	if err != nil {
		return err
	}
	path := filepath.Join(home, operation)
	if r.Action == "ensure" && r.Create {
		defer os.Remove(path + ".tar")
	}
	result, err := dispatch(ctx, home, path, r)
	if err != nil {
		// SDK and syscall errors can include user-controlled paths and values.
		message := "workspace " + r.Action + " failed; verify the running workspace before retrying"
		for _, cause := range []error{invalid, conflict, badImage, unsafeMount, context.DeadlineExceeded} {
			if errors.Is(err, cause) {
				message = cause.Error()
				break
			}
		}
		result = reply{"state": "error", "error": message}
	}
	return writeJSON(path+".reply", result)
}
