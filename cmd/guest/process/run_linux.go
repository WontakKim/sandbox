package process

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"syscall"
	"time"

	specs "github.com/opencontainers/runtime-spec/specs-go"
	"golang.org/x/sys/unix"

	"sbx/proto"
	"sbx/proto/guest"
)

type terminal struct {
	in, out, err *os.File
	pty, eof     bool
}

type master struct{ *os.File }

func (m master) Read(b []byte) (int, error) {
	n, err := m.File.Read(b)
	if errors.Is(err, unix.EIO) {
		err = io.EOF
	}
	return n, err
}

func (t *terminal) close() {
	if t.in != nil {
		t.in.Close()
	}
	if t.out != nil && t.out != t.in {
		t.out.Close()
	}
	if t.err != nil {
		t.err.Close()
	}
}

func (t *terminal) pipes(cmd *exec.Cmd) (func(), error) {
	input, writer, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	t.in = writer
	stdout, output, err := os.Pipe()
	if err != nil {
		input.Close()
		return nil, err
	}
	t.out = stdout
	stderr, diag, err := os.Pipe()
	if err != nil {
		input.Close()
		output.Close()
		return nil, err
	}
	t.err = stderr
	cmd.Stdin = input
	cmd.Stdout = output
	cmd.Stderr = diag
	return func() { input.Close(); output.Close(); diag.Close() }, nil
}

func (t *terminal) console(l *net.UnixListener) error {
	deadline := time.Now().Add(5 * time.Second)
	if err := l.SetDeadline(deadline); err != nil {
		return err
	}
	conn, err := l.AcceptUnix()
	if err != nil {
		return err
	}
	defer conn.Close()
	if err := conn.SetReadDeadline(deadline); err != nil {
		return err
	}
	control := make([]byte, unix.CmsgSpace(4))
	_, n, _, _, err := conn.ReadMsgUnix(make([]byte, 4096), control)
	if err != nil {
		return err
	}
	messages, err := unix.ParseSocketControlMessage(control[:n])
	if err != nil || len(messages) != 1 {
		return errors.New("expected runc console descriptor")
	}
	fds, err := unix.ParseUnixRights(&messages[0])
	if err != nil || len(fds) != 1 {
		return errors.New("invalid runc console descriptor")
	}
	fd := fds[0]
	unix.CloseOnExec(fd)
	if err := unix.SetNonblock(fd, true); err != nil {
		unix.Close(fd)
		return err
	}
	t.pty = true
	t.in = os.NewFile(uintptr(fd), "pty")
	t.out = t.in
	return nil
}

func (t *terminal) input(p *os.Process, i *rpc.Input) error {
	var err error
	switch v := i.Data.(type) {
	case *rpc.Input_Eof:
		if t.eof {
			return nil
		}
		t.eof = true
		if t.pty {
			_, err = t.in.Write([]byte{4})
		} else {
			err = t.in.Close()
		}
	case *rpc.Input_Stdin:
		if t.eof {
			return errors.New("input after EOF")
		}
		_, err = t.in.Write(v.Stdin)
	case *rpc.Input_Signal:
		err = p.Signal(syscall.Signal(v.Signal))
	case *rpc.Input_Resize:
		if !t.pty {
			return errors.New("resize requires a terminal")
		}
		raw, e := t.out.SyscallConn()
		if e != nil {
			return e
		}
		if e = raw.Control(func(fd uintptr) {
			err = unix.IoctlSetWinsize(int(fd), unix.TIOCSWINSZ, &unix.Winsize{Row: uint16(v.Resize.Rows), Col: uint16(v.Resize.Columns)})
		}); e != nil {
			return e
		}
	}
	if errors.Is(err, os.ErrProcessDone) || errors.Is(err, unix.EPIPE) || errors.Is(err, unix.EIO) {
		return nil
	}
	return err
}

func Run(ctx context.Context, dir string, r *guest.Process, spec *specs.Process, s guest.Guest_ExecuteServer) (exit *rpc.Exit, err error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	tmp, err := os.MkdirTemp(dir, "exec-")
	if err != nil {
		return nil, err
	}
	defer func() { err = errors.Join(err, os.RemoveAll(tmp)) }()
	group := newGroup("/sys/fs/cgroup/sbx/"+r.ContainerId+"/"+r.ProcessId, "/proc")
	if err = os.Mkdir(group.dir, 0755); err != nil {
		return nil, err
	}
	started := false
	defer func() {
		if !started {
			err = errors.Join(err, group.clean())
		}
	}()
	// A killed runc can leave a detached child without a PID receipt. Let
	// startup finish, then apply any cancellation to the process cgroup.
	start, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
	defer cancel()
	pidFile := tmp + "/pid"
	cmd := exec.CommandContext(start, "/opt/runc", "exec", "--detach", "--pid-file", pidFile, "--cgroup", r.ProcessId, "--process", tmp+"/process.json")
	var t terminal
	defer t.close()
	var l *net.UnixListener
	var closePipes func()
	if size := r.Terminal; size != nil {
		spec.ConsoleSize = &specs.Box{Width: uint(size.Columns), Height: uint(size.Rows)}
		l, err = net.ListenUnix("unix", &net.UnixAddr{Name: tmp + "/console", Net: "unix"})
		if err != nil {
			return nil, err
		}
		defer l.Close()
		cmd.Args = append(cmd.Args, "--console-socket", tmp+"/console")
	} else {
		closePipes, err = t.pipes(cmd)
		if err != nil {
			return nil, err
		}
		defer closePipes()
	}
	cmd.Args = append(cmd.Args, r.ContainerId)
	data, err := json.Marshal(spec)
	if err != nil {
		return nil, err
	}
	if err = os.WriteFile(tmp+"/process.json", data, 0600); err != nil {
		return nil, err
	}
	if err = ctx.Err(); err != nil {
		return nil, err
	}
	if err = cmd.Run(); err != nil {
		return nil, fmt.Errorf("runc could not start the command: %w", err)
	}
	if closePipes != nil {
		closePipes()
	}
	data, err = os.ReadFile(pidFile)
	if err != nil {
		return nil, err
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(data)))
	if err != nil || pid <= 1 {
		return nil, errors.New("invalid process ID from runc")
	}
	p, err := os.FindProcess(pid)
	if err != nil {
		return nil, err
	}
	if l != nil {
		if err := t.console(l); err != nil {
			group.kill()
			p.Wait()
			return nil, err
		}
	}
	c := Command{
		Stdout: t.out,
		Kill:   group.kill,
		Clean:  group.clean,
		Input:  func(i *rpc.Input) error { return t.input(p, i) },
		Wait: func() (*rpc.Exit, error) {
			state, err := p.Wait()
			if err != nil {
				return nil, err
			}
			return Status(state.Sys().(syscall.WaitStatus)), nil
		},
	}
	if t.pty {
		c.Stdout = master{t.out}
	} else {
		c.Stderr = t.err
	}
	started = true
	return c.Stream(ctx, r.ProcessId, s)
}
