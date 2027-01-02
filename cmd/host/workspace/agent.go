package workspace

import (
	"context"
	"encoding/binary"
	"errors"
	"io"
	"net"
	"sync"
	"time"

	"golang.org/x/crypto/ssh"
	"golang.org/x/crypto/ssh/agent"

	"sbx/cmd/host/config"
)

const maxAgentConnections = 16

type agentProxy struct {
	cancel context.CancelFunc
	done   chan struct{}
}

// startAgent takes ownership of the dedicated listener even on failure. The
// caller keeps the approved access immutable for the Container's lifetime.
func startAgent(ctx context.Context, listener net.Listener, access *config.Access) (*agentProxy, error) {
	if listener == nil {
		return nil, errors.New("missing SSH agent listener")
	}
	if access == nil || access.CheckAgent() != nil || ctx.Err() != nil {
		listener.Close()
		return nil, errors.New("cannot start SSH agent forwarding without active approval")
	}
	ctx, cancel := context.WithCancel(ctx)
	proxy := &agentProxy{cancel: cancel, done: make(chan struct{})}
	go func() {
		defer close(proxy.done)
		var workers sync.WaitGroup
		defer workers.Wait()
		defer cancel()
		workers.Go(func() {
			<-ctx.Done()
			listener.Close()
		})
		active := make(chan struct{}, maxAgentConnections)
		for {
			peer, err := listener.Accept()
			if err != nil {
				return
			}
			select {
			case active <- struct{}{}:
				workers.Go(func() {
					defer func() { <-active }()
					serveAgent(ctx, peer, access)
				})
			default:
				peer.Close()
			}
		}
	}()
	return proxy, nil
}

func (p *agentProxy) Close() {
	p.cancel()
	<-p.done
}

func dialAgent(ctx context.Context, access *config.Access, dialer *net.Dialer) (net.Conn, error) {
	if err := access.CheckAgent(); err != nil {
		return nil, err
	}
	conn, err := dialer.DialContext(ctx, "unix", access.Agent.Path)
	if err != nil {
		return nil, err
	}
	if err := access.CheckAgent(); err != nil {
		conn.Close()
		return nil, err
	}
	return conn, nil
}

func serveAgent(ctx context.Context, peer net.Conn, access *config.Access) {
	host, err := dialAgent(ctx, access, &net.Dialer{Timeout: time.Second})
	if err != nil {
		peer.Close()
		return
	}
	closeBoth := sync.OnceFunc(func() {
		peer.Close()
		host.Close()
	})
	stop := context.AfterFunc(ctx, closeBoth)
	defer stop()
	defer closeBoth()
	transport := &agentTransport{host: host}
	client := agent.NewClient(transport)
	for {
		request, err := readAgentFrame(peer)
		if err != nil || ctx.Err() != nil {
			return
		}
		reply := agentReply(client, request[4:])
		if transport.err != nil || len(reply) > maxAgentMessage {
			return
		}
		header := binary.BigEndian.AppendUint32(nil, uint32(len(reply)))
		if _, err := peer.Write(append(header, reply...)); err != nil {
			return
		}
	}
}

func readAgentFrame(conn net.Conn) ([]byte, error) {
	var header [4]byte
	if _, err := io.ReadFull(conn, header[:]); err != nil {
		return nil, err
	}
	size := binary.BigEndian.Uint32(header[:])
	if size == 0 || size > maxAgentMessage {
		return nil, errors.New("invalid SSH agent frame size")
	}
	frame := make([]byte, 4+size)
	copy(frame, header[:])
	_, err := io.ReadFull(conn, frame[4:])
	return frame, err
}

// Keep the agent client serial (no io.Closer) and distinguish framing or I/O
// loss from an agent refusing a particular operation on a usable connection.
type agentTransport struct {
	host  net.Conn
	frame []byte
	err   error
}

func (a *agentTransport) Write(p []byte) (int, error) {
	if a.err = a.host.SetDeadline(time.Now().Add(2 * time.Minute)); a.err != nil {
		return 0, a.err
	}
	var n int
	n, a.err = a.host.Write(p)
	return n, a.err
}

func (a *agentTransport) Read(p []byte) (int, error) {
	if len(a.frame) == 0 {
		a.frame, a.err = readAgentFrame(a.host)
		if a.err != nil {
			return 0, a.err
		}
	}
	n := copy(p, a.frame)
	a.frame = a.frame[n:]
	return n, nil
}

// OpenSSH's agent message limit and SSH agent protocol tags.
const (
	maxAgentMessage       = 256 << 10
	agentFailure          = 5
	agentSuccess          = 6
	agentList             = 11
	agentIdentities       = 12
	agentSign             = 13
	agentSignature        = 14
	agentExtension        = 27
	agentExtensionFailure = 28
)

func agentReply(client agent.ExtendedAgent, request []byte) []byte {
	switch request[0] {
	case agentList:
		if len(request) == 1 {
			return listAgentKeys(client)
		}
	case agentExtension:
		return bindAgentSession(client, request[1:])
	case agentSign:
		return signWithAgent(client, request[1:])
	}
	return []byte{agentFailure}
}

func signWithAgent(client agent.ExtendedAgent, request []byte) []byte {
	var sign struct {
		Key, Data []byte
		Flags     agent.SignatureFlags
	}
	if ssh.Unmarshal(request, &sign) != nil {
		return []byte{agentFailure}
	}
	key, err := ssh.ParsePublicKey(sign.Key)
	if err != nil {
		return []byte{agentFailure}
	}
	switch sign.Flags {
	case 0:
	case agent.SignatureFlagRsaSha256, agent.SignatureFlagRsaSha512:
		if key.Type() != ssh.KeyAlgoRSA && key.Type() != ssh.CertAlgoRSAv01 {
			return []byte{agentFailure}
		}
	default:
		return []byte{agentFailure}
	}
	sig, err := client.SignWithFlags(key, sign.Data, sign.Flags)
	if err != nil {
		return []byte{agentFailure}
	}
	blob := ssh.Marshal(sig)
	return append(binary.BigEndian.AppendUint32([]byte{agentSignature}, uint32(len(blob))), blob...)
}

// OpenSSH binds destination restrictions to the connection carrying subsequent
// list and sign requests. No other extension is part of that authorization.
func bindAgentSession(client agent.ExtendedAgent, request []byte) []byte {
	var ext struct {
		Name string
		Body []byte `ssh:"rest"`
	}
	if ssh.Unmarshal(request, &ext) != nil || ext.Name != "session-bind@openssh.com" {
		return []byte{agentFailure}
	}
	var bind struct {
		HostKey, Session, Signature []byte
		Forwarding                  byte
	}
	if ssh.Unmarshal(ext.Body, &bind) != nil || len(bind.Session) == 0 || bind.Forwarding > 1 {
		return []byte{agentFailure}
	}
	key, err := ssh.ParsePublicKey(bind.HostKey)
	var sig ssh.Signature
	if err != nil || ssh.Unmarshal(bind.Signature, &sig) != nil || key.Verify(bind.Session, &sig) != nil {
		return []byte{agentFailure}
	}
	if len(sig.Rest) != 0 && sig.Format != ssh.KeyAlgoSKED25519 && sig.Format != ssh.KeyAlgoSKECDSA256 {
		return []byte{agentFailure}
	}
	reply, err := client.Extension(ext.Name, ext.Body)
	if errors.Is(err, agent.ErrExtensionUnsupported) {
		return []byte{agentFailure}
	}
	if err != nil || len(reply) != 1 || reply[0] != agentSuccess {
		return []byte{agentExtensionFailure}
	}
	return []byte{agentSuccess}
}

func listAgentKeys(client agent.ExtendedAgent) []byte {
	keys, err := client.List()
	if err != nil {
		return []byte{agentFailure}
	}
	reply := binary.BigEndian.AppendUint32([]byte{agentIdentities}, uint32(len(keys)))
	for _, key := range keys {
		reply = append(reply, ssh.Marshal(struct {
			Blob    []byte
			Comment string
		}{key.Blob, key.Comment})...)
	}
	return reply
}
