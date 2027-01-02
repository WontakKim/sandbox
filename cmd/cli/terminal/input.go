package terminal

import (
	"context"
	"errors"
	"os"
	"os/signal"
	"sync/atomic"
	"syscall"

	"golang.org/x/sys/unix"
	"golang.org/x/term"

	"sbx/proto"
)

type Interrupted syscall.Signal

func (s Interrupted) Error() string { return syscall.Signal(s).String() }

type Signals struct {
	active  atomic.Bool
	forward chan syscall.Signal
}

// Until Started, the CLI has no confirmed command to signal. Interrupt the
// pending RPC instead, even though the guest command may already be running.
func Watch(parent context.Context) (context.Context, *Signals) {
	ctx, cancel := context.WithCancelCause(parent)
	incoming := make(chan os.Signal, 8)
	signal.Notify(incoming, syscall.SIGINT, syscall.SIGQUIT, syscall.SIGTERM, syscall.SIGHUP, syscall.SIGWINCH)
	s := &Signals{forward: make(chan syscall.Signal, 8)}
	go func() {
		defer signal.Stop(incoming)
		defer cancel(nil)
		for {
			select {
			case <-ctx.Done():
				return
			case received := <-incoming:
				sig := received.(syscall.Signal)
				if !s.active.Load() {
					if sig == syscall.SIGWINCH {
						continue
					}
					cancel(Interrupted(sig))
					return
				}
				select {
				case s.forward <- sig:
				case <-ctx.Done():
					return
				}
			}
		}
	}()
	return ctx, s
}

func Window() (*rpc.Window, error) {
	if !term.IsTerminal(int(os.Stdin.Fd())) || !term.IsTerminal(int(os.Stdout.Fd())) {
		return nil, nil
	}
	columns, rows, err := term.GetSize(int(os.Stdin.Fd()))
	if err != nil {
		return nil, err
	}
	// A newly opened pseudo-terminal may have no dimensions yet.
	if rows == 0 || columns == 0 {
		rows, columns = 24, 80
	}
	return &rpc.Window{Rows: uint32(rows), Columns: uint32(columns)}, nil
}

func (s *Signals) Start(window *rpc.Window) (restore func() error, err error) {
	if window == nil {
		s.active.Store(true)
		return nil, nil
	}
	fd := int(os.Stdin.Fd())
	state, err := term.MakeRaw(fd)
	if err != nil {
		return nil, err
	}
	s.active.Store(true)
	return func() error { return term.Restore(fd, state) }, nil
}

func (s *Signals) Forward(ctx context.Context, window *rpc.Window, send func(*rpc.Input) error) error {
	eof := false
	// The terminal may have changed size while the Host was preparing the image.
	initial := window != nil
	for ctx.Err() == nil {
		var sig syscall.Signal
		if initial {
			sig = syscall.SIGWINCH
			initial = false
		} else if eof {
			select {
			case <-ctx.Done():
				return ctx.Err()
			case sig = <-s.forward:
			}
		} else {
			select {
			case sig = <-s.forward:
			default:
			}
		}
		switch sig {
		case syscall.SIGWINCH:
			if window == nil {
				continue
			}
			current, err := Window()
			if err != nil {
				return err
			}
			if current == nil {
				return errors.New("terminal disconnected")
			}
			if current.Rows == window.Rows && current.Columns == window.Columns {
				continue
			}
			window = current
			if err := send(&rpc.Input{Data: &rpc.Input_Resize{Resize: current}}); err != nil {
				return err
			}
		case 0:
			ready, err := pollInput()
			if err != nil {
				return err
			}
			if !ready || ctx.Err() != nil {
				continue
			}
			data := make([]byte, 32<<10)
			n, err := unix.Read(int(os.Stdin.Fd()), data)
			if err == unix.EINTR || err == unix.EAGAIN {
				continue
			}
			if err != nil {
				return err
			}
			if n == 0 {
				if window != nil {
					return errors.New("terminal disconnected")
				}
				eof = true
				if err := send(&rpc.Input{Data: &rpc.Input_Eof{Eof: &rpc.Empty{}}}); err != nil {
					return err
				}
			} else if err := send(&rpc.Input{Data: &rpc.Input_Stdin{Stdin: data[:n]}}); err != nil {
				return err
			}
		default:
			// HUP, INT, QUIT and TERM have the same numbers on Darwin and Linux.
			if err := send(&rpc.Input{Data: &rpc.Input_Signal{Signal: uint32(sig)}}); err != nil {
				return err
			}
		}
	}
	return ctx.Err()
}
