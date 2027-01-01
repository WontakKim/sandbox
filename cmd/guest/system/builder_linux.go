package system

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"os"
	"os/exec"
	"syscall"
	"time"

	"github.com/mdlayher/vsock"

	"sbx/cmd/guest/bootstrap"
)

func relay(l net.Listener, dial func(context.Context) (duplex, error)) func() {
	ctx, cancel := context.WithCancel(context.Background())
	go func() {
		for {
			peer, err := l.Accept()
			if err != nil {
				if ctx.Err() == nil {
					log.Printf("relay listener stopped: %v", err)
				}
				return
			}
			go func() {
				defer peer.Close()
				limit, stop := context.WithTimeout(ctx, 5*time.Second)
				defer stop()
				target, err := dial(limit)
				if err != nil {
					log.Printf("relay connection failed: %v", err)
					return
				}
				defer target.Close()
				if err := bridge(ctx, peer.(duplex), target); err != nil && ctx.Err() == nil {
					log.Printf("relay closed: %v", err)
				}
			}()
		}
	}()
	return func() { cancel(); l.Close() }
}

type builder struct {
	exit       workerExit
	cmd        *exec.Cmd
	done       chan error
	closeRelay func()
}

func startBuilder(ctx context.Context) (*builder, error) {
	cmd := exec.Command("/opt/buildkitd", bootstrap.BuilderArgs()...)
	cmd.Env = []string{"PATH=/opt:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME=/run", "TMPDIR=/tmp"}
	l, err := vsock.Listen(builderPort, nil)
	if err != nil {
		return nil, err
	}
	b := &builder{cmd: cmd, done: make(chan error, 1)}
	cmd.Stderr = &b.exit
	if err := cmd.Start(); err != nil {
		l.Close()
		return nil, err
	}
	go func() { b.done <- cmd.Wait() }()
	timer := time.NewTimer(15 * time.Second)
	defer timer.Stop()
	for {
		if st, err := os.Stat(bootstrap.WorkerSocket); err == nil && st.Mode()&os.ModeSocket != 0 {
			break
		}
		select {
		case err := <-b.done:
			l.Close()
			return nil, fmt.Errorf("build worker exited before readiness: %v", err)
		case <-time.After(10 * time.Millisecond):
			continue
		case <-timer.C:
		case <-ctx.Done():
		}
		l.Close()
		cmd.Process.Kill()
		<-b.done
		return nil, errors.New("build worker did not become ready")
	}
	b.closeRelay = relay(hostListener{l}, func(ctx context.Context) (duplex, error) {
		c, err := new(net.Dialer).DialContext(ctx, "unix", bootstrap.WorkerSocket)
		if err != nil {
			return nil, err
		}
		return c.(*net.UnixConn), nil
	})
	return b, nil
}

func (b *builder) stop() error {
	b.closeRelay()
	err := b.exit.stop(b.done, func() error { return b.cmd.Process.Signal(syscall.SIGTERM) })
	if err == workerTimeout {
		b.cmd.Process.Kill()
		<-b.done
	}
	return err
}
