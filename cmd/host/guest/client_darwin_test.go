package guest_test

import (
	"bytes"
	"context"
	"errors"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"
	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/guest"
	"sbx/cmd/host/state"
	"sbx/proto"
	wire "sbx/proto/guest"
)

const runID = "0123456789abcdef0123456789abcdef"
const bootID = "62e7340f-e268-4367-8ab8-d7432e935330"
const secret = "private-fixture-content"

// After transport loss the server cannot observe attempted replays or ACKs.
type observedClient struct {
	wire.GuestClient
	executions, acks atomic.Int32
}

func (c *observedClient) Execute(ctx context.Context, opts ...grpc.CallOption) (wire.Guest_ExecuteClient, error) {
	c.executions.Add(1)
	return c.GuestClient.Execute(ctx, opts...)
}

func (c *observedClient) Acknowledge(ctx context.Context, op *wire.Operation, opts ...grpc.CallOption) (*rpc.Empty, error) {
	c.acks.Add(1)
	return c.GuestClient.Acknowledge(ctx, op, opts...)
}

type peer struct {
	wire.UnimplementedGuestServer
	t                    *testing.T
	store                *state.Store
	home                 string
	mode                 wire.Mode
	connection           net.Conn
	client               observedClient
	calls, acks, queries atomic.Int32

	apply     func(*wire.Mutation) (*wire.Result, error)
	execute   func(*wire.Process, wire.Guest_ExecuteServer) error
	query     func(context.Context, *wire.Operation) (*wire.Result, error)
	ack       func(*wire.Operation, *wire.Result) error
	inventory *wire.InventoryReply
	forward   func(wire.Guest_ForwardServer) error
}

func connect(t *testing.T, mode wire.Mode, p *peer) (context.Context, *guest.Client) {
	t.Helper()
	home := t.TempDir()
	store, err := state.Open(home)
	if err != nil {
		t.Fatal(err)
	}
	p.t = t
	p.store, err = state.Open(home)
	if err != nil {
		t.Fatal(err)
	}
	// Omit Guest-side guards so the peer observes even forbidden Host requests.
	p.home, p.mode = home, mode
	server := rpc.NewServer()
	wire.RegisterGuestServer(server, p)
	listener := bufconn.Listen(65536)
	go server.Serve(listener)
	t.Cleanup(server.Stop)
	// The Guest handshake covers only this transport, not a gRPC redial.
	var dialed atomic.Bool
	conn, err := rpc.NewClient(func(ctx context.Context) (net.Conn, error) {
		if dialed.Swap(true) {
			return nil, net.ErrClosed
		}
		socket, err := listener.DialContext(ctx)
		p.connection = socket
		return socket, err
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	ctx, cancel := context.WithTimeout(t.Context(), 8*time.Second)
	t.Cleanup(cancel)
	client := wire.NewGuestClient(conn)
	id, err := wire.Verify(ctx, client, mode, runID, bootID)
	if err != nil {
		t.Fatal(err)
	}
	p.client.GuestClient = client
	c, err := guest.New(store, &p.client, id)
	if err != nil {
		t.Fatal(err)
	}
	return ctx, c
}

func (p *peer) Handshake(context.Context, *rpc.Hello) (*wire.Identity, error) {
	return &wire.Identity{Version: rpc.Version, Mode: p.mode, RunId: runID, BootId: bootID}, nil
}

func (p *peer) pending(op *wire.Operation) {
	if op.GetId() == "" || op.RunId != runID || op.BootId != bootID {
		p.t.Errorf("invalid operation: %v", op)
		return
	}
	if _, err := p.store.Result(runID, op.Id); !errors.Is(err, state.ErrUnknown) {
		p.t.Errorf("expected a pending Host record for %s: %v", op.Id, err)
	}
}

func (p *peer) Apply(_ context.Context, m *wire.Mutation) (*wire.Result, error) {
	p.calls.Add(1)
	p.pending(m.Operation)
	if p.apply != nil {
		return p.apply(m)
	}
	return done(m.Operation), nil
}

func done(op *wire.Operation) *wire.Result {
	return &wire.Result{Operation: op, Outcome: &wire.Result_Done{Done: &rpc.Empty{}}}
}

func (p *peer) GetOperation(ctx context.Context, op *wire.Operation) (*wire.Result, error) {
	p.pending(op)
	p.queries.Add(1)
	if p.query == nil {
		return nil, errors.New("not found")
	}
	return p.query(ctx, op)
}

func (p *peer) Acknowledge(ctx context.Context, op *wire.Operation) (*rpc.Empty, error) {
	p.acks.Add(1)
	if _, ok := ctx.Deadline(); !ok {
		p.t.Error("unbounded ACK")
	}
	if op.RunId != runID || op.BootId != bootID {
		p.t.Errorf("ACK for a different Guest: %v", op)
	}
	data, err := p.store.Result(op.RunId, op.Id)
	var saved wire.Result
	if err != nil || bytes.Contains(data, []byte(secret)) || proto.Unmarshal(data, &saved) != nil {
		p.t.Errorf("ACK without safe durable outcome: %x, %v", data, err)
		return nil, errors.New("missing safe result")
	}
	if p.ack != nil {
		return &rpc.Empty{}, p.ack(op, &saved)
	}
	if saved.GetDone() == nil {
		p.t.Errorf("not a successful mutation: %v", &saved)
	}
	return &rpc.Empty{}, nil
}

func TestNewRequiresVerifiedIdentityAndStore(t *testing.T) {
	store, err := state.Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	client := wire.NewGuestClient(nil)
	id := &wire.Identity{Version: rpc.Version, Mode: wire.Mode_RUNTIME, RunId: runID, BootId: bootID}
	for _, invalid := range []*wire.Identity{
		nil,
		{Version: rpc.Version + 1, Mode: id.Mode, RunId: runID, BootId: bootID},
		{Version: rpc.Version, Mode: 99, RunId: runID, BootId: bootID},
		{Version: rpc.Version, Mode: id.Mode, RunId: "invalid", BootId: bootID},
		{Version: rpc.Version, Mode: id.Mode, RunId: runID},
	} {
		if _, err := guest.New(store, client, invalid); err == nil {
			t.Errorf("accepted %v", invalid)
		}
	}
	if _, err := guest.New(nil, client, id); err == nil {
		t.Error("missing store")
	}
	if _, err := guest.New(store, nil, id); err == nil {
		t.Error("missing connection")
	}
}

func shutdown() *wire.Mutation {
	return &wire.Mutation{Action: &wire.Mutation_Shutdown{Shutdown: &rpc.Empty{}}}
}

func TestApplyGuards(t *testing.T) {
	configure := &wire.Mutation{Action: &wire.Mutation_Configure{Configure: &wire.Configure{Network: &wire.Network{}}}}
	forward := proto.CloneOf(configure)
	forward.GetConfigure().Network.Forward = []uint32{3000}
	prepare := &wire.Mutation{Action: &wire.Mutation_Prepare{Prepare: &wire.Prepare{Tag: "layers"}}}
	create := &wire.Mutation{Action: &wire.Mutation_CreateContainer{CreateContainer: &wire.CreateContainer{ContainerId: "container"}}}
	invalidStop := &wire.Mutation{Action: &wire.Mutation_StopProcess{StopProcess: &wire.StopProcess{ProcessId: "../other"}}}
	invalidRemove := &wire.Mutation{Action: &wire.Mutation_StopContainer{StopContainer: &wire.StopContainer{}}}
	invalidCreate := proto.CloneOf(create)
	invalidCreate.GetCreateContainer().ContainerId = "/other"
	stale := shutdown()
	stale.Operation = &wire.Operation{RunId: runID, BootId: "other", Id: "again"}
	for _, test := range []struct {
		mode            wire.Mode
		denied, allowed []*wire.Mutation
	}{
		{wire.Mode_RUNTIME, []*wire.Mutation{prepare, stale, {}, invalidStop, invalidRemove, invalidCreate}, []*wire.Mutation{create, shutdown()}},
		{wire.Mode_PREPARATION, []*wire.Mutation{configure, create}, []*wire.Mutation{prepare, shutdown()}},
		{wire.Mode_BUILDER, []*wire.Mutation{forward, prepare, create, nil}, []*wire.Mutation{configure, shutdown()}},
	} {
		p := &peer{}
		ctx, c := connect(t, test.mode, p)
		for _, m := range test.denied {
			if err := c.Apply(ctx, m); err == nil || p.calls.Load() != 0 {
				t.Errorf("sent %v to %v", m, test.mode)
			}
		}
		for _, m := range test.allowed {
			if err := c.Apply(ctx, m); err != nil {
				t.Errorf("%v denied %v: %v", test.mode, m, err)
			}
		}
	}
}

func TestStoreFailure(t *testing.T) {
	for _, stage := range []string{"begin", "complete"} {
		t.Run(stage, func(t *testing.T) {
			var p peer
			interrupt := func() {
				path := filepath.Join(p.home, ".sbx/state/operations")
				if err := os.Rename(path, path+".saved"); err != nil {
					t.Error(err)
				}
			}
			p.apply = func(m *wire.Mutation) (*wire.Result, error) {
				interrupt()
				return done(m.Operation), nil
			}
			ctx, c := connect(t, wire.Mode_RUNTIME, &p)
			wantCalls := int32(1)
			if stage == "begin" {
				interrupt()
				wantCalls = 0
			}
			err := c.Apply(ctx, shutdown())
			if err == nil || p.calls.Load() != wantCalls || p.acks.Load() != 0 {
				t.Fatalf("calls=%d ACKs=%d err=%v", p.calls.Load(), p.acks.Load(), err)
			}
		})
	}
}

func TestUnverifiedApplyResult(t *testing.T) {
	for _, change := range []func(*wire.Result){
		func(r *wire.Result) { r.Operation = nil },
		func(r *wire.Result) { r.Operation.Id = "other" },
		func(r *wire.Result) { r.Operation.RunId = "other" },
		func(r *wire.Result) { r.Operation.BootId = "old" },
		func(r *wire.Result) { r.Outcome = nil },
		func(r *wire.Result) { r.Outcome = &wire.Result_Exit{Exit: &rpc.Exit{Status: &rpc.Exit_Code{Code: 0}}} },
	} {
		op := make(chan *wire.Operation, 1)
		p := &peer{apply: func(m *wire.Mutation) (*wire.Result, error) {
			op <- m.Operation
			r := done(proto.CloneOf(m.Operation))
			change(r)
			return r, nil
		}}
		ctx, c := connect(t, wire.Mode_BUILDER, p)
		err := c.Apply(ctx, shutdown())
		if !errors.Is(err, state.ErrUnknown) || p.acks.Load() != 0 || p.calls.Load() != 1 {
			t.Errorf("unverified outcome: %v, calls=%d ACKs=%d", err, p.calls.Load(), p.acks.Load())
		}
		if p.calls.Load() == 1 {
			p.pending(<-op)
		}
	}
}

func TestApplyFailureAndUnconfirmedAck(t *testing.T) {
	for _, test := range []struct{ failure, noSpace, lostAck bool }{
		{true, false, false}, {true, true, false}, {true, true, true}, {false, false, true},
	} {
		p := &peer{apply: func(m *wire.Mutation) (*wire.Result, error) {
			r := done(m.Operation)
			if test.failure {
				r.Outcome = &wire.Result_Failure{Failure: &wire.Failure{Message: secret, NoSpace: test.noSpace}}
			}
			// Unknown field 15 may carry untrusted data, too.
			r.ProtoReflect().SetUnknown(append([]byte{0x7a, byte(len(secret))}, secret...))
			return r, nil
		}, ack: func(_ *wire.Operation, saved *wire.Result) error {
			if (saved.GetFailure() != nil) != test.failure || saved.GetFailure().GetNoSpace() != test.noSpace {
				t.Errorf("did not persist failure status: %v", saved)
			}
			if test.lostAck {
				return errors.New(secret)
			}
			return nil
		}}
		ctx, c := connect(t, wire.Mode_PREPARATION, p)
		err := c.Apply(ctx, &wire.Mutation{Action: &wire.Mutation_Prepare{Prepare: &wire.Prepare{Tag: secret}}})
		if err == nil || strings.Contains(err.Error(), secret) || errors.Is(err, state.ErrUnknown) ||
			errors.Is(err, guest.ErrNoSpace) != test.noSpace || errors.Is(err, guest.ErrAck) != test.lostAck ||
			p.acks.Load() == 0 || p.calls.Load() != 1 {
			t.Errorf("%v: err=%v calls=%d ACKs=%d", test, err, p.calls.Load(), p.acks.Load())
		}
	}
}

func pending(op *wire.Operation) *wire.Result {
	return &wire.Result{Operation: op, Outcome: &wire.Result_Pending{Pending: &rpc.Empty{}}}
}

func TestResolveApply(t *testing.T) {
	for _, outcome := range []string{"lost", "pending", "stale", "unknown", "unavailable", "timeout"} {
		t.Run(outcome, func(t *testing.T) {
			var original *wire.Operation
			var p peer
			p.apply = func(m *wire.Mutation) (*wire.Result, error) {
				original = m.Operation
				if outcome == "pending" {
					return pending(original), nil
				}
				return nil, status.Error(codes.Unavailable, secret)
			}
			p.query = func(ctx context.Context, op *wire.Operation) (*wire.Result, error) {
				if !proto.Equal(op, original) {
					t.Error("looked up another operation")
				}
				if _, ok := ctx.Deadline(); !ok {
					t.Error("unbounded lookup")
					return nil, errors.New("missing deadline")
				}
				switch outcome {
				case "stale":
					op.BootId = "old"
				case "unknown":
					return &wire.Result{Operation: op, Outcome: &wire.Result_Unknown{Unknown: &rpc.Empty{}}}, nil
				case "unavailable":
					return nil, status.Error(codes.Unavailable, secret)
				case "timeout":
					<-ctx.Done()
					return nil, ctx.Err()
				default:
					if p.queries.Load() == 1 {
						return pending(op), nil
					}
				}
				return done(op), nil
			}
			_, c := connect(t, wire.Mode_RUNTIME, &p)
			err := c.Apply(t.Context(), shutdown())
			if p.calls.Load() != 1 || p.queries.Load() == 0 {
				t.Fatalf("submitted %d times, queried %d: %v", p.calls.Load(), p.queries.Load(), err)
			}
			if outcome == "lost" || outcome == "pending" {
				if err != nil || p.acks.Load() != 1 {
					t.Errorf("not resolved: %v, ACKs=%d", err, p.acks.Load())
				}
			} else {
				if !errors.Is(err, state.ErrUnknown) || strings.Contains(err.Error(), secret) || p.acks.Load() != 0 {
					t.Errorf("not unknown: %v, ACKs=%d", err, p.acks.Load())
				}
				p.pending(original)
			}
		})
	}
}

func TestApplyCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	p := &peer{apply: func(*wire.Mutation) (*wire.Result, error) {
		cancel()
		return nil, status.Error(codes.Canceled, secret)
	}, query: func(_ context.Context, op *wire.Operation) (*wire.Result, error) {
		return done(op), nil
	}}
	_, c := connect(t, wire.Mode_PREPARATION, p)
	if err := c.Apply(ctx, shutdown()); !errors.Is(err, context.Canceled) || errors.Is(err, state.ErrUnknown) || p.acks.Load() != 1 {
		t.Fatalf("canceled call did not preserve a confirmed result: %v, ACKs=%d", err, p.acks.Load())
	}
	if err := c.Apply(ctx, shutdown()); !errors.Is(err, context.Canceled) || p.calls.Load() != 1 {
		t.Errorf("submitted a new mutation after cancellation: %v", err)
	}
}

func TestApply(t *testing.T) {
	configure := &wire.Mutation{Action: &wire.Mutation_Configure{Configure: &wire.Configure{
		Disk:    &wire.Disk{Id: "fresh", SizeBytes: 4 << 30, Kind: wire.Disk_NEW},
		Network: &wire.Network{AddressCidr: "192.168.127.2/24", Gateway: "192.168.127.1", Dns: "192.168.127.1"},
	}}}
	create := &wire.Mutation{Action: &wire.Mutation_CreateContainer{CreateContainer: &wire.CreateContainer{
		ContainerId: "container", User: "sandbox", HostCaPem: []byte(secret),
	}}}
	stop := &wire.Mutation{Action: &wire.Mutation_StopProcess{StopProcess: &wire.StopProcess{ProcessId: "process"}}}
	requests := []*wire.Mutation{proto.CloneOf(configure), proto.CloneOf(create), proto.CloneOf(stop)}
	var previous string
	var p peer
	p.apply = func(m *wire.Mutation) (*wire.Result, error) {
		op := m.Operation
		m.Operation = nil
		index := int(p.calls.Load()) - 1
		if index >= len(requests) || !proto.Equal(m, requests[index]) || op.GetId() == previous {
			t.Errorf("wrong request or reused operation: %v, %v", m, op)
		}
		previous = op.Id
		return done(op), nil
	}
	ctx, c := connect(t, wire.Mode_RUNTIME, &p)
	for i, request := range []*wire.Mutation{configure, create, stop} {
		if err := c.Apply(ctx, request); err != nil {
			t.Fatal(err)
		}
		if !proto.Equal(request, requests[i]) || p.acks.Load() != int32(i+1) {
			t.Fatal("caller request changed or ACK missing")
		}
	}
}
