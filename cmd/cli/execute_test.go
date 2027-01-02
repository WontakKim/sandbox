package main

import (
	"bytes"
	"errors"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto"
	"sbx/proto/host"
)

type runner struct {
	host.UnimplementedHostServer
	calls   atomic.Int32
	respond func(host.Host_ExecuteServer, *host.Launch) error
}

func (r *runner) Execute(s host.Host_ExecuteServer) error {
	r.calls.Add(1)
	request, err := s.Recv()
	if err != nil {
		return err
	}
	launch := request.GetLaunch()
	if launch.GetOperationId() == "" || !filepath.IsAbs(launch.Workspace) {
		return errors.New("no launch or operation ID")
	}
	return r.respond(s, launch)
}

func launchCLI(t *testing.T, r *runner, verb string, args ...string) *exec.Cmd {
	t.Helper()
	cmd := cli(t, verb, "-w")
	cmd.Args = append(cmd.Args, cmd.Dir)
	cmd.Args = append(cmd.Args, args...)
	sibling(t, cmd, peer(t, r, "project"))
	return cmd
}

func started(s host.Host_ExecuteServer) error {
	return s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Started{Started: &rpc.Started{ProcessId: "job"}}})
}

func exited(s host.Host_ExecuteServer, exit *rpc.Exit) error {
	return s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Exit{Exit: exit}})
}

func output(s host.Host_ExecuteServer, data []byte) error {
	return s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Output{Output: &rpc.Output{Data: &rpc.Output_Stdout{Stdout: data}}}})
}

func TestPipedExecution(t *testing.T) {
	input := bytes.Repeat([]byte{0, 255, 3, 4}, 32768)
	r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
		if l.Command != host.Launch_EXEC || l.Image != "ruby" || !slices.Equal(l.Args, []string{"ruby", "private", "--help", ""}) || l.Terminal != nil {
			return errors.New("wrong command or terminal mode")
		}
		if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Environment{Environment: &host.EnvironmentRequest{Names: []string{"MODE", "EMPTY", "UNSET", "SSH_AUTH_SOCK"}}}}); err != nil {
			return err
		}
		env, err := s.Recv()
		if err != nil || !maps.Equal(env.GetEnvironment().GetValues(), map[string]string{"MODE": "a b", "EMPTY": "", "SSH_AUTH_SOCK": "/test/agent"}) {
			return errors.New("unexpected environment or premature stdin")
		}
		if err := started(s); err != nil {
			return err
		}
		var received bytes.Buffer
		for {
			msg, err := s.Recv()
			if err != nil {
				return err
			}
			if msg.GetInput().GetEof() != nil {
				break
			}
			received.Write(msg.GetInput().GetStdin())
		}
		if !bytes.Equal(received.Bytes(), input) {
			return errors.New("missing input")
		}
		if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Output{Output: &rpc.Output{Data: &rpc.Output_Stderr{Stderr: []byte("error\x1b")}}}}); err != nil {
			return err
		}
		if err := output(s, input); err != nil {
			return err
		}
		return exited(s, &rpc.Exit{Status: &rpc.Exit_Code{Code: 37}})
	}}
	cmd := launchCLI(t, r, "exec", "--image", "ruby", "--", "ruby", "private", "--help", "")
	cmd.Env = append(cmd.Env, "MODE=a b", "EMPTY=", "SSH_AUTH_SOCK=/test/agent")
	cmd.Stdin = bytes.NewReader(input)
	out, diag := checkCLI(t, cmd, 37)
	if out != string(input) || diag != "error\x1b" || r.calls.Load() != 1 {
		t.Fatalf("%d bytes, %q, calls=%d", len(out), diag, r.calls.Load())
	}
	args, err := os.ReadFile(filepath.Join(cmd.Dir, "args"))
	if err != nil || string(args) != "--workspace\n"+cmd.Dir+"\n" {
		t.Fatalf("startup argv %q, %v", args, err)
	}
}

func TestExecutionResult(t *testing.T) {
	for _, tc := range []struct {
		name       string
		exit       *rpc.Exit
		code       int
		diagnostic string
	}{
		{"zero", &rpc.Exit{Status: &rpc.Exit_Code{}}, 0, ""},
		{"one", &rpc.Exit{Status: &rpc.Exit_Code{Code: 1}}, 1, ""},
		{"signal", &rpc.Exit{Status: &rpc.Exit_Signal{Signal: 15}}, 143, ""},
		{"failed", &rpc.Exit{Status: &rpc.Exit_Failure{Failure: "tool unavailable"}}, 1, "tool unavailable"},
		{"invalid", &rpc.Exit{Status: &rpc.Exit_Code{Code: 256}}, 1, "invalid"},
		{"unknown", nil, 1, "not confirmed"},
		{"transport loss", nil, 1, "not confirmed"},
		{"before start", &rpc.Exit{Status: &rpc.Exit_Code{}}, 1, "invalid"},
		{"early output", nil, 1, "invalid"},
		{"second start", nil, 1, "invalid"},
		{"late environment", nil, 1, "invalid"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
				if l.Command != host.Launch_RUN || !l.NoConfig {
					return errors.New("incorrect run request")
				}
				switch tc.name {
				case "early output":
					return output(s, []byte("spoofed prompt"))
				case "failed", "before start":
					return exited(s, tc.exit)
				}
				if err := started(s); err != nil {
					return err
				}
				switch tc.name {
				case "second start":
					return started(s)
				case "late environment":
					return s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Environment{Environment: &host.EnvironmentRequest{Names: []string{"DO_NOT_SHARE"}}}})
				case "transport loss":
					return status.Error(codes.Unavailable, "connection lost")
				case "unknown":
					return nil
				}
				return exited(s, tc.exit)
			}}
			out, diag := checkCLI(t, launchCLI(t, r, "run", "--no-config"), tc.code)
			if r.calls.Load() != 1 || out != "" || !strings.Contains(diag, tc.diagnostic) || tc.diagnostic == "" && diag != "" {
				t.Fatalf("%q %q calls=%d", out, diag, r.calls.Load())
			}
		})
	}
}
