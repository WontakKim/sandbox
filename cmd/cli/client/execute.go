package client

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"unicode/utf8"

	"sbx/cmd/cli/terminal"
	"sbx/proto"
	"sbx/proto/host"
)

var variableName = regexp.MustCompile(`^[a-zA-Z_][a-zA-Z0-9_]*$`)

func environment(names []string) (*host.ExecuteRequest, error) {
	values := make(map[string]string)
	for _, name := range names {
		if !variableName.MatchString(name) {
			return nil, errors.New("invalid environment variable request")
		}
		if v, ok := os.LookupEnv(name); ok {
			if !utf8.ValidString(v) {
				return nil, errors.New("requested environment value is not UTF-8")
			}
			values[name] = v
		}
	}
	return &host.ExecuteRequest{Frame: &host.ExecuteRequest_Environment{Environment: &host.EnvironmentValues{Values: values}}}, nil
}

var invalidEvent = errors.New("invalid execution reply from sbx-host")

func Execute(ctx context.Context, peer host.HostClient, launch *host.Launch, signals *terminal.Signals) (code int, result error) {
	window, err := terminal.Window()
	if err != nil {
		return 1, err
	}
	launch.Terminal = window
	ctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	stream, err := peer.Execute(ctx)
	if err != nil {
		return 1, err
	}
	err = stream.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Launch{Launch: launch}})
	if err != nil && err != io.EOF {
		return 1, err
	}
	interactive := terminal.IsInteractive(launch)
	progress := launchProgress{Progress: terminal.Progress{Out: os.Stderr}}
	interrupt := func() { progress.interrupt(ctx, result) }
	defer interrupt()
	var started, partialLine bool
	var notices []string
	var otherProcessCount uint32
	reply := func(d *host.Decision) error {
		return stream.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Decision{Decision: d}})
	}
	for {
		var event *host.ExecuteEvent
		if started {
			event, err = stream.Recv()
		} else {
			event, err = receive(ctx, stream.Recv, reply, len(launch.Forward) == 0 && len(launch.Reverse) == 0, interrupt)
		}
		if err != nil {
			if cause := context.Cause(ctx); cause != nil {
				return 1, cause
			}
			if isUnconfirmed(err) {
				return 1, errors.New("command result not confirmed; check sbx ps before trying again")
			}
			return 1, err
		}
		switch frame := event.Frame.(type) {
		case *host.ExecuteEvent_Environment:
			if started {
				return 1, invalidEvent
			}
			reply, err := environment(frame.Environment.Names)
			if err != nil {
				return 1, err
			}
			if err = stream.Send(reply); err != nil && err != io.EOF {
				return 1, err
			}
		case *host.ExecuteEvent_Started:
			if started || frame.Started.ProcessId == "" {
				return 1, invalidEvent
			}
			if progress.ready && ctx.Err() == nil {
				progress.Finish("Workspace ready", true)
			} else {
				interrupt()
			}
			restore, err := signals.Start(window)
			if err != nil {
				return 1, err
			}
			if restore != nil {
				defer func() {
					if err := restore(); err != nil {
						if code == 0 {
							code = 1
						}
						result = errors.Join(result, fmt.Errorf("cannot restore terminal: %w", err))
					}
					if interactive {
						finishSession(partialLine, notices, result == nil, otherProcessCount)
					}
				}()
			}
			if ctx.Err() == nil {
				terminal.ClearForGuest(launch)
			}
			started = true
			done := make(chan struct{})
			go func() {
				defer close(done)
				err := signals.Forward(ctx, window, func(input *rpc.Input) error {
					return stream.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Input{Input: input}})
				})
				// gRPC reports the authoritative outcome through Recv, even if Send returns EOF.
				if err != nil && err != io.EOF {
					cancel(err)
				}
			}()
			defer func() { cancel(nil); <-done }()
		case *host.ExecuteEvent_Output:
			if !started {
				return 1, invalidEvent
			}
			var out *os.File
			var data []byte
			switch output := frame.Output.Data.(type) {
			case *rpc.Output_Stdout:
				out, data = os.Stdout, output.Stdout
			case *rpc.Output_Stderr:
				out, data = os.Stderr, output.Stderr
			default:
				return 1, invalidEvent
			}
			if _, err := out.Write(data); err != nil {
				return 1, err
			}
			if len(data) > 0 {
				partialLine = data[len(data)-1] != '\n'
			}
		case *host.ExecuteEvent_BuildProgress:
			if started || progress.workspace || interactive && !updateBuild(&progress.Progress, frame.BuildProgress, false) {
				return 1, invalidEvent
			}
		case *host.ExecuteEvent_WorkspaceProgress:
			if started || interactive && !progress.updateWorkspace(frame.WorkspaceProgress, launch.Isolated) {
				return 1, invalidEvent
			}
		case *host.ExecuteEvent_Progress:
			if started && interactive {
				// The Host sends cleanup and result warnings before Exit, while
				// the Guest still owns the terminal.
				notices = append(notices, frame.Progress)
			} else {
				progress.Notice(frame.Progress)
			}
		case *host.ExecuteEvent_Exit:
			if !frame.Exit.IsValid() {
				return 1, invalidEvent
			}
			if failure := frame.Exit.GetFailure(); failure != "" {
				return 1, errors.New(failure)
			}
			if !started {
				return 1, invalidEvent
			}
			otherProcessCount = event.OtherProcessCount
			if sig := frame.Exit.GetSignal(); sig != 0 {
				return 128 + int(sig), nil
			}
			return int(frame.Exit.GetCode()), nil
		default:
			return 1, invalidEvent
		}
	}
}
