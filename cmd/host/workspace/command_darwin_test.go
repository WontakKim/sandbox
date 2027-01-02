package workspace

import (
	"context"
	"errors"
	"io"
	"os"
	"strings"
	"sync/atomic"
	"testing"

	"sbx/cmd/host/config"
	"sbx/cmd/host/state"
	"sbx/proto"
	wire "sbx/proto/guest"
	"sbx/proto/host"
)

type commandStream struct {
	host.Host_ExecuteServer
	ctx     context.Context
	onEvent func(*host.ExecuteEvent)
}

func (s commandStream) Context() context.Context            { return s.ctx }
func (s commandStream) Recv() (*host.ExecuteRequest, error) { return nil, io.EOF }
func (s commandStream) Send(e *host.ExecuteEvent) error     { s.onEvent(e); return nil }

func TestCommandLease(t *testing.T) {
	for _, tc := range []string{"exit", "peers", "late peer", "pipe", "args", "lost", "lost with peer", "revoked", "stale", "unhealthy", "oversize", "owner"} {
		t.Run(tc, func(t *testing.T) {
			f := processFixture(t)
			owner, err := f.store.Start(t.Context(), f.owner)
			checkRequest(t, err)
			listener, err := owner.Listen(t.Context(), host.Listen)
			checkRequest(t, err)
			defer func() { checkRequest(t, listener.Close()); checkRequest(t, owner.Finish(t.Context(), nil)) }()
			install, err := inspectInstallation(installedFixture(t, f))
			checkRequest(t, err)
			l := f.launch()
			l.NoConfig = true
			r := trustedRequest(t, f, l)
			auth, err := r.captureAuthority(f.home)
			checkRequest(t, err)
			g := &relayGuest{}
			if tc == "late peer" {
				g.ackError = errors.New("SECRET")
			}
			h := &relayHost{}
			ctx, _ := connectRelay(t, h, g)
			local := newLocalWorkspace(f.store, owner, func() {})
			peer, err := local.begin(ctx, "peer")
			checkRequest(t, err)
			defer peer.finish()
			if tc == "args" {
				r.launch.Args = []string{"--version"}
				r.process.Args = append(r.process.Args, r.launch.Args...)
			}
			hasTerminal := tc == "peers" || tc == "late peer" || tc == "lost with peer" || tc == "args"
			if hasTerminal {
				r.launch.Terminal = &rpc.Window{Rows: 24, Columns: 80}
				r.process.Terminal = r.launch.Terminal
			}
			if hasTerminal || tc == "pipe" {
				local.running(r.policy())
				isolated, err := local.begin(ctx, "isolated")
				checkRequest(t, err)
				defer isolated.finish()
				isolated.started("ubuntu", "shell", true)
				pending, err := local.begin(ctx, "pending")
				checkRequest(t, err)
				defer pending.finish()
			}
			a, err := local.begin(ctx, l.OperationId)
			checkRequest(t, err)
			defer a.finish()
			lost := make(chan struct{})
			var retired, released atomic.Int32
			lease := &containerLease{id: "confirmed", lost: lost, retire: func() { retired.Add(1) }, release: func() error {
				released.Add(1)
				if tc == "peers" {
					peer.started("ubuntu", "server", false)
				}
				if tc == "exit" {
					close(lost)
					return errors.New("SECRET")
				}
				return nil
			}}
			g.execute = func(p *wire.Process, stream wire.Guest_ExecuteServer) error {
				if p.ProcessId != a.id || p.ContainerId != lease.id {
					return errors.New("mismatched command")
				}
				if err := stream.Send(relayStarted(p)); err != nil {
					return err
				}
				if tc == "lost" || tc == "lost with peer" {
					<-stream.Context().Done()
					return stream.Context().Err()
				}
				return stream.Send(relayExit(p, &rpc.Exit{Status: &rpc.Exit_Code{Code: 71}}))
			}
			var exit *rpc.Exit
			var warnings string
			r.execute = commandStream{ctx: ctx, onEvent: func(e *host.ExecuteEvent) {
				if e.GetStarted() != nil {
					local.mu.Lock()
					process := local.launches[a]
					local.mu.Unlock()
					if process == nil || process.Command != "tool" || process.Image != "ubuntu" {
						t.Errorf("missing process at Started: %v", process)
					}
					if tc == "lost" || tc == "lost with peer" {
						close(lost)
					}
				}
				warnings += e.GetProgress()
				if tc == "late peer" && e.GetProgress() != "" {
					peer.started("ubuntu", "server", false)
				}
				var want uint32
				if (tc == "peers" || tc == "late peer") && e.GetExit() != nil {
					want = 2
				}
				if e.GetOtherProcessCount() != want {
					t.Errorf("other processes = %d, want %d on %T", e.GetOtherProcessCount(), want, e.Frame)
				}
				if e.GetExit() != nil {
					if exit != nil || released.Load() != 1 {
						t.Error("duplicate or early exit")
					}
					exit = e.GetExit()
				}
			}}
			if tc == "revoked" {
				checkRequest(t, (config.Project{Home: f.home, Path: f.owner.Path, WorkspaceID: f.owner.ID, Identity: config.Identity(f.owner.Directory)}).Revoke())
			}
			if tc == "owner" {
				path := owner.Record().Socket
				checkRequest(t, os.Chmod(path, 0644))
				defer func() { checkRequest(t, os.Chmod(path, 0600)) }()
			}
			if tc == "stale" {
				putRequestFile(t, install.dir+"/sbx-host-new", "new")
				checkRequest(t, os.Rename(install.dir+"/sbx-host-new", install.dir+"/sbx-host"))
			}
			if tc == "oversize" {
				r.process.Args = append(r.process.Args, strings.Repeat("x", rpc.MaxMessageBytes))
			}
			job := command{a, auth, install, r.access, r.process}
			err = job.execute(h.client, &wire.Identity{RunId: owner.Record().RunID, BootId: "boot"}, lease, func() error {
				if tc == "unhealthy" {
					return state.ErrRecovery
				}
				return nil
			})
			if released.Load() != 1 || peer.ctx.Err() != nil || a.ctx.Err() != nil || strings.Contains(warnings, "SECRET") {
				t.Fatal("release, cancellation or disclosure failure")
			}
			switch tc {
			case "late peer":
				if err != nil || exit.GetCode() != 71 || !strings.Contains(warnings, "acknowledg") {
					t.Fatalf("%v %v %s", err, exit, warnings)
				}
			case "peers", "pipe", "args":
				if err != nil || exit.GetCode() != 71 || warnings != "" {
					t.Fatalf("%v %v %s", err, exit, warnings)
				}
			case "exit":
				if err != nil || exit.GetCode() != 71 || !strings.Contains(warnings, "cleanup") || retired.Load() != 0 {
					t.Fatalf("%v %v %s", err, exit, warnings)
				}
			case "lost", "lost with peer":
				if err != nil || exit.GetFailure() == "" || retired.Load() != 1 || g.calls.Load() != 1 {
					t.Fatalf("%v %v %d", err, exit, retired.Load())
				}
			default:
				if err == nil || g.calls.Load() != 0 {
					t.Fatalf("dispatched rejected command: %v", err)
				}
			}
		})
	}
}
