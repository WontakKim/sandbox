package state

import (
	"errors"
	"sync"
)

// A Gate counts pending launches and active processes together. Begin before
// setup and call the returned function on failure or after process cleanup.
// Exactly one caller (including Stop) gets true and must shut down the Host.
type Gate struct {
	mu       sync.Mutex
	active   int
	stopping bool
}

func (g *Gate) Begin() (finish func() bool, err error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.stopping {
		return nil, errors.New("workspace is stopping")
	}
	finished := false
	g.active++
	return func() bool {
		g.mu.Lock()
		defer g.mu.Unlock()
		if finished {
			return false
		}
		finished = true
		g.active--
		if g.active > 0 {
			return false
		}
		g.stopping = true
		return true
	}, nil
}

func (g *Gate) Stop() bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	idle := !g.stopping && g.active == 0
	g.stopping = true
	return idle
}
