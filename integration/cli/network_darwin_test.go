//go:build vm_live

package cli_test

import (
	"bytes"
	"crypto/rand"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os/exec"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"sbx/cmd/host/state"
)

func endpoint(t *testing.T) (port, token string, accepts *atomic.Int32) {
	token = rand.Text()
	accepts = new(atomic.Int32)
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { io.WriteString(w, token) }))
	server.Config.ConnState = func(_ net.Conn, state http.ConnState) {
		if state == http.StateNew {
			accepts.Add(1)
		}
	}
	server.Start()
	t.Cleanup(server.Close)
	return strconv.Itoa(server.Listener.Addr().(*net.TCPAddr).Port), token, accepts
}

func freePort(t *testing.T) string {
	l, err := net.Listen("tcp4", "127.0.0.1:0")
	check(t, err)
	port := l.Addr().(*net.TCPAddr).Port
	check(t, l.Close())
	return strconv.Itoa(port)
}

func released(t *testing.T, port string) {
	t.Helper()
	await(t, "release of Mac port "+port, func() bool {
		l, err := net.Listen("tcp4", "127.0.0.1:"+port)
		if errors.Is(err, syscall.EADDRINUSE) {
			return false
		}
		check(t, err)
		check(t, l.Close())
		return true
	})
}

func (s sandbox) forward(address, port string) {
	t := s.t
	token := rand.Text()
	service := s.start("exec", "--", "./probe", "serve", address, port, token)
	service.expect("listening")
	s.listeners(port)
	conn, err := net.DialTimeout("tcp4", "127.0.0.1:"+port, 3*time.Second)
	check(t, err)
	defer conn.Close()
	check(t, conn.SetDeadline(time.Now().Add(10*time.Second)))
	greeting := make([]byte, len(token))
	_, err = io.ReadFull(conn, greeting)
	check(t, err)
	if string(greeting) != token {
		t.Fatal("wrong forwarded peer")
	}
	payload := make([]byte, 128<<10)
	_, err = rand.Read(payload)
	check(t, err)
	_, err = conn.Write(payload)
	check(t, err)
	check(t, conn.(*net.TCPConn).CloseWrite())
	reply, err := io.ReadAll(io.LimitReader(conn, int64(len(payload)+1)))
	check(t, err)
	slices.Reverse(payload)
	if !bytes.Equal(reply, payload) {
		t.Fatal("lost binary reply after half-close")
	}
	service.finish(0)
	released(t, port)
}

// Scope lsof to the active private owner. The forwarded listener is a
// positive control that the socket observation actually sees this process.
func (s sandbox) listeners(port string) {
	t := s.t
	store, err := state.Open(s.home)
	check(t, err)
	rows, err := store.Records(t.Context())
	check(t, err)
	if len(rows) != 1 || rows[0].Workspace.Path != s.project {
		t.Fatal("missing private owner")
	}
	check(t, store.Verify(rows[0]))
	await(t, "loopback listener", func() bool {
		cmd := exec.CommandContext(t.Context(), "/usr/sbin/lsof", "-nP", "-a", "-p", strconv.Itoa(rows[0].Host.PID), "-i", "-Fn")
		out, err := cmd.CombinedOutput()
		if len(out) == 0 && cmd.ProcessState != nil && cmd.ProcessState.ExitCode() == 1 {
			return false
		}
		check(t, err)
		if !slices.Contains(strings.Split(string(out), "\n"), "n127.0.0.1:"+port) || strings.Contains(string(out), ":53\n") {
			t.Fatalf("unexpected private Host bindings: %s", out)
		}
		return true
	})
}

func (s sandbox) network() {
	t := s.t
	approved, token, hits := endpoint(t)
	denied, _, blocked := endpoint(t)
	forward := freePort(t)
	peer := s.start("exec", "-f", forward, "-r", approved, "--", "bash", "-ec", `echo connected; read -r`)
	peer.approve("127.0.0.1:"+forward, "host.sbx:"+approved)
	peer.expect("connected")
	w := s.workspace(1)
	if len(w.Reverse) != 1 || len(w.Forward) != 1 || strconv.Itoa(int(w.Reverse[0])) != approved || strconv.Itoa(int(w.Forward[0])) != forward {
		t.Fatalf("wrong published ports: %v", w)
	}
	local := s.start("exec", "--", "./probe", "serve", "127.0.0.1", denied, "guest")
	local.expect("listening")
	s.run("exec", "-i", "--", "bash", "-ec", `read -r -N5 greeting </dev/tcp/127.0.0.1/"$1"; test "$greeting" = guest`, "probe", denied)
	local.finish(0)
	s.run("exec", "--", "./probe", "dns", "deny")
	s.reject("differ", "exec", "--no-config", "--", "echo", "PRIVATE")
	s.run("exec", "-r", approved, "--", "true")
	s.run("exec", "-f", forward, "--", "true")
	released(t, forward)
	for _, address := range []string{"127.0.0.1", "0.0.0.0"} {
		s.forward(address, forward)
	}
	config := s.project + "/.sbx/config.yaml"
	write(t, config, "network: {forward: []}\n")
	s.reject("differ", "exec", "--", "echo", "PRIVATE")
	write(t, config, "network: {reverse: ["+denied+"]}\n")
	s.reject("approval requires", "exec", "--", "touch", "denied")
	changed := s.start("exec", "--", "touch", "denied")
	changed.approve("host.sbx:" + denied)
	changed.expect("differ")
	changed.finish(1)
	absent(t, s.project+"/denied")
	write(t, config, "network: {default: deny}\n")
	s.run("exec", "--", "bash", "-ec", `
getent ahostsv4 host.sbx | grep -q '^192[.]168[.]127[.]1 '
fetch(){ curl -q -4 --noproxy '*' --max-time 3 -fsS "$@"; }
[[ $(fetch http://host.sbx:"$1"/) == "$2" ]]
for address in host.sbx:"$3" 192.168.127.1:"$3" 127.0.0.1:"$1"; do
    status=0
    connections=$(fetch -o /dev/null -w '%{num_connects}' http://"$address"/) || status=$?
    [[ $connections == 0 && ( $status == 7 || $status == 28 ) ]]
done`, "probe", approved, token, denied)
	if hits.Load() == 0 || blocked.Load() != 0 {
		t.Fatal("unexpected reverse access")
	}
	peer.send("exit")
	peer.finish(0)
	s.stopped()
	write(t, config, "network: {default: deny, rules: [{allow: 192.168.127.1}], reverse: ["+denied+"]}\n")
	// Override the configured reverse direction, and leave the service
	// listening until the last CLI disappears.
	last := s.start("exec", "-f", forward, "-r", approved, "--", "./probe", "serve", "127.0.0.1", forward, "final")
	last.approve("192.168.127.1")
	last.expect("listening")
	if !slices.Equal(s.workspace(1).Reverse, w.Reverse) {
		t.Fatal("CLI reverse override did not replace project ports")
	}
	s.listeners(forward)
	s.run("exec", "-r", approved, "--", "./probe", "dns", "allow")
	check(t, last.cmd.Process.Kill())
	last.finish(-1)
	s.stopped()
	released(t, forward)
}
