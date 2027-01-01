package network

import (
	"context"
	"errors"
	"fmt"
	"net"
	"slices"
	"sync"
	"syscall"
	"time"
)

// Guest reports the subset of requested TCP ports listening on guest
// loopback or wildcard addresses. A report must not consume connections.
// DialLocalhost opens a stream to the same guest port. Both honor cancellation.
type Guest interface {
	ListeningPorts(context.Context, []uint16) ([]uint16, error)
	DialLocalhost(context.Context, uint16) (Stream, error)
}

var errMonitor = errors.New("cannot monitor guest TCP listeners")

// ForwardError reports monitor loss for new admissions without stopping
// existing processes or their outbound network.
func (g *Gateway) ForwardError() error {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.forwardErr
}

// StartForwarding starts the approved ports once, after Guest is ready.
// The first report is synchronous. The warning handler must be safe for
// concurrent use and return without waiting for gateway shutdown.
func (g *Gateway) StartForwarding(peer Guest, warn func(error)) error {
	if peer == nil || warn == nil {
		return errors.New("forwarding requires a guest and a warning handler")
	}
	g.mu.Lock()
	if g.ctx.Err() != nil || len(g.forward) == 0 {
		g.mu.Unlock()
		return errors.New("no pending forward ports on a live gateway")
	}
	ports := g.forward
	g.forward = nil
	g.workers.Add(1)
	g.mu.Unlock()
	defer g.workers.Done()
	slices.Sort(ports)
	live, err := listeningPorts(g.ctx, peer, ports)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithCancel(g.ctx)
	m := monitor{peer: peer, warn: warn, cancel: cancel, active: make(map[uint16]func())}
	m.update(ctx, live)
	g.workers.Go(func() {
		defer cancel()
		m.watch(ctx, ports)
		g.mu.Lock()
		failed := g.ctx.Err() == nil
		if failed {
			g.forwardErr = errMonitor
		}
		g.mu.Unlock()
		m.update(ctx, nil)
		if failed {
			warn(errMonitor)
		}
	})
	return nil
}

type monitor struct {
	peer   Guest
	warn   func(error)
	cancel context.CancelFunc
	active map[uint16]func() // A nil stop function marks a reported conflict pending retry.
}

func (m *monitor) watch(ctx context.Context, ports []uint16) {
	ticker := time.NewTicker(500 * time.Millisecond)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			live, err := listeningPorts(ctx, m.peer, ports)
			if err != nil {
				return
			}
			m.update(ctx, live)
		}
	}
}

func (m *monitor) update(ctx context.Context, live map[uint16]bool) {
	for port, stop := range m.active {
		if live[port] {
			continue
		}
		if stop != nil {
			stop()
		}
		delete(m.active, port)
	}
	for port := range live {
		stop, reported := m.active[port]
		if stop != nil || ctx.Err() != nil {
			continue
		}
		listener, err := listenLocal(ctx, port)
		if err != nil {
			if !reported && ctx.Err() == nil {
				m.warn(fmt.Errorf("cannot forward %s; check the listener before connecting. Free the port for automatic retry or choose another port", loopback(port)))
			}
			m.active[port] = nil
			continue
		}
		m.active[port] = m.serve(ctx, listener, port)
	}
}

func (m *monitor) serve(parent context.Context, listener *net.TCPListener, port uint16) func() {
	ctx, cancel := context.WithCancel(parent)
	var clients sync.WaitGroup
	clients.Go(func() {
		for {
			client, err := listener.AcceptTCP()
			if err != nil {
				if ctx.Err() == nil {
					m.cancel()
				}
				return
			}
			clients.Go(func() { m.forward(ctx, client, port) })
		}
	})
	return func() { cancel(); listener.Close(); clients.Wait() }
}

func (m *monitor) forward(ctx context.Context, client Stream, port uint16) {
	stream, err := m.peer.DialLocalhost(ctx, port)
	if err != nil {
		client.Close()
		if ctx.Err() == nil {
			m.warn(fmt.Errorf("cannot relay %s", loopback(port)))
		}
		return
	}
	relay(ctx, client, stream, 10*time.Second)
}

func listenLocal(ctx context.Context, port uint16) (*net.TCPListener, error) {
	// On Darwin, Go's default SO_REUSEADDR could shadow a wildcard listener.
	config := net.ListenConfig{Control: func(_, _ string, conn syscall.RawConn) error {
		var setErr error
		err := conn.Control(func(fd uintptr) {
			setErr = syscall.SetsockoptInt(int(fd), syscall.SOL_SOCKET, syscall.SO_REUSEADDR, 0)
		})
		return errors.Join(err, setErr)
	}}
	listener, err := config.Listen(ctx, "tcp4", loopback(port))
	if err != nil {
		return nil, err
	}
	return listener.(*net.TCPListener), nil
}

func listeningPorts(parent context.Context, peer Guest, approved []uint16) (map[uint16]bool, error) {
	ctx, cancel := context.WithTimeout(parent, 3*time.Second)
	defer cancel()
	ports, err := peer.ListeningPorts(ctx, slices.Clone(approved))
	if err != nil || ctx.Err() != nil || len(ports) > len(approved) {
		return nil, errMonitor
	}
	live := make(map[uint16]bool, len(ports))
	for _, port := range ports {
		if _, ok := slices.BinarySearch(approved, port); !ok || live[port] {
			return nil, errMonitor
		}
		live[port] = true
	}
	return live, nil
}
