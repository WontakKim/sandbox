package workspace

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/rsa"
	"encoding/binary"
	"errors"
	"io"
	"net"
	"os"
	"path/filepath"
	"sync"
	"syscall"
	"testing"
	"time"

	"golang.org/x/crypto/ssh"
	"golang.org/x/crypto/ssh/agent"
	"golang.org/x/sys/unix"

	"sbx/cmd/host/config"
)

func checkAgentTest(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func agentDirectory(t *testing.T) string {
	t.Helper()
	// Keep both test sockets within Darwin's Unix address limit.
	dir, err := os.MkdirTemp("/tmp", "agent")
	checkAgentTest(t, err)
	t.Cleanup(func() { os.RemoveAll(dir) })
	root, err := filepath.EvalSymlinks(dir)
	checkAgentTest(t, err)
	return root
}

func agentListener(t *testing.T, path string) *net.UnixListener {
	t.Helper()
	listener, err := net.ListenUnix("unix", &net.UnixAddr{Name: path, Net: "unix"})
	checkAgentTest(t, err)
	t.Cleanup(func() { listener.Close() })
	return listener
}

func TestAgentRequiresOptIn(t *testing.T) {
	listener := agentListener(t, agentDirectory(t)+"/guest")
	if _, err := startAgent(t.Context(), listener, &config.Access{}); err == nil {
		t.Fatal("started without an approved socket")
	}
	if conn, err := net.Dial("unix", listener.Addr().String()); err == nil {
		conn.Close()
		t.Fatal("listener still open after refusal")
	}
}

type agentFixture struct {
	guest, host *net.UnixListener
	access      *config.Access
}

func newAgentFixture(t *testing.T) agentFixture {
	t.Helper()
	root := agentDirectory(t)
	host := agentListener(t, root+"/host")
	p := config.Project{Home: root + "/home", Path: root + "/project", WorkspaceID: "fixture"}
	checkAgentTest(t, os.Mkdir(p.Home, 0700))
	checkAgentTest(t, os.MkdirAll(p.Path+"/.sbx", 0700))
	checkAgentTest(t, os.WriteFile(p.Path+"/.sbx/config.yaml", []byte("ssh: {forward_agent: true}"), 0600))
	var st unix.Stat_t
	checkAgentTest(t, unix.Stat(p.Path, &st))
	p.Identity = config.Identity{Device: st.Dev, Inode: st.Ino}
	approve := func(config.Review) (config.Decision, error) { return config.Approve, nil }
	plan, err := p.Resolve(config.Options{}, approve)
	checkAgentTest(t, err)
	access, err := plan.Authorize(config.Image{Command: "bash"}, host.Addr().String(), approve)
	checkAgentTest(t, err)
	return agentFixture{agentListener(t, root+"/guest"), host, access}
}

func (f agentFixture) connect(t *testing.T) net.Conn {
	t.Helper()
	conn, err := net.DialTimeout("unix", f.guest.Addr().String(), time.Second)
	checkAgentTest(t, err)
	t.Cleanup(func() { conn.Close() })
	checkAgentTest(t, conn.SetDeadline(time.Now().Add(3*time.Second)))
	return conn
}

func (f agentFixture) serve(t *testing.T, keys agent.Agent) {
	t.Helper()
	f.serveConnections(t, func() agent.Agent { return keys })
}

func (f agentFixture) serveConnections(t *testing.T, newAgent func() agent.Agent) {
	t.Helper()
	done := make(chan struct{})
	go func() {
		defer close(done)
		var workers sync.WaitGroup
		defer workers.Wait()
		for {
			c, err := f.host.Accept()
			if err != nil {
				return
			}
			workers.Go(func() {
				defer c.Close()
				agent.ServeAgent(newAgent(), c)
			})
		}
	}()
	t.Cleanup(func() { f.host.Close(); <-done })
	proxy, err := startAgent(t.Context(), f.guest, f.access)
	checkAgentTest(t, err)
	t.Cleanup(proxy.Close)
}

func TestAgentRejectsReplacementBeforeDial(t *testing.T) {
	f := newAgentFixture(t)
	f.serve(t, agent.NewKeyring())
	client := agent.NewClient(f.connect(t))
	_, err := client.List()
	checkAgentTest(t, err)
	path := f.access.Agent.Path
	checkAgentTest(t, os.Rename(path, path+".old"))
	replacement := agentListener(t, path)
	if _, err := agent.NewClient(f.connect(t)).List(); err == nil {
		t.Fatal("listed keys after socket replacement")
	}
	checkAgentTest(t, replacement.SetDeadline(time.Now().Add(50*time.Millisecond)))
	if c, err := replacement.Accept(); err == nil {
		c.Close()
		t.Fatal("connected to the replacement socket")
	} else if !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatal(err)
	}
}

func TestAgentRejectsReplacementDuringDial(t *testing.T) {
	f := newAgentFixture(t)
	path := f.access.Agent.Path
	replacement := agentListener(t, path+".other")
	dialer := net.Dialer{Control: func(_, _ string, _ syscall.RawConn) error {
		return os.Rename(path+".other", path)
	}}
	if c, err := dialAgent(t.Context(), f.access, &dialer); err == nil {
		c.Close()
		t.Fatal("accepted a different socket after dial")
	}
	checkAgentTest(t, replacement.SetDeadline(time.Now().Add(time.Second)))
	c, err := replacement.Accept()
	checkAgentTest(t, err)
	defer c.Close()
	checkAgentTest(t, c.SetReadDeadline(time.Now().Add(time.Second)))
	if _, err := c.Read(make([]byte, 1)); err != io.EOF {
		t.Fatal("replacement received data or remained open", err)
	}
}

func TestAgentSigning(t *testing.T) {
	f := newAgentFixture(t)
	keys := agent.NewKeyring()
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	checkAgentTest(t, err)
	edKey, err := ssh.NewPublicKey(pub)
	checkAgentTest(t, err)
	rsaPrivate, err := rsa.GenerateKey(rand.Reader, 2048)
	checkAgentTest(t, err)
	rsaKey, err := ssh.NewPublicKey(&rsaPrivate.PublicKey)
	checkAgentTest(t, err)
	checkAgentTest(t, keys.Add(agent.AddedKey{PrivateKey: priv}))
	checkAgentTest(t, keys.Add(agent.AddedKey{PrivateKey: rsaPrivate}))
	f.serve(t, keys)
	client := agent.NewClient(f.connect(t))
	data := []byte("synthetic\x00challenge")
	checkAgentTest(t, keys.Lock(nil))
	if _, err := client.Sign(edKey, data); err == nil {
		t.Fatal("agent refusal did not prevent signing")
	}
	checkAgentTest(t, keys.Unlock(nil))
	for _, test := range []struct {
		key    ssh.PublicKey
		flags  agent.SignatureFlags
		format string
	}{
		{edKey, 0, ssh.KeyAlgoED25519},
		{rsaKey, agent.SignatureFlagRsaSha256, ssh.KeyAlgoRSASHA256},
		{rsaKey, agent.SignatureFlagRsaSha512, ssh.KeyAlgoRSASHA512},
	} {
		t.Run(test.format, func(t *testing.T) {
			sig, err := client.SignWithFlags(test.key, data, test.flags)
			checkAgentTest(t, err)
			if sig.Format != test.format {
				t.Fatalf("wrong signature format: %s", sig.Format)
			}
			checkAgentTest(t, test.key.Verify(data, sig))
		})
	}
}

func agentBinding(t *testing.T, forwarding byte) []byte {
	t.Helper()
	_, private, err := ed25519.GenerateKey(rand.Reader)
	checkAgentTest(t, err)
	signer, err := ssh.NewSignerFromKey(private)
	checkAgentTest(t, err)
	session := make([]byte, 32)
	_, err = rand.Read(session)
	checkAgentTest(t, err)
	sig, err := signer.Sign(rand.Reader, session)
	checkAgentTest(t, err)
	return ssh.Marshal(struct {
		HostKey, Session, Signature []byte
		Forwarding                  byte
	}{signer.PublicKey().Marshal(), session, ssh.Marshal(sig), forwarding})
}

type bindingAgent struct {
	agent.ExtendedAgent
	binding []byte
	isBound bool
}

func (a *bindingAgent) List() ([]*agent.Key, error) {
	if !a.isBound {
		return nil, nil
	}
	return a.ExtendedAgent.List()
}

func (a *bindingAgent) Extension(name string, body []byte) ([]byte, error) {
	if name != "session-bind@openssh.com" || !bytes.Equal(body, a.binding) {
		return nil, errors.New("unexpected binding")
	}
	a.isBound = true
	return []byte{6}, nil
}

func TestAgentSessionBinding(t *testing.T) {
	for _, forwarding := range []byte{0, 1} {
		f := newAgentFixture(t)
		binding := agentBinding(t, forwarding)
		keys := agent.NewKeyring().(agent.ExtendedAgent)
		_, priv, err := ed25519.GenerateKey(rand.Reader)
		checkAgentTest(t, err)
		checkAgentTest(t, keys.Add(agent.AddedKey{PrivateKey: priv}))
		f.serveConnections(t, func() agent.Agent {
			return &bindingAgent{ExtendedAgent: keys, binding: binding}
		})
		client := agent.NewClient(f.connect(t))
		if _, err := client.Extension("session-bind@openssh.com", agentBinding(t, forwarding)); err == nil || errors.Is(err, agent.ErrExtensionUnsupported) {
			t.Fatal("did not preserve agent refusal of a valid binding")
		}
		reply, err := client.Extension("session-bind@openssh.com", binding)
		checkAgentTest(t, err)
		if !bytes.Equal(reply, []byte{6}) {
			t.Fatal("lost binding confirmation")
		}
		list, err := client.List()
		checkAgentTest(t, err)
		if len(list) != 1 {
			t.Fatal("agent did not receive the expected binding")
		}
		other, err := agent.NewClient(f.connect(t)).List()
		checkAgentTest(t, err)
		if len(other) != 0 {
			t.Fatal("another client inherited the session binding")
		}
	}
}

func (f agentFixture) firstRequest(t *testing.T) net.Conn {
	t.Helper()
	limit := time.Now().Add(3 * time.Second)
	checkAgentTest(t, f.host.SetDeadline(limit))
	for {
		c, err := f.host.Accept()
		checkAgentTest(t, err)
		t.Cleanup(func() { c.Close() })
		checkAgentTest(t, c.SetDeadline(limit))
		var header [5]byte
		if _, err := io.ReadFull(c, header[:]); err == io.EOF {
			continue // The approval check probes liveness without sending a request.
		} else if err != nil {
			t.Fatal(err)
		}
		if header != [5]byte{0, 0, 0, 1, 11} {
			t.Fatal("Host received a request other than the expected identity list")
		}
		return c
	}
}

func TestAgentConnectionLimit(t *testing.T) {
	f := newAgentFixture(t)
	f.serve(t, agent.NewKeyring())
	for range maxAgentConnections {
		_, err := agent.NewClient(f.connect(t)).List()
		checkAgentTest(t, err)
	}
	conn := f.connect(t)
	if _, err := conn.Read(make([]byte, 1)); err != io.EOF {
		t.Fatal("did not promptly reject the excess connection", err)
	}
}

func TestAgentFrameLimits(t *testing.T) {
	f := newAgentFixture(t)
	f.serve(t, agent.NewKeyring())
	for _, frame := range [][]byte{{0, 0, 0, 0}, binary.BigEndian.AppendUint32(nil, maxAgentMessage+1), {0, 0, 0, 2, 11}} {
		conn := f.connect(t)
		_, err := conn.Write(frame)
		checkAgentTest(t, err)
		if len(frame) > 4 {
			checkAgentTest(t, conn.(*net.UnixConn).CloseWrite())
		}
		if _, err := conn.Read(make([]byte, 1)); err != io.EOF {
			t.Fatal("invalid frame did not close the client", err)
		}
	}
	_, err := agent.NewClient(f.connect(t)).List()
	checkAgentTest(t, err)
}

func TestAgentLostOrInvalidReply(t *testing.T) {
	for name, reply := range map[string][]byte{
		"lost":      nil,
		"truncated": {0, 0, 0, 5, 12},
		"empty":     {0, 0, 0, 0},
		"oversized": binary.BigEndian.AppendUint32(nil, maxAgentMessage+1),
	} {
		t.Run(name, func(t *testing.T) {
			f := newAgentFixture(t)
			proxy, err := startAgent(t.Context(), f.guest, f.access)
			checkAgentTest(t, err)
			t.Cleanup(proxy.Close)
			conn := f.connect(t)
			_, err = conn.Write([]byte{0, 0, 0, 1, 11})
			checkAgentTest(t, err)
			host := f.firstRequest(t)
			if len(reply) > 0 {
				_, err = host.Write(reply)
				checkAgentTest(t, err)
			}
			if name == "lost" || name == "truncated" {
				checkAgentTest(t, host.Close())
			}
			// A lost or unframed reply cannot safely be paired with a subsequent request.
			data, err := io.ReadAll(io.LimitReader(conn, 6))
			checkAgentTest(t, err)
			if len(data) > 0 && !bytes.Equal(data, []byte{0, 0, 0, 1, 5}) {
				t.Fatal("unexpected bytes after agent loss")
			}
		})
	}
}

func TestAgentDrain(t *testing.T) {
	for _, stop := range []string{"cancel", "close", "listener loss"} {
		t.Run(stop, func(t *testing.T) {
			f := newAgentFixture(t)
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			proxy, err := startAgent(ctx, f.guest, f.access)
			checkAgentTest(t, err)
			t.Cleanup(proxy.Close)
			blocked := f.connect(t)
			_, err = blocked.Write([]byte{0, 0, 0, 1, 11})
			checkAgentTest(t, err)
			waiting := f.firstRequest(t)
			// A blocked Host agent must not stall a second client.
			idle := f.connect(t)
			_, err = idle.Write([]byte{0, 0, 0, 1, 11})
			checkAgentTest(t, err)
			responded := f.firstRequest(t)
			_, err = responded.Write([]byte{0, 0, 0, 5, 12, 0, 0, 0, 0})
			checkAgentTest(t, err)
			_, err = io.ReadFull(idle, make([]byte, 9))
			checkAgentTest(t, err)
			switch stop {
			case "cancel":
				cancel()
			case "close":
				go proxy.Close()
			case "listener loss":
				checkAgentTest(t, f.guest.Close())
			}
			select {
			case <-proxy.done:
			case <-time.After(time.Second):
				t.Fatal("did not drain active proxy connections")
			}
			for _, conn := range []net.Conn{blocked, waiting, idle, responded} {
				if _, err := conn.Read(make([]byte, 1)); err != io.EOF {
					t.Error("connection not closed cleanly", err)
				}
			}
			if conn, err := net.Dial("unix", f.guest.Addr().String()); err == nil {
				conn.Close()
				t.Fatal("listener still accepting after shutdown")
			}
		})
	}
}

func TestAgentRejectsUnauthorizedRequests(t *testing.T) {
	f := newAgentFixture(t)
	proxy, err := startAgent(t.Context(), f.guest, f.access)
	checkAgentTest(t, err)
	t.Cleanup(proxy.Close)
	conn := f.connect(t)
	pub, _, err := ed25519.GenerateKey(rand.Reader)
	checkAgentTest(t, err)
	key, err := ssh.NewPublicKey(pub)
	checkAgentTest(t, err)
	sign := func(blob []byte, flags uint32) []byte {
		return ssh.Marshal(struct {
			Key   []byte `sshtype:"13"`
			Data  []byte
			Flags uint32
		}{blob, []byte("fixture"), flags})
	}
	bind := func(body []byte) []byte {
		return ssh.Marshal(struct {
			Name string `sshtype:"27"`
			Body []byte `ssh:"rest"`
		}{"session-bind@openssh.com", body})
	}
	invalid := agentBinding(t, 0)
	invalid[len(invalid)-2] ^= 1
	rsaPrivate, err := rsa.GenerateKey(rand.Reader, 2048)
	checkAgentTest(t, err)
	rsaKey, err := ssh.NewPublicKey(&rsaPrivate.PublicKey)
	checkAgentTest(t, err)
	// Follow the denied requests with a list sentinel, so forwarding even a
	// request the real agent would refuse is observable on the Host socket.
	denied := [][]byte{
		{19}, {22, 0, 0, 0, 0}, {17}, {20}, {255}, {11, 0}, {13},
		ssh.Marshal(struct {
			Name string `sshtype:"27"`
		}{"unsupported@example.invalid"}),
		sign([]byte("invalid"), 0), append(sign(key.Marshal(), 0), 1),
		sign(key.Marshal(), 1), sign(key.Marshal(), 2), sign(key.Marshal(), 6), sign(key.Marshal(), 8),
		sign(rsaKey.Marshal(), 1), sign(rsaKey.Marshal(), 6), sign(rsaKey.Marshal(), 8),
		bind(nil), bind(agentBinding(t, 2)), bind(invalid), bind(append(agentBinding(t, 0), 0)),
	}
	for _, request := range denied {
		_, err := conn.Write(append(binary.BigEndian.AppendUint32(nil, uint32(len(request))), request...))
		checkAgentTest(t, err)
	}
	_, err = conn.Write([]byte{0, 0, 0, 1, 11})
	checkAgentTest(t, err)
	host := f.firstRequest(t)
	_, err = host.Write([]byte{0, 0, 0, 5, 12, 0, 0, 0, 0})
	checkAgentTest(t, err)
	for i := range denied {
		var reply [5]byte
		_, err := io.ReadFull(conn, reply[:])
		checkAgentTest(t, err)
		if reply != [5]byte{0, 0, 0, 1, 5} {
			t.Fatalf("request %d did not receive SSH_AGENT_FAILURE", i)
		}
	}
	var reply [9]byte
	_, err = io.ReadFull(conn, reply[:])
	checkAgentTest(t, err)
	if reply != [9]byte{0, 0, 0, 5, 12, 0, 0, 0, 0} {
		t.Fatal("lost the valid list request")
	}
}

func TestAgentListsAvailableKeys(t *testing.T) {
	f := newAgentFixture(t)
	keys := agent.NewKeyring()
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	checkAgentTest(t, err)
	key, err := ssh.NewPublicKey(pub)
	checkAgentTest(t, err)
	checkAgentTest(t, keys.Add(agent.AddedKey{PrivateKey: priv, Comment: "fixture"}))
	f.serve(t, keys)
	client := agent.NewClient(f.connect(t))
	list, err := client.List()
	checkAgentTest(t, err)
	if len(list) != 1 || !bytes.Equal(list[0].Blob, key.Marshal()) || list[0].Comment != "fixture" {
		t.Fatal("did not return the approved agent's public identity")
	}
	checkAgentTest(t, keys.RemoveAll())
	list, err = client.List()
	checkAgentTest(t, err)
	if len(list) != 0 {
		t.Fatal("continued to expose an unavailable key")
	}
}
