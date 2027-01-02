package system

import (
	"bytes"
	"errors"
	"os/exec"
	"time"
)

// BuildKit reports a requested SIGTERM with exit code 1. Keep only a bounded
// diagnostic tail in memory, never in the console or an RPC response.
type workerExit struct{ tail []byte }

func (w *workerExit) Write(p []byte) (int, error) {
	const limit = 4096
	n := len(p)
	if n > limit {
		p = p[n-limit:]
	}
	if discard := len(w.tail) + len(p) - limit; discard > 0 {
		w.tail = w.tail[discard:]
	}
	w.tail = append(w.tail, p...)
	return n, nil
}

var workerTimeout = errors.New("build worker shutdown timed out")

func (w *workerExit) stop(done <-chan error, terminate func() error) error {
	select {
	case <-done:
		return errors.New("build worker exited prematurely")
	default:
	}
	if err := terminate(); err != nil {
		return err
	}
	select {
	case err := <-done:
		var exit *exec.ExitError
		if errors.As(err, &exit) && exit.ExitCode() == 1 && bytes.Contains(w.tail, []byte("stopping server")) &&
			bytes.Contains(w.tail, []byte("buildkitd: got SIGTERM/SIGINT, forcing shutdown")) &&
			!bytes.Contains(w.tail, []byte("skipping shutdown")) {
			return nil
		}
		return err
	case <-time.After(10 * time.Second):
		return workerTimeout
	}
}
