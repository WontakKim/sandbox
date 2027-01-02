package system

import (
	"context"
	"errors"
	"sync"

	"sbx/cmd/guest/bootstrap"
	"sbx/cmd/guest/image"
	"sbx/cmd/guest/share"
	"sbx/proto"
	"sbx/proto/guest"
)

type machine interface {
	configure(context.Context, *guest.Configure) error
	prepare(context.Context, *guest.Prepare) error
	mountImage(*guest.MountImage) error
	create(*guest.CreateContainer, *share.Files) error
	execute(context.Context, *guest.Process, guest.Guest_ExecuteServer) (*rpc.Exit, error)
	listeners() ([]uint32, error)
	stop(string) error
	shutdown() error
}

type running struct {
	container string
	cancel    context.CancelFunc
	done      chan struct{}
}

type service struct {
	*results
	machine                             machine
	mode                                guest.Mode
	mu                                  sync.Mutex
	configured, ready, prepared, closed bool
	network                             *guest.Network
	parent                              bool
	images                              map[string]bool
	imageTags, grantTags                map[string]bool
	containers                          map[string]*share.Files
	pendingFiles                        sync.Map // Stream exit must not wait for a mount holding mu.
	processes                           map[string]running
}

func newService(mode guest.Mode, m machine) *service {
	return &service{
		results: newResults(), machine: m, mode: mode,
		images: map[string]bool{}, imageTags: map[string]bool{}, grantTags: map[string]bool{},
		containers: map[string]*share.Files{}, processes: map[string]running{},
	}
}

func (s *service) ShareFiles(stream guest.Guest_ShareFilesServer) error {
	files, err := share.Receive(stream)
	if err != nil {
		return err
	}
	defer files.Close()
	id := files.ContainerID()
	s.mu.Lock()
	_, active := s.containers[id]
	if s.mode != guest.Mode_RUNTIME || !s.ready || s.closed || active {
		s.mu.Unlock()
		return errors.New("cannot offer files to this container")
	}
	_, duplicate := s.pendingFiles.LoadOrStore(id, files)
	s.mu.Unlock()
	if duplicate {
		return errors.New("container already has a file offer")
	}
	defer s.pendingFiles.CompareAndDelete(id, files)
	return files.Serve()
}

func (s *service) Apply(ctx context.Context, r *guest.Mutation) (*guest.Result, error) {
	if err := s.begin(r.Operation); err != nil {
		return nil, err
	}
	return s.finish(r.Operation, nil, s.apply(ctx, r)), nil
}

func (s *service) apply(ctx context.Context, r *guest.Mutation) error {
	if action := r.GetStopProcess(); action != nil {
		s.mu.Lock()
		p, ok := s.processes[action.ProcessId]
		s.mu.Unlock()
		if !ok {
			return errors.New("process is not running")
		}
		p.cancel()
		select {
		case <-p.done:
			return nil
		case <-ctx.Done():
			return ctx.Err()
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return errors.New("guest is shutting down")
	}
	if r.GetShutdown() != nil {
		if len(s.containers) > 0 {
			return errors.New("stop containers before shutdown")
		}
		s.closed = true
		s.pendingFiles.Range(func(_, files any) bool {
			files.(*share.Files).Close()
			return true
		})
		return s.machine.shutdown()
	}
	if cfg := r.GetConfigure(); cfg != nil {
		if s.configured {
			return errors.New("guest already configured")
		}
		s.configured = true
		if err := s.machine.configure(ctx, cfg); err != nil {
			return err
		}
		s.ready = true
		s.network = cfg.Network
		s.parent = cfg.Disk.GetKind() == guest.Disk_PARENT
		return nil
	}
	if !s.ready {
		return errors.New("guest not configured")
	}
	switch a := r.Action.(type) {
	case *guest.Mutation_Prepare:
		p := a.Prepare
		if s.mode != guest.Mode_PREPARATION || s.prepared || !bootstrap.ValidID(p.Tag) ||
			!image.ValidDigest(p.ManifestDigest) || !s.parent && len(p.Layers) == 0 {
			return errors.New("invalid or repeated preparation")
		}
		s.prepared = true
		return s.machine.prepare(ctx, p)
	case *guest.Mutation_MountImage:
		p := a.MountImage
		if s.mode != guest.Mode_RUNTIME || s.grantTags[p.Tag] || !bootstrap.ValidID(p.Tag) ||
			!image.ValidDigest(p.ManifestDigest) || s.images[p.ManifestDigest] {
			return errors.New("invalid or repeated image mount")
		}
		s.imageTags[p.Tag] = true
		if err := s.machine.mountImage(p); err != nil {
			return err
		}
		s.images[p.ManifestDigest] = true
	case *guest.Mutation_CreateContainer:
		p := a.CreateContainer
		pending, _ := s.pendingFiles.LoadAndDelete(p.ContainerId)
		files, _ := pending.(*share.Files)
		if err := s.create(p, files); err != nil {
			files.Close()
			return err
		}
		s.containers[p.ContainerId] = files
	case *guest.Mutation_StopContainer:
		id := a.StopContainer.ContainerId
		files, active := s.containers[id]
		if !active {
			return errors.New("container not found")
		}
		for _, p := range s.processes {
			if p.container == id {
				return errors.New("container has active processes")
			}
		}
		if err := s.machine.stop(id); err != nil {
			return err
		}
		files.Close()
		delete(s.containers, id)
	default:
		return errors.New("invalid guest action")
	}
	return nil
}

func (s *service) create(p *guest.CreateContainer, files *share.Files) error {
	if _, active := s.containers[p.ContainerId]; !bootstrap.ValidID(p.ContainerId) || active || !s.images[p.ManifestDigest] {
		return errors.New("invalid container or image not mounted")
	}
	if !files.Matches(p.Mounts) {
		return errors.New("container files do not match the Host offer")
	}
	for _, m := range p.Mounts {
		if s.imageTags[m.GetTag()] {
			return errors.New("image source cannot be used as a workload grant")
		}
	}
	for _, m := range p.Mounts {
		if m.GetTag() != "" {
			s.grantTags[m.Tag] = true
		}
	}
	return s.machine.create(p, files)
}

func (s *service) Inventory(context.Context, *rpc.Empty) (*guest.InventoryReply, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	ports, err := s.machine.listeners()
	if err != nil {
		return nil, err
	}
	result := &guest.InventoryReply{ListeningForward: s.network.ListeningForwardPorts(ports)}
	for id := range s.containers {
		result.ContainerIds = append(result.ContainerIds, id)
	}
	for id, p := range s.processes {
		result.Processes = append(result.Processes, &guest.RunningProcess{ContainerId: p.container, ProcessId: id})
	}
	return result, nil
}

func (s *service) Execute(stream guest.Guest_ExecuteServer) error {
	request, err := stream.Recv()
	if err != nil {
		return err
	}
	p := request.GetProcess()
	if err := s.begin(p.Operation); err != nil {
		return err
	}
	exit, err := s.run(stream, p)
	result := s.finish(p.Operation, exit, err)
	return stream.Send(&guest.ExecuteEvent{Frame: &guest.ExecuteEvent_Result{Result: result}})
}

func (s *service) run(stream guest.Guest_ExecuteServer, p *guest.Process) (*rpc.Exit, error) {
	s.mu.Lock()
	files, active := s.containers[p.ContainerId]
	if !active || !files.Active() || !bootstrap.ValidID(p.ProcessId) || s.processes[p.ProcessId].cancel != nil {
		s.mu.Unlock()
		return nil, errors.New("invalid process or inactive container")
	}
	ctx, cancel := context.WithCancel(stream.Context())
	done := make(chan struct{})
	s.processes[p.ProcessId] = running{p.ContainerId, cancel, done}
	s.mu.Unlock()
	defer func() {
		cancel()
		s.mu.Lock()
		delete(s.processes, p.ProcessId)
		close(done)
		s.mu.Unlock()
	}()
	return s.machine.execute(ctx, p, stream)
}
