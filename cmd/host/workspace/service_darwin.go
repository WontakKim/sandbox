package workspace

import (
	"context"
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"sync"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/host/image"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
	wire "sbx/proto/guest"
	"sbx/proto/host"
)

type service struct {
	host.UnimplementedHostServer
	home, dir  string
	peers      Peers
	local      *localWorkspace
	install    installation
	installErr error
	lifetime   context.Context
	start      sync.Once
	startErr   error
	active     *request
	boot       runtimeBoot
}

// Serve owns the startup pipe and any elected run until the endpoint drains.
// A management request or a join never acquires a second runtime.
func Serve(ctx context.Context, home, dir, project string, pipe *os.File) error {
	ctx, stop := context.WithCancel(ctx)
	defer stop()
	store, err := state.Open(home)
	s := &service{home: home, dir: dir, peers: Peers{Store: store, Detached: vm.Detached}, lifetime: ctx}
	if err == nil && project != "" {
		// Missing assets block execution, not diagnosis or shutdown.
		s.install, s.installErr = inspectInstallation(dir)
	}
	startup := Startup{Home: home, Workspace: project, Pipe: pipe, Peers: s.peers, Handler: func(owner *state.Owner) host.HostServer {
		if owner != nil {
			s.local = newLocalWorkspace(store, owner, stop)
		}
		return s
	}}
	owner, err := startup.Serve(ctx)
	if owner == nil {
		return err
	}
	s.local.shutdown()
	var closeMachine func() error
	if s.boot.machine != nil {
		closeMachine = s.boot.machine.Close
	}
	return errors.Join(err, s.boot.finish(owner, closeMachine, vm.Detached))
}

func (s *service) Execute(stream host.Host_ExecuteServer) error {
	frame, err := stream.Recv()
	if err != nil {
		return err
	}
	l := frame.GetLaunch()
	if l == nil || s.local == nil {
		return status.Error(codes.InvalidArgument, "expected a workspace launch")
	}
	a, err := s.local.begin(stream.Context(), l.OperationId)
	if err != nil {
		return err
	}
	defer a.finish()
	if !knownRequest(frame.ProtoReflect()) {
		return status.Error(codes.InvalidArgument, "invalid launch fields")
	}
	if s.installErr != nil {
		return failure(s.installErr, "Cannot verify the sbx installation. Check the installed files.")
	}
	w := s.local.owner.Record().Workspace
	if err := s.install.preflight(w, nil); err != nil {
		return failure(err, "Check the sbx installation and choose a project outside the installation and private control directories.")
	}
	r, err := resolveLaunch(s.home, s.peers.Store, w, l, stream)
	if err != nil {
		return failure(err, "Launch not approved or settings unavailable. Check the project, settings and selected image.")
	}
	if err := a.ctx.Err(); err != nil {
		return err
	}
	auth, err := r.captureAuthority(s.home)
	if err != nil {
		return failure(err, "Cannot verify the selected image or access. Check the Containerfile, settings and permissions.")
	}
	job := command{admission: a, authority: auth, install: s.install}
	lease, err := s.prepare(&job)
	if err != nil {
		return err
	}
	return job.execute(s.boot.client, s.boot.machine.Identity, lease, func() error { return s.checkJoin(r) })
}

func (s *service) prepare(job *command) (_ *containerLease, err error) {
	ctx, auth := job.admission.ctx, job.authority
	pin, err := s.resolveImage(ctx, auth)
	if err != nil {
		if auth.definition == nil {
			name := auth.request.plan.Image
			return nil, failure(err, "Cannot verify the selected global image. Check sbx images and review ~/.sbx/images/global/"+name+"/Containerfile. Run sbx build "+name+" to publish it.")
		}
		return nil, failure(err, "Cannot resolve the selected image. Check sbx images, build inputs and permissions.")
	}
	defer pin.Close()
	r := auth.request
	job.access, job.process, err = r.prepareProcess(pin.Config.Config)
	if err != nil {
		return nil, failure(err, "Cannot prepare the command. Check the image, environment and approved Host access.")
	}
	if err := auth.checkAccess(ctx, s.install, job.access); err != nil {
		return nil, failure(err, "Cannot verify project or Host access. Review the project and its permissions.")
	}
	if err := s.mount(job, pin); err != nil {
		return nil, err
	}
	if err := pin.Close(); err != nil {
		return nil, failure(err, "Cannot release image storage. Check sbx images.")
	}
	if err := auth.checkAccess(ctx, s.install, job.access); err != nil {
		return nil, failure(err, "Project or Host access changed during setup. Review permissions.")
	}
	lease, err := s.boot.containers.acquire(ctx, r, job.access, pin.Manifest.Digest, auth.hostCAs)
	if err != nil {
		return nil, failure(err, "Cannot confirm container setup. Check sbx ls and the approved Host paths.")
	}
	return lease, nil
}

func (s *service) checkJoin(r *request) error {
	if !s.active.compatible(s.home, r) {
		return status.Error(codes.FailedPrecondition, "Workspace permissions or network settings differ. Review sbx ls and the active workspace settings.")
	}
	if err := s.health(); err != nil {
		return failure(err, "Workspace networking or the Guest is unavailable. Check sbx ls.")
	}
	return nil
}

func (s *service) mount(job *command, pin *image.Pin) (err error) {
	ctx, auth := job.admission.ctx, job.authority
	// A runtime clone outlives its prepared cache. A mount is recorded
	// only after this boot has published its immutable network policy.
	if outcome, ok := s.boot.mounts.Load(pin.Manifest.Digest); ok {
		if err := s.checkJoin(auth.request); err != nil {
			return err
		}
		if err := outcome.(func() error)(); err != nil {
			return failure(err, "Cannot confirm the image mount. Check sbx ls and sbx images.")
		}
		return nil
	}
	images, err := image.Open(filepath.Join(s.home, ".sbx"))
	if err != nil {
		return failure(err, "Cannot open image storage. Check ~/.sbx permissions.")
	}
	prepared, err := images.Prepare(ctx, pin, s.peers.Store, filepath.Join(s.dir, "system"), func() (func(), error) {
		release, err := auth.fence(ctx)
		if err != nil {
			return nil, err
		}
		if err := auth.recheck(ctx); err != nil {
			release()
			return nil, err
		}
		return release, nil
	})
	if err != nil {
		return failure(err, "Could not prepare the image. Check available disk space, storage and permissions.")
	}
	defer func() {
		if closeErr := prepared.Close(); err == nil && closeErr != nil {
			err = failure(closeErr, "Could not release the prepared cache.")
		}
	}()
	if err := auth.checkAccess(ctx, s.install, job.access); err != nil {
		return failure(err, "Project or Host access changed during preparation.")
	}
	r := auth.request
	s.start.Do(func() { s.startErr = s.startRuntime(r) })
	if s.startErr != nil {
		return failure(s.startErr, "Unable to start the workspace. Check the installation, available disk space and sbx ls.")
	}
	if err := s.checkJoin(r); err != nil {
		return err
	}
	if err := auth.checkAccess(ctx, s.install, job.access); err != nil {
		return failure(err, "Project or Host access changed during startup.")
	}
	err = s.boot.mount(pin.Manifest.Digest, func() error {
		ctx, cancel := context.WithTimeout(ctx, time.Minute)
		defer cancel()
		return prepared.Mount(ctx, s.local.owner, s.boot.client)
	})
	if err != nil {
		return failure(err, "Cannot confirm the image mount. Check sbx ls and sbx images.")
	}
	return nil
}

func (s *service) startRuntime(r *request) error {
	// Boot belongs to the workspace, not the first CLI's connection.
	ctx, cancel := context.WithTimeout(s.lifetime, time.Minute)
	defer cancel()
	o := s.local.owner
	disk, err := o.CreateDisk(ctx, storage.RuntimeSize(vm.RuntimeMemory), 64<<20)
	if err != nil {
		return err
	}
	record := o.Record()
	policy := r.policy()
	m, err := vm.Start(ctx, vm.Config{SystemDir: filepath.Join(s.dir, "system"), Mode: wire.Mode_RUNTIME, RunID: record.RunID, Disk: disk, Kind: wire.Disk_NEW, Workspace: &record, Policy: &policy})
	if err != nil {
		return err
	}
	go watchRuntime(s.local, m.Done())
	if err := s.boot.configure(ctx, s.local, m); err != nil {
		return err
	}
	if len(policy.Forward) > 0 {
		if err := m.Gateway.StartForwarding(s.boot.client, func(error) { slog.Warn("Workspace port forwarding interrupted") }); err != nil {
			return err
		}
	}
	if err := s.health(); err != nil {
		return err
	}
	s.active = &request{plan: r.plan, launch: &host.Launch{Forward: r.launch.Forward, Reverse: r.launch.Reverse, NoConfig: r.launch.NoConfig}}
	s.local.running(policy)
	return nil
}

func (s *service) health() error {
	m := s.boot.machine
	select {
	case <-m.Done():
		return errors.New("workspace stopped")
	default:
		return m.Gateway.ForwardError()
	}
}
