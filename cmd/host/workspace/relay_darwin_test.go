package workspace

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"io"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"google.golang.org/grpc/test/bufconn"
	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/guest"
	"sbx/cmd/host/state"
	"sbx/proto"
	wire "sbx/proto/guest"
	"sbx/proto/host"
)

type relayGuest struct {
	wire.UnimplementedGuestServer
	execute     func(*wire.Process, wire.Guest_ExecuteServer) error
	query       func(*wire.Operation) (*wire.Result, error)
	ackError    error
	home        string
	calls, acks atomic.Int32
}

func (g *relayGuest) Execute(s wire.Guest_ExecuteServer) error {
	g.calls.Add(1)
	frame, err := s.Recv()
	if err != nil {
		return err
	}
	return g.execute(frame.GetProcess(), s)
}

func (g *relayGuest) Acknowledge(context.Context, *wire.Operation) (*rpc.Empty, error) {
	g.acks.Add(1)
	return &rpc.Empty{}, g.ackError
}

func (g *relayGuest) GetOperation(_ context.Context, op *wire.Operation) (*wire.Result, error) {
	if g.query == nil {
		return nil, errors.New(relaySecret)
	}
	return g.query(op)
}

func relayStarted(p *wire.Process) *wire.ExecuteEvent {
	started := &rpc.Started{ProcessId: p.ProcessId}
	started.ProtoReflect().SetUnknown([]byte{0x78, 1})
	return &wire.ExecuteEvent{Frame: &wire.ExecuteEvent_Started{Started: started}}
}

func relayExit(p *wire.Process, exit *rpc.Exit) *wire.ExecuteEvent {
	result := &wire.Result{Operation: p.Operation, Outcome: &wire.Result_Exit{Exit: exit}}
	return &wire.ExecuteEvent{Frame: &wire.ExecuteEvent_Result{Result: result}}
}

type relayHost struct {
	host.UnimplementedHostServer
	client   *guest.Client
	process  *wire.Process
	starts   atomic.Int32
	finished chan relayResult
	first    *observedRelay
}

func (h *relayHost) Execute(s host.Host_ExecuteServer) error {
	request, err := s.Recv()
	if err != nil || request.GetLaunch() == nil {
		return errors.New("expected launch")
	}
	prompt := &host.Prompt{Id: "grant", Kind: host.Prompt_HOST_ACCESS, Text: "Share fixture?"}
	if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Prompt{Prompt: prompt}}); err != nil {
		return err
	}
	request, err = s.Recv()
	if err != nil || !prompt.IsValidReply(request.GetDecision()) || request.GetDecision().Choice != host.Decision_APPROVE {
		return errors.New("expected approval")
	}
	ctx, process := s.Context(), h.process
	if first := h.first; first != nil && first.claimed.CompareAndSwap(false, true) {
		ctx, first.stop = context.WithCancel(ctx)
		defer first.stop()
		first.Host_ExecuteServer = s
		first.starts = &h.starts
		s = first
		process = proto.CloneOf(process)
		process.ProcessId = "first"
	}
	result := relayCommand(ctx, h.client, process, s, func() { h.starts.Add(1) })
	if h.finished != nil {
		h.finished <- result
	}
	return result.reply(ctx, nil)
}

func connectRelay(t *testing.T, h *relayHost, g *relayGuest) (context.Context, host.HostClient) {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), 6*time.Second)
	t.Cleanup(cancel)
	const run = "0123456789abcdef0123456789abcdef"
	g.home = t.TempDir()
	store, err := state.Open(g.home)
	if err != nil {
		t.Fatal(err)
	}
	server, err := wire.NewServer(wire.Mode_RUNTIME, run, "boot", g)
	if err != nil {
		t.Fatal(err)
	}
	listener := bufconn.Listen(65536)
	go server.Serve(listener)
	t.Cleanup(server.Stop)
	connection, err := rpc.NewClient(func(ctx context.Context) (net.Conn, error) { return listener.DialContext(ctx) })
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { connection.Close() })
	peer := wire.NewGuestClient(connection)
	identity, err := wire.Verify(ctx, peer, wire.Mode_RUNTIME, run, "boot")
	if err != nil {
		t.Fatal(err)
	}
	h.client, err = guest.New(store, peer, identity)
	if err != nil {
		t.Fatal(err)
	}

	// Avoid adding test and subtest names to Darwin's limited socket path.
	dir, err := os.MkdirTemp("", "relay")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	path := filepath.Join(dir, "host.sock")
	socket, err := host.Listen(path)
	if err != nil {
		t.Fatal(err)
	}
	service, err := host.NewServer("workspace", run, h)
	if err != nil {
		t.Fatal(err)
	}
	go service.Serve(socket)
	t.Cleanup(service.Stop)
	conn, err := host.Connect(ctx, path, &host.Identity{Version: rpc.Version, WorkspaceId: "workspace", RunId: run, Pid: int64(os.Getpid())})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	return ctx, host.NewHostClient(conn)
}

func launchRelay(t *testing.T, ctx context.Context, client host.HostClient, terminal *rpc.Window) host.Host_ExecuteClient {
	t.Helper()
	s, err := client.Execute(ctx)
	if err != nil {
		t.Fatal(err)
	}
	var operation [16]byte
	rand.Read(operation[:])
	launch := &host.Launch{Workspace: "/fixture", Command: host.Launch_RUN, OperationId: hex.EncodeToString(operation[:]), Terminal: terminal}
	if err := s.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Launch{Launch: launch}}); err != nil {
		t.Fatal(err)
	}
	decision := &host.Decision{PromptId: receiveRelay(t, s).GetPrompt().GetId(), Choice: host.Decision_APPROVE}
	if err := s.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Decision{Decision: decision}}); err != nil {
		t.Fatal(err)
	}
	return s
}

func receiveRelay(t *testing.T, s host.Host_ExecuteClient) *host.ExecuteEvent {
	t.Helper()
	event, err := s.Recv()
	if err != nil {
		t.Fatal(err)
	}
	return event
}

func relayProcess() *wire.Process {
	return &wire.Process{ContainerId: "container", ProcessId: "process", Args: []string{"tool"}}
}

func sendRelayInput(t *testing.T, s host.Host_ExecuteClient, input *rpc.Input) {
	t.Helper()
	if err := s.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Input{Input: input}}); err != nil {
		t.Fatal(err)
	}
}

func TestRelayInput(t *testing.T) {
	for _, terminal := range []bool{false, true} {
		h := &relayHost{process: relayProcess()}
		inputs := []*rpc.Input{
			{Data: &rpc.Input_Stdin{Stdin: []byte{0, 1, 255}}},
			{Data: &rpc.Input_Eof{Eof: &rpc.Empty{}}},
			{Data: &rpc.Input_Signal{Signal: 2}},
		}
		if terminal {
			h.process.Terminal = &rpc.Window{Rows: 10, Columns: 80}
			inputs = append(inputs, &rpc.Input{Data: &rpc.Input_Resize{Resize: &rpc.Window{Rows: 40, Columns: 120}}})
		}
		exit := &rpc.Exit{Status: &rpc.Exit_Code{Code: 0}}
		g := &relayGuest{execute: func(p *wire.Process, stream wire.Guest_ExecuteServer) error {
			if err := stream.Send(relayStarted(p)); err != nil {
				return err
			}
			for _, want := range inputs {
				frame, err := stream.Recv()
				if err != nil || !proto.Equal(frame.GetInput(), want) {
					t.Errorf("want %v, got %v, %v", want, frame, err)
					return err
				}
			}
			if _, err := stream.Recv(); err != io.EOF {
				t.Errorf("expected half-close: %v", err)
			}
			return stream.Send(relayExit(p, exit))
		}}
		ctx, client := connectRelay(t, h, g)
		s := launchRelay(t, ctx, client, h.process.Terminal)
		if event := receiveRelay(t, s); event.GetStarted() == nil {
			t.Fatal(event)
		}
		for _, input := range inputs {
			sendRelayInput(t, s, input)
		}
		if err := s.CloseSend(); err != nil {
			t.Fatal(err)
		}
		if event := receiveRelay(t, s); !proto.Equal(event.GetExit(), exit) {
			t.Fatalf("after half-close: %v", event)
		}
	}
}

func TestRelayInvalidInput(t *testing.T) {
	request := func(data *rpc.Input) *host.ExecuteRequest {
		return &host.ExecuteRequest{Frame: &host.ExecuteRequest_Input{Input: data}}
	}
	eof := &rpc.Input{Data: &rpc.Input_Eof{Eof: &rpc.Empty{}}}
	opaque := proto.CloneOf(eof)
	opaque.GetEof().ProtoReflect().SetUnknown([]byte{0x78, 1})
	for _, test := range []struct {
		name     string
		afterEOF bool
		frame    *host.ExecuteRequest
	}{
		{"launch", false, &host.ExecuteRequest{Frame: &host.ExecuteRequest_Launch{Launch: &host.Launch{}}}},
		{"approval", false, &host.ExecuteRequest{Frame: &host.ExecuteRequest_Decision{Decision: &host.Decision{Choice: host.Decision_APPROVE}}}},
		{"environment", false, &host.ExecuteRequest{Frame: &host.ExecuteRequest_Environment{Environment: &host.EnvironmentValues{}}}},
		{"missing", false, request(&rpc.Input{})},
		{"signal", false, request(&rpc.Input{Data: &rpc.Input_Signal{Signal: 0}})},
		{"pipe resize", false, request(&rpc.Input{Data: &rpc.Input_Resize{Resize: &rpc.Window{Rows: 30, Columns: 80}}})},
		{"second EOF", true, request(eof)},
		{"stdin after EOF", true, request(&rpc.Input{Data: &rpc.Input_Stdin{Stdin: []byte{1}}})},
		{"opaque input", false, request(opaque)},
	} {
		t.Run(test.name, func(t *testing.T) {
			h := &relayHost{process: relayProcess()}
			stopped := make(chan struct{})
			g := &relayGuest{execute: func(p *wire.Process, stream wire.Guest_ExecuteServer) error {
				defer close(stopped)
				if err := stream.Send(relayStarted(p)); err != nil {
					return err
				}
				frame, err := stream.Recv()
				if test.afterEOF && err == nil && proto.Equal(frame.GetInput(), eof) {
					frame, err = stream.Recv()
				}
				if err == nil || err == io.EOF {
					t.Errorf("wanted cancellation, got %v, %v", frame, err)
				}
				return err
			}}
			ctx, client := connectRelay(t, h, g)
			s := launchRelay(t, ctx, client, h.process.Terminal)
			if event := receiveRelay(t, s); event.GetStarted() == nil {
				t.Fatal(event)
			}
			if test.afterEOF {
				sendRelayInput(t, s, eof)
			}
			if err := s.Send(test.frame); err != nil {
				t.Fatal(err)
			}
			if event := receiveRelay(t, s); !strings.Contains(event.GetExit().GetFailure(), "input") {
				t.Errorf("expected input failure: %v", event)
			}
			select {
			case <-stopped:
			case <-ctx.Done():
				t.Fatal("Guest command not canceled")
			}
		})
	}
}

const relaySecret = "private-guest-fixture"

func TestRelayFailure(t *testing.T) {
	for _, started := range []bool{false, true} {
		h := &relayHost{process: relayProcess()}
		g := &relayGuest{execute: func(p *wire.Process, stream wire.Guest_ExecuteServer) error {
			if started {
				if err := stream.Send(relayStarted(p)); err != nil {
					return err
				}
			}
			failure := &wire.Result_Failure{Failure: &wire.Failure{Message: relaySecret}}
			result := &wire.Result{Operation: p.Operation, Outcome: failure}
			return stream.Send(&wire.ExecuteEvent{Frame: &wire.ExecuteEvent_Result{Result: result}})
		}}
		ctx, client := connectRelay(t, h, g)
		s := launchRelay(t, ctx, client, h.process.Terminal)
		if started && receiveRelay(t, s).GetStarted() == nil {
			t.Fatal("missing start")
		}
		event := receiveRelay(t, s)
		if event.GetExit().GetFailure() == "" || strings.Contains(event.String(), relaySecret) || (h.starts.Load() > 0) != started {
			t.Errorf("expected safe failure, got %v, starts=%d", event, h.starts.Load())
		}
	}
}

func TestRelayLoss(t *testing.T) {
	for _, loss := range []string{"unknown", "ack", "record", "output", "output and ack", "invalid input", "before code", "before signal"} {
		t.Run(loss, func(t *testing.T) {
			h := &relayHost{process: relayProcess(), finished: make(chan relayResult, 1)}
			exit := &rpc.Exit{Status: &rpc.Exit_Code{Code: 37}}
			if loss == "before signal" {
				exit.Status = &rpc.Exit_Signal{Signal: 15}
			}
			started := !strings.HasPrefix(loss, "before")
			g := &relayGuest{}
			if strings.Contains(loss, "ack") {
				g.ackError = errors.New(relaySecret)
			}
			g.execute = func(p *wire.Process, stream wire.Guest_ExecuteServer) error {
				if started {
					if err := stream.Send(relayStarted(p)); err != nil {
						return err
					}
				}
				if loss == "invalid input" {
					<-stream.Context().Done()
					return stream.Context().Err()
				}
				if loss == "record" {
					path := filepath.Join(g.home, ".sbx/state/operations")
					if err := os.Rename(path, path+".saved"); err != nil {
						t.Error(err)
					}
				}
				if loss == "record" || loss == "ack" {
					return stream.Send(relayExit(p, exit))
				}
				return errors.New(relaySecret)
			}
			g.query = func(op *wire.Operation) (*wire.Result, error) {
				if loss == "unknown" {
					return &wire.Result{Operation: op, Outcome: &wire.Result_Unknown{Unknown: &rpc.Empty{}}}, nil
				}
				return &wire.Result{Operation: op, Outcome: &wire.Result_Exit{Exit: exit}}, nil
			}
			ctx, client := connectRelay(t, h, g)
			s := launchRelay(t, ctx, client, h.process.Terminal)
			if started && receiveRelay(t, s).GetStarted() == nil {
				t.Fatal("missing start")
			}
			if loss == "invalid input" {
				sendRelayInput(t, s, &rpc.Input{Data: &rpc.Input_Signal{Signal: 99}})
			}
			event := receiveRelay(t, s)
			var warnings string
			for event.GetProgress() != "" {
				warnings += event.GetProgress()
				event = receiveRelay(t, s)
			}
			if _, err := s.Recv(); err != io.EOF {
				t.Fatalf("expected end of stream: %v", err)
			}
			result := <-h.finished
			if g.calls.Load() != 1 || (h.starts.Load() != 0) != started || strings.Contains(warnings+event.String(), relaySecret) || strings.Contains(warnings+event.String(), g.home) {
				t.Fatalf("calls=%d starts=%d, unsafe response: %s %v", g.calls.Load(), h.starts.Load(), warnings, event)
			}
			failure := event.GetExit().GetFailure()
			if loss == "unknown" {
				if result.exit != nil || !errors.Is(result.err, state.ErrUnknown) || g.acks.Load() != 0 || !strings.Contains(failure, "sbx ps") {
					t.Fatalf("expected unknown result, no ACK and safe recovery advice: %v", event)
				}
				return
			}
			if !proto.Equal(result.exit, exit) || result.err == nil || (g.acks.Load() == 0) != (loss == "record") {
				t.Fatalf("lost confirmed result or incorrect ACK: %v, %v, ACKs=%d", result.exit, result.err, g.acks.Load())
			}
			if started && !proto.Equal(event.GetExit(), exit) || loss == "before code" && !strings.Contains(failure, "37") || loss == "before signal" && !strings.Contains(failure, "15") {
				t.Errorf("wrong CLI status: %v", event)
			}
			if loss == "invalid input" && !strings.Contains(warnings, "input") {
				t.Errorf("missing input diagnostic: %q", warnings)
			}
			interrupted := loss != "ack" && loss != "record"
			if warnings == "" || interrupted && !strings.Contains(warnings, "output") || g.ackError != nil && !strings.Contains(warnings, "acknowledg") {
				t.Errorf("missing warning: %q", warnings)
			}
		})
	}
}

type observedRelay struct {
	host.Host_ExecuteServer
	claimed            atomic.Bool
	starts             *atomic.Int32
	stop               context.CancelFunc
	reading, readDone  chan struct{}
	writing, writeDone chan struct{}
	outputs            int
}

func (s *observedRelay) Recv() (*host.ExecuteRequest, error) {
	close(s.reading)
	defer close(s.readDone)
	return s.Host_ExecuteServer.Recv()
}

func (s *observedRelay) Send(event *host.ExecuteEvent) error {
	if event.GetStarted() != nil {
		if s.starts.Load() != 1 {
			return errors.New("sent Started before tracking the process")
		}
	} else {
		s.outputs++
		if s.outputs == 2 {
			close(s.writing)
			defer close(s.writeDone)
		}
	}
	return s.Host_ExecuteServer.Send(event)
}

func TestRelayIsolation(t *testing.T) {
	for _, reason := range []string{"complete", "cancel CLI", "stop with stalled output", "stalled progress", "stalled exit"} {
		t.Run(reason, func(t *testing.T) {
			stalled := strings.Contains(reason, "stalled")
			first := &observedRelay{
				reading: make(chan struct{}), readDone: make(chan struct{}),
				writing: make(chan struct{}), writeDone: make(chan struct{}),
			}
			h := &relayHost{process: relayProcess(), first: first, finished: make(chan relayResult, 2)}
			release := make(chan struct{})
			stopped := make(chan struct{})
			exit := &rpc.Exit{Status: &rpc.Exit_Code{Code: 19}}
			g := &relayGuest{execute: func(p *wire.Process, stream wire.Guest_ExecuteServer) error {
				if err := stream.Send(relayStarted(p)); err != nil {
					return err
				}
				if p.ProcessId != "first" {
					frame, err := stream.Recv()
					if err != nil || string(frame.GetInput().GetStdin()) != "second" {
						return errors.New("wrong input on the second command")
					}
					return stream.Send(relayExit(p, exit))
				}
				defer close(stopped)
				if stalled {
					// Fill the real HTTP/2 stream window. The first client reads only Started.
					output := &rpc.Output{Data: &rpc.Output_Stdout{Stdout: make([]byte, 512<<10)}}
					for stream.Context().Err() == nil {
						if err := stream.Send(&wire.ExecuteEvent{Frame: &wire.ExecuteEvent_Output{Output: output}}); err != nil {
							return err
						}
						if reason == "stalled progress" {
							return errors.New(relaySecret)
						}
						if reason == "stalled exit" {
							return stream.Send(relayExit(p, exit))
						}
					}
				}
				select {
				case <-stream.Context().Done():
					return stream.Context().Err()
				case <-release:
					return stream.Send(relayExit(p, exit))
				}
			}}
			if reason == "stalled progress" {
				g.query = func(op *wire.Operation) (*wire.Result, error) {
					return &wire.Result{Operation: op, Outcome: &wire.Result_Exit{Exit: exit}}, nil
				}
			}
			ctx, client := connectRelay(t, h, g)
			wait := func(ch <-chan struct{}, what string) {
				t.Helper()
				select {
				case <-ch:
				case <-time.After(3 * time.Second):
					t.Fatal(what)
				}
			}
			child, cancel := context.WithCancel(ctx)
			defer cancel()
			s := launchRelay(t, child, client, h.process.Terminal)
			if receiveRelay(t, s).GetStarted().GetProcessId() != "first" {
				t.Fatal("wrong first command")
			}
			wait(first.reading, "first command not reading input")
			if stalled {
				wait(first.writing, "first command did not stream output")
			}
			other := launchRelay(t, ctx, client, h.process.Terminal)
			if receiveRelay(t, other).GetStarted().GetProcessId() != h.process.ProcessId {
				t.Fatal("wrong second command")
			}
			switch reason {
			case "cancel CLI":
				cancel()
			case "stop with stalled output", "stalled progress", "stalled exit":
				select {
				case <-first.writeDone:
					t.Fatal("fixture did not stall the second send")
				default:
				}
				first.stop()
			case "complete":
				close(release)
				if event := receiveRelay(t, s); !proto.Equal(event.GetExit(), exit) {
					t.Fatalf("first command: %v", event)
				}
			}
			wait(stopped, "first Guest stream still active")
			select {
			case result := <-h.finished:
				if reason == "stalled progress" && (!proto.Equal(result.exit, exit) || !errors.Is(result.err, guest.ErrInterrupted)) {
					t.Fatalf("lost recovered status: %v, %v", result.exit, result.err)
				}
				if reason == "stalled exit" && (!proto.Equal(result.exit, exit) || result.err != nil) {
					t.Fatalf("lost confirmed status: %v, %v", result.exit, result.err)
				}
			case <-time.After(3 * time.Second):
				t.Fatal("Host relay did not release the first command")
			}
			wait(first.readDone, "blocked Host Recv outlived RPC")
			if stalled {
				wait(first.writeDone, "blocked Host Send outlived RPC")
			}
			sendRelayInput(t, other, &rpc.Input{Data: &rpc.Input_Stdin{Stdin: []byte("second")}})
			if event := receiveRelay(t, other); !proto.Equal(event.GetExit(), exit) || g.calls.Load() != 2 {
				t.Fatalf("second command: %v, calls=%d", event, g.calls.Load())
			}
		})
	}
}

func TestRelayOutput(t *testing.T) {
	h := &relayHost{process: relayProcess()}
	outputs := []*rpc.Output{
		{Data: &rpc.Output_Stdout{Stdout: []byte{0, 255}}},
		{Data: &rpc.Output_Stderr{Stderr: []byte("separate")}},
		{Data: &rpc.Output_Stdout{Stdout: []byte("last")}},
	}
	exit := &rpc.Exit{Status: &rpc.Exit_Signal{Signal: 15}}
	g := &relayGuest{execute: func(p *wire.Process, stream wire.Guest_ExecuteServer) error {
		if err := stream.Send(relayStarted(p)); err != nil {
			return err
		}
		for _, data := range outputs {
			output := proto.CloneOf(data)
			output.ProtoReflect().SetUnknown([]byte{0x78, 1})
			if err := stream.Send(&wire.ExecuteEvent{Frame: &wire.ExecuteEvent_Output{Output: output}}); err != nil {
				return err
			}
		}
		return stream.Send(relayExit(p, exit))
	}}
	ctx, client := connectRelay(t, h, g)
	s := launchRelay(t, ctx, client, h.process.Terminal)
	if event := receiveRelay(t, s); event.GetStarted().GetProcessId() != h.process.ProcessId {
		t.Fatalf("start: %v", event)
	}
	for _, want := range outputs {
		if event := receiveRelay(t, s); !proto.Equal(want, event.GetOutput()) {
			t.Fatalf("want %v, got %v", want, event)
		}
	}
	if event := receiveRelay(t, s); !proto.Equal(event.GetExit(), exit) || h.starts.Load() != 1 {
		t.Fatalf("exit: %v, starts=%d", event, h.starts.Load())
	}
}

func TestRelayCommand(t *testing.T) {
	approved := &wire.Process{ContainerId: "container", ProcessId: "one", Args: []string{"tool", "a b"}, Environment: map[string]string{"MODE": "demo"}}
	h := &relayHost{process: proto.CloneOf(approved)}
	exit := &rpc.Exit{Status: &rpc.Exit_Code{Code: 23}}
	g := &relayGuest{execute: func(p *wire.Process, stream wire.Guest_ExecuteServer) error {
		got := proto.CloneOf(p)
		got.Operation = nil
		if !proto.Equal(got, approved) {
			t.Errorf("unexpected process: %v", got)
		}
		if err := stream.Send(relayStarted(p)); err != nil {
			return err
		}
		return stream.Send(relayExit(p, exit))
	}}
	ctx, client := connectRelay(t, h, g)
	s := launchRelay(t, ctx, client, h.process.Terminal)
	if event := receiveRelay(t, s); !proto.Equal(event.GetStarted(), &rpc.Started{ProcessId: "one"}) || h.starts.Load() != 1 {
		t.Fatalf("start: %v, tracked %d times", event, h.starts.Load())
	}
	if event := receiveRelay(t, s); !proto.Equal(event.GetExit(), exit) {
		t.Fatalf("exit: %v", event)
	}
	if event, err := s.Recv(); err != io.EOF || g.calls.Load() != 1 || g.acks.Load() != 1 {
		t.Fatalf("end: %v, %v; calls=%d ACKs=%d", event, err, g.calls.Load(), g.acks.Load())
	}
}
