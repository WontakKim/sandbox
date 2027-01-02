//go:build vm_live

package cli_test

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/creack/pty"
	"golang.org/x/sys/unix"

	"sbx/proto/host"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func contains(t *testing.T, text string, parts ...string) {
	t.Helper()
	for _, part := range parts {
		if !strings.Contains(text, part) {
			t.Fatalf("missing %q in %q", part, text)
		}
	}
}

func write(t *testing.T, path, data string) {
	t.Helper()
	check(t, os.WriteFile(path, []byte(data), 0600))
}

func expectFile(t *testing.T, path, want string) {
	t.Helper()
	data, err := os.ReadFile(path)
	check(t, err)
	if string(data) != want {
		t.Fatalf("%s = %q, want %q", path, data, want)
	}
}

func absent(t *testing.T, paths ...string) {
	t.Helper()
	for _, path := range paths {
		if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("expected %s to be absent: %v", path, err)
		}
	}
}

func await(t *testing.T, what string, ready func() bool) {
	t.Helper()
	deadline := time.Now().Add(30 * time.Second)
	for !ready() {
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for %s", what)
		}
		time.Sleep(50 * time.Millisecond)
	}
}

type sandbox struct {
	t                  *testing.T
	bin, home, project string
}

func (s sandbox) command(name string, args ...string) *exec.Cmd {
	limit := 2 * time.Minute
	if args[0] == "build" {
		limit = 10 * time.Minute
	}
	ctx, cancel := context.WithTimeout(s.t.Context(), limit)
	s.t.Cleanup(cancel)
	cmd := exec.CommandContext(ctx, s.bin+"/"+name, args...)
	cmd.Dir = s.project
	cmd.Env = []string{"HOME=" + s.home, "TMPDIR=" + s.home, "PATH=/usr/bin:/bin:/usr/sbin:/sbin", "TERM=dumb", "SSH_AUTH_SOCK=" + s.home + "/agent.sock"}
	return cmd
}

func (s sandbox) pipe(input string, code int, args ...string) (string, string) {
	s.t.Helper()
	cmd := s.command("sbx", args...)
	var stdout, stderr bytes.Buffer
	cmd.Stdin, cmd.Stdout, cmd.Stderr = strings.NewReader(input), &stdout, &stderr
	err := cmd.Run()
	if cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != code || (err != nil && code == 0) {
		s.t.Fatalf("sbx %q: want exit %d, got %v; stdout %q stderr %q", args, code, err, stdout.String(), stderr.String())
	}
	return stdout.String(), stderr.String()
}

func (s sandbox) run(args ...string) string {
	s.t.Helper()
	out, _ := s.pipe("", 0, args...)
	return out
}

func (s sandbox) reject(message string, args ...string) {
	s.t.Helper()
	out, stderr := s.pipe("", 1, args...)
	contains(s.t, stderr, message)
	if out != "" || strings.Contains(stderr, "PRIVATE") {
		s.t.Fatalf("unexpected output after rejection: %q %q", out, stderr)
	}
}

type terminal struct {
	t       *testing.T
	cmd     *exec.Cmd
	master  *os.File
	pending string
}

func (s sandbox) start(args ...string) *terminal {
	s.t.Helper()
	cmd := s.command("sbx", args...)
	master, err := pty.StartWithSize(cmd, &pty.Winsize{Rows: 40, Cols: 160})
	check(s.t, err)
	s.t.Cleanup(func() {
		master.Close()
		if cmd.ProcessState == nil {
			cmd.Process.Kill()
			cmd.Wait()
		}
	})
	return &terminal{s.t, cmd, master, ""}
}

func (p *terminal) expect(marker string, details ...string) {
	p.t.Helper()
	var data [4096]byte
	deadline := time.Now().Add(90 * time.Second)
	for !strings.Contains(p.pending, marker) {
		n, err := unix.Poll([]unix.PollFd{{Fd: int32(p.master.Fd()), Events: unix.POLLIN}}, 1000)
		if err == unix.EINTR {
			continue
		}
		if err != nil || time.Now().After(deadline) {
			p.t.Fatalf("waiting for %q after %q: %v", marker, p.pending, err)
		}
		if n == 0 {
			continue
		}
		n, err = p.master.Read(data[:])
		if err != nil {
			p.t.Fatalf("waiting for %q after %q: %v", marker, p.pending, err)
		}
		p.pending += string(data[:n])
	}
	text, rest, _ := strings.Cut(p.pending, marker)
	contains(p.t, text, details...)
	p.pending = rest
}

func (p *terminal) send(line string) {
	p.t.Helper()
	_, err := p.master.WriteString(line + "\n")
	check(p.t, err)
}

func (p *terminal) approve(details ...string) {
	p.t.Helper()
	p.expect("[y/N]", details...)
	p.send("y")
}

func (p *terminal) finish(code int) {
	p.t.Helper()
	err := p.cmd.Wait()
	if p.cmd.ProcessState.ExitCode() != code {
		p.t.Fatalf("sbx %q: want exit %d, got %v", p.cmd.Args[1:], code, err)
	}
}

func (s sandbox) workspace(count int) *host.Workspace {
	s.t.Helper()
	var rows []*host.Workspace
	check(s.t, json.Unmarshal([]byte(s.run("ls", "--format", "json")), &rows))
	if len(rows) != 1 || rows[0].Path != s.project || rows[0].Status != "running" || int(rows[0].ProcessCount) != count || rows[0].Id == "" {
		s.t.Fatalf("expected one running workspace with %d processes: %v", count, rows)
	}
	return rows[0]
}

func (s sandbox) processes(id string) []*host.Process {
	s.t.Helper()
	var rows []*host.Process
	text := s.run("ps", id, "--format", "json")
	check(s.t, json.Unmarshal([]byte(text), &rows))
	seen := map[string]bool{}
	for _, p := range rows {
		if p.WorkspaceId != id || p.Status != "running" || p.Id == "" || seen[p.Id] || strings.Contains(text, "PRIVATE") {
			s.t.Fatalf("invalid process inventory: %q", text)
		}
		seen[p.Id] = true
	}
	return rows
}

// An inventory request itself can perform recovery. Observe natural shutdown
// first, including detached management Hosts, by this run's private binary.
func (s sandbox) stopped() {
	s.t.Helper()
	start := time.Now()
	await(s.t, "private Hosts to exit", func() bool {
		out, err := exec.CommandContext(s.t.Context(), "/usr/sbin/lsof", "-nP", "-t", s.bin+"/sbx-host").CombinedOutput()
		var exit *exec.ExitError
		if errors.As(err, &exit) && exit.ExitCode() == 1 && len(out) == 0 {
			return true
		}
		check(s.t, err)
		return false
	})
	s.t.Logf("time to observe shutdown: %v", time.Since(start))
	for _, dir := range []string{"runtime", "state/workspaces", "state/operations", "cache/staging"} {
		entries, err := os.ReadDir(filepath.Join(s.home, ".sbx", dir))
		if !errors.Is(err, os.ErrNotExist) {
			check(s.t, err)
		}
		if len(entries) > 0 {
			s.t.Fatalf("residual %s: %v", dir, entries)
		}
	}
}
