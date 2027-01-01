package process

import (
	"context"
	"errors"
	"io"
	"sync"
	"syscall"
	"time"

	"sbx/proto"
	"sbx/proto/guest"
)

func Status(status syscall.WaitStatus) *rpc.Exit {
	if status.Signaled() {
		return &rpc.Exit{Status: &rpc.Exit_Signal{Signal: uint32(status.Signal())}}
	}
	return &rpc.Exit{Status: &rpc.Exit_Code{Code: uint32(status.ExitStatus())}}
}

type Command struct {
	Stdout, Stderr io.Reader
	Input          func(*rpc.Input) error
	Wait           func() (*rpc.Exit, error)
	Kill, Clean    func() error
}

type chunk struct {
	data *rpc.Output
	err  error
}

func read(ctx context.Context, r io.Reader, stderr bool, out chan<- chunk) {
	for {
		b := make([]byte, 32<<10)
		n, err := r.Read(b)
		var data *rpc.Output
		if n > 0 {
			data = &rpc.Output{Data: &rpc.Output_Stdout{Stdout: b[:n]}}
			if stderr {
				data.Data = &rpc.Output_Stderr{Stderr: b[:n]}
			}
		}
		select {
		case out <- chunk{data, err}:
		case <-ctx.Done():
			return
		}
		if err != nil {
			return
		}
	}
}

func (c *Command) input(ctx context.Context, s guest.Guest_ExecuteServer, failed chan<- error) {
	for {
		frame, err := s.Recv()
		if ctx.Err() != nil {
			return
		}
		if err == io.EOF {
			err = c.Input(&rpc.Input{Data: &rpc.Input_Eof{Eof: &rpc.Empty{}}})
			if err == nil {
				return
			}
		} else if err == nil {
			err = c.Input(frame.GetInput())
		}
		if err != nil {
			failed <- err
			return
		}
	}
}

// Stream owns the only sender. Keep reading after wait: a descendant may hold
// a writer until cgroup.kill, and the terminal may still have buffered bytes.
func (c *Command) Stream(ctx context.Context, id string, s guest.Guest_ExecuteServer) (*rpc.Exit, error) {
	ioCtx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var failure error
	canceled := ctx.Done()
	kill := sync.OnceFunc(func() { failure = errors.Join(failure, c.Kill()); canceled = nil })
	failed := make(chan error, 1)
	sendErr := s.Send(&guest.ExecuteEvent{Frame: &guest.ExecuteEvent_Started{Started: &rpc.Started{ProcessId: id}}})
	if sendErr == nil {
		go c.input(ioCtx, s, failed)
	} else {
		kill()
	}
	out := make(chan chunk)
	readers := 1
	go read(ioCtx, c.Stdout, false, out)
	if c.Stderr != nil {
		readers++
		go read(ioCtx, c.Stderr, true, out)
	}
	var exit *rpc.Exit
	var waitErr error
	done := make(chan struct{})
	go func() { exit, waitErr = c.Wait(); close(done) }()
	var drain <-chan time.Time
	for readers > 0 || done != nil {
		select {
		case <-canceled:
			kill()
		case err := <-failed:
			if done != nil {
				if ctx.Err() == nil {
					failure = errors.Join(failure, err)
				}
				kill()
			}
		case <-done:
			done = nil
			canceled = nil
			failure = errors.Join(failure, waitErr, c.Clean())
			drain = time.After(5 * time.Second)
		case <-drain:
			return nil, errors.New("process output did not close after cleanup")
		case b := <-out:
			if b.data != nil && sendErr == nil {
				sendErr = s.Send(&guest.ExecuteEvent{Frame: &guest.ExecuteEvent_Output{Output: b.data}})
				if sendErr != nil && done != nil {
					kill()
				}
			}
			if b.err != nil {
				readers--
				if b.err != io.EOF {
					failure = errors.Join(failure, b.err)
					if done != nil {
						kill()
					}
				}
			}
		}
	}
	return exit, failure
}
