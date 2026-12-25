package main

import (
	"crypto/rand"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"time"

	"network/link"

	"github.com/sirupsen/logrus"
	"golang.org/x/sys/unix"
	"gvisor.dev/gvisor/pkg/log"
)

// /dev is volatile and executable in the VM. Open the binary, unlink it
// before execution, then exec the open descriptor.
const bootstrap = `
umask 077
dir=$(mktemp -d /dev/sbx-network.XXXXXXXXXX)
trap 'rm -f "$dir/guest"; rmdir "$dir"' EXIT
head -c "$1" > "$dir/guest"
chmod 700 "$dir/guest"
exec 3< "$dir/guest"
rm "$dir/guest"
rmdir "$dir"
trap - EXIT
printf +
shift
exec /proc/self/fd/3 "$@"
`

func main() {
	// Packet diagnostics can contain untrusted guest data.
	logrus.SetOutput(io.Discard)
	log.SetTarget(&log.MultiEmitter{})
	if err := run(os.Args[1:], os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "sbx-network:", err)
		os.Exit(1)
	}
}

func readStartupPolicy(args []string, input io.Reader) (*egressPolicy, error) {
	hasPolicy := len(args) == 3 && args[2] == "--policy"
	if (len(args) != 2 && !hasPolicy) || !filepath.IsAbs(args[0]) ||
		!regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]*$`).MatchString(args[1]) {
		return nil, errors.New("usage: sbx-network /absolute/path/to/container ID [--policy]")
	}
	if !hasPolicy {
		return nil, nil
	}
	policy, err := readPolicy(input)
	if err != nil {
		return nil, fmt.Errorf("invalid egress policy on stdin: %w", err)
	}
	return policy, nil
}

func run(args []string, ready io.Writer) error {
	policy, err := readStartupPolicy(args, os.Stdin)
	if err != nil {
		return err
	}
	executable, err := os.Executable()
	if err != nil {
		return err
	}
	executable, err = filepath.EvalSymlinks(executable)
	if err != nil {
		return err
	}
	guest, err := os.ReadFile(filepath.Join(filepath.Dir(executable), "sbx-network-guest"))
	if err != nil {
		return err
	}
	pair, err := unix.Socketpair(unix.AF_UNIX, unix.SOCK_STREAM, 0)
	if err != nil {
		return err
	}
	host := os.NewFile(uintptr(pair[0]), "host")
	child := os.NewFile(uintptr(pair[1]), "guest")
	conn, err := net.FileConn(host)
	host.Close()
	if err != nil {
		child.Close()
		return err
	}
	defer conn.Close()
	cmd, hasReverse := guestCommand(args, len(guest), policy)
	cmd.Stdin, cmd.Stdout = child, child
	err = cmd.Start()
	child.Close()
	if err != nil {
		return err
	}
	defer func() {
		cmd.Process.Kill()
		cmd.Wait()
	}()
	if err := conn.SetDeadline(time.Now().Add(30 * time.Second)); err != nil {
		return err
	}
	if err := startGuest(conn, guest, hasReverse); err != nil {
		return fmt.Errorf("cannot start guest TAP: %w", err)
	}
	if err := conn.SetDeadline(time.Time{}); err != nil {
		return err
	}
	return serveGateway(conn, ready, policy)
}

func guestCommand(args []string, size int, policy *egressPolicy) (*exec.Cmd, bool) {
	cmd := exec.Command(args[0], "exec", "-i", "--user", "0:0", "--workdir", "/", args[1],
		"/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "/bin/sh", "-ceu", bootstrap, "sh", strconv.Itoa(size))
	hasReverse := policy != nil && len(policy.reverse) > 0
	if hasReverse {
		cmd.Args = append(cmd.Args, "--reverse")
	}
	return cmd, hasReverse
}

func startGuest(conn net.Conn, guest []byte, hasReverse bool) error {
	if _, err := conn.Write(guest); err != nil {
		return err
	}
	// Wait for head to exit: a buffered reader could consume part of the challenge.
	var copied [1]byte
	if _, err := io.ReadFull(conn, copied[:]); err != nil {
		return err
	}
	if copied[0] != '+' {
		return errors.New("unexpected bootstrap output")
	}
	var challenge, reply link.Challenge
	rand.Read(challenge[:])
	if _, err := conn.Write(challenge[:]); err != nil {
		return err
	}
	// Older guest helpers echo the challenge without installing host.sbx.
	if hasReverse {
		var status [len(link.HostsReady)]byte
		if _, err := io.ReadFull(conn, status[:]); err != nil || string(status[:]) != link.HostsReady {
			return errors.New("guest did not confirm host.sbx setup")
		}
	}
	if _, err := io.ReadFull(conn, reply[:]); err != nil {
		return err
	}
	if challenge != reply {
		return errors.New("invalid guest acknowledgement")
	}
	return nil
}
