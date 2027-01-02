package workspace

import (
	"context"
	"crypto/rand"
	"path"
	"strings"
	"sync"
	"time"
	"unicode"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/host/state"
	"sbx/proto/host"
)

type localWorkspace struct {
	store      *state.Store
	owner      *state.Owner
	onShutdown func()

	mu         sync.Mutex
	gate       state.Gate
	stopping   bool
	operations map[string]bool
	launches   map[*admission]*host.Process
	workspace  *host.Workspace
}

// onShutdown signals the service to drain. It must not wait for RPCs to return.
func newLocalWorkspace(store *state.Store, owner *state.Owner, onShutdown func()) *localWorkspace {
	w := owner.Record().Workspace
	return &localWorkspace{
		store: store, owner: owner, onShutdown: onShutdown,
		workspace:  &host.Workspace{Id: w.ID, Path: w.Path, Status: "starting"},
		operations: make(map[string]bool), launches: make(map[*admission]*host.Process),
	}
}

func (l *localWorkspace) claimLocked(ctx context.Context, id string) error {
	if l.stopping {
		return status.Error(codes.FailedPrecondition, "workspace is stopping")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if id == "" || len(id) > 256 || strings.ContainsRune(id, 0) {
		return status.Error(codes.InvalidArgument, "invalid operation ID")
	}
	if l.operations[id] {
		return status.Error(codes.AlreadyExists, "operation already received; check sbx ls and sbx ps")
	}
	l.operations[id] = true
	return nil
}

type admission struct {
	local   *localWorkspace
	id      string
	ctx     context.Context
	cancel  context.CancelFunc
	release func() bool
}

func (l *localWorkspace) begin(ctx context.Context, operationID string) (*admission, error) {
	l.mu.Lock()
	release, err := l.gate.Begin()
	if err != nil {
		l.mu.Unlock()
		return nil, err
	}
	ctx, cancel := context.WithCancel(ctx)
	a := &admission{l, rand.Text(), ctx, cancel, release}
	if err := l.claimLocked(ctx, operationID); err != nil {
		l.mu.Unlock()
		a.finish()
		return nil, err
	}
	l.launches[a] = nil
	l.mu.Unlock()
	return a, nil
}

// Call synchronously on verified Started, with argv[0] only.
func (a *admission) started(image, executable string, isolated bool) {
	l := a.local
	l.mu.Lock()
	defer l.mu.Unlock()
	if process, ok := l.launches[a]; !ok || process != nil || l.stopping {
		return
	}
	if !imageFilter.MatchString(image) {
		image = ""
	}
	name := path.Base(executable)
	if strings.ContainsFunc(name, func(r rune) bool { return r == ' ' || !unicode.IsPrint(r) }) {
		name = ""
	}
	l.launches[a] = &host.Process{
		WorkspaceId: l.workspace.Id, Id: a.id, Image: image, Command: strings.Clone(name),
		Isolated: isolated, Status: "running", StartedUnix: time.Now().Unix(),
	}
}

func (a *admission) countOtherProcesses() uint32 {
	l := a.local
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.stopping || l.launches[a] == nil {
		return 0
	}
	var count uint32
	for peer, process := range l.launches {
		if peer != a && process != nil {
			count++
		}
	}
	return count
}

func (a *admission) finish() {
	l := a.local
	l.mu.Lock()
	delete(l.launches, a)
	last := a.release() && !l.stopping
	if last {
		l.stopping = true
	}
	l.mu.Unlock()
	a.cancel()
	if last {
		l.onShutdown()
	}
}

// Gate.Stop fences new launches, but a pending RPC may need the shutdown
// signal itself to unblock a consent read or a final write.
func (l *localWorkspace) shutdown() {
	l.mu.Lock()
	if l.stopping {
		l.mu.Unlock()
		return
	}
	l.shutdownLocked()
	l.mu.Unlock()
	l.onShutdown()
}

func (l *localWorkspace) shutdownLocked() {
	l.gate.Stop()
	l.stopping = true
	for a := range l.launches {
		a.cancel()
	}
}
