package workspace

import (
	"context"
	"errors"
	"os"
	"testing"
	"time"

	"sbx/cmd/host/config"
	"sbx/proto/host"
)

func trustedRequest(t *testing.T, h *requestHost, l *host.Launch) *requestResult {
	t.Helper()
	s := h.execute(t, l)
	launchDecision(t, s, nextReview(t, s, host.Prompt_PROJECT_TRUST), host.Decision_TRUST)
	if !l.NoConfig {
		launchDecision(t, s, nextReview(t, s, host.Prompt_HOST_ACCESS), host.Decision_APPROVE)
	}
	_, err := s.Recv()
	return h.resolved(t, err)
}

func launchAuthority(t *testing.T, h *requestHost) *authority {
	t.Helper()
	l := h.launch()
	l.NoConfig = true
	a, err := trustedRequest(t, h, l).captureAuthority(h.home)
	checkRequest(t, err)
	return a
}

func otherProject(t *testing.T, h *requestHost) *requestHost {
	t.Helper()
	path := h.home + "/other"
	checkRequest(t, os.Mkdir(path, 0700))
	w, err := h.store.Resolve(path)
	checkRequest(t, err)
	return &requestHost{home: h.home, store: h.store, owner: w, ready: make(chan *requestResult, 1)}
}

func TestAuthorityFence(t *testing.T) {
	h := requestFixture(t)
	launch := launchAuthority(t, h)
	other := launchAuthority(t, otherProject(t, h))
	putRequestFile(t, h.owner.Path+"/.sbx/Containerfile", "FROM sbx/ubuntu:latest\n")
	alias := h.home + "/alias"
	checkRequest(t, os.Symlink(h.owner.Path, alias))
	build := func(name string) *authority {
		s := h.build(t, &host.Build{Workspace: alias, Image: name, NoConfig: true})
		_, err := s.Recv()
		a, err := h.resolved(t, err).captureAuthority(h.home)
		checkRequest(t, err)
		return a
	}
	project, named := build(""), build("ubuntu")
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	func() {
		release, err := launch.fence(ctx)
		checkRequest(t, err)
		defer release()
		for _, a := range []*authority{other, named} {
			unlock, err := a.fence(ctx)
			checkRequest(t, err)
			err = a.recheck(ctx)
			unlock()
			checkRequest(t, err)
		}
		wait, stop := context.WithTimeout(ctx, 100*time.Millisecond)
		defer stop()
		if _, err := project.fence(wait); !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("project build crossed the launch fence: %v", err)
		}
	}()
	unlock, err := project.fence(ctx)
	checkRequest(t, err)
	defer unlock()
	checkRequest(t, project.recheck(ctx))
}

func TestAuthorityWorkspaceInputs(t *testing.T) {
	for _, mode := range []string{"launch", "explicit build"} {
		t.Run(mode, func(t *testing.T) {
			h := requestFixture(t)
			dir := h.owner.Path + "/.sbx"
			checkRequest(t, os.Mkdir(dir, 0700))
			putRequestFile(t, dir+"/Containerfile", "FROM sbx/ubuntu:latest\nCOPY source /app\n")
			putRequestFile(t, dir+"/source", "first")
			putRequestFile(t, h.home+"/.sbx/config.yaml", "trust_host_cas: false")
			var r *requestResult
			if mode == "launch" {
				r = trustedRequest(t, h, h.launch())
			} else {
				s := h.build(t, &host.Build{Workspace: h.owner.Path, NoConfig: true})
				prompt, err := s.Recv()
				checkRequest(t, err)
				buildDecision(t, s, prompt.GetPrompt().Id, host.Decision_TRUST)
				_, err = s.Recv()
				r = h.resolved(t, err)
			}
			a, err := r.captureAuthority(h.home)
			checkRequest(t, err)
			if a.definition == nil || a.definition.Reference() != "workspace/"+h.owner.ID || a.definition.Parent() != "builtin/ubuntu" {
				t.Fatal("missing selected project definition")
			}
			putRequestFile(t, dir+"/unrelated", "not an input")
			checkRequest(t, a.recheck(t.Context()))
			putRequestFile(t, dir+"/source", "other")
			requireRejected(t, a.recheck(t.Context()))
			checkRequest(t, os.Remove(dir+"/source"))
			_, err = r.captureAuthority(h.home)
			requireRejected(t, err)
			checkRequest(t, os.Remove(dir+"/Containerfile"))
			requireRejected(t, a.recheck(t.Context()))
		})
	}
}

func TestAuthorityNamedBuild(t *testing.T) {
	h := requestFixture(t)
	dir := h.home + "/.sbx/images/global/ruby"
	checkRequest(t, os.MkdirAll(dir, 0700))
	putRequestFile(t, dir+"/Containerfile", "FROM sbx/ubuntu:latest\nCOPY source /app\n")
	putRequestFile(t, dir+"/source", "first")
	for _, name := range []string{"ruby", "pi"} {
		s := h.build(t, &host.Build{Workspace: h.home + "/missing", Image: name, NoConfig: true})
		_, err := s.Recv()
		a, err := h.resolved(t, err).captureAuthority(h.home)
		checkRequest(t, err)
		want := map[string]string{"ruby": "global/ruby", "pi": "builtin/pi"}
		if a.definition == nil || a.definition.Reference() != want[name] {
			t.Errorf("missing explicit definition for %s", name)
			continue
		}
		checkRequest(t, a.recheck(t.Context()))
		if name == "ruby" {
			putRequestFile(t, dir+"/source", "other")
			requireRejected(t, a.recheck(t.Context()))
			putRequestFile(t, dir+"/source", "first")
			checkRequest(t, a.recheck(t.Context()))
			putRequestFile(t, dir+"/Containerfile", "FROM sbx/pi:latest\nCOPY source /app\n")
			requireRejected(t, a.recheck(t.Context()))
			checkRequest(t, os.Remove(dir+"/Containerfile"))
			requireRejected(t, a.recheck(t.Context()))
		}
	}
}

func TestAuthorityLaunchSelection(t *testing.T) {
	for _, mode := range []string{"builtin", "restricted", "published global", "configured global"} {
		t.Run(mode, func(t *testing.T) {
			h := requestFixture(t)
			checkRequest(t, os.Mkdir(h.owner.Path+"/.sbx", 0700))
			l := h.launch()
			if mode == "configured global" {
				putRequestFile(t, h.owner.Path+"/.sbx/config.yaml", "default_image: ruby\ntrust_host_cas: false")
			} else {
				putRequestFile(t, h.owner.Path+"/.sbx/Containerfile", "invalid project recipe")
				l.NoConfig = true
			}
			var r *requestResult
			if mode == "restricted" {
				l.NoConfig = false
				s := h.execute(t, l)
				launchDecision(t, s, nextReview(t, s, host.Prompt_PROJECT_TRUST), host.Decision_RESTRICT)
				_, err := s.Recv()
				r = h.resolved(t, err)
			} else {
				if mode == "published global" {
					l.Image = "ruby"
				}
				r = trustedRequest(t, h, l)
			}
			a, err := r.captureAuthority(h.home)
			checkRequest(t, err)
			if mode == "published global" || mode == "configured global" {
				if a.definition != nil || a.request.plan.Image != "ruby" {
					t.Fatal("global launch must use only the selected published image")
				}
				dir := h.home + "/.sbx/images/global/ruby"
				checkRequest(t, os.MkdirAll(dir, 0700))
				putRequestFile(t, dir+"/Containerfile", "invalid local edits")
			} else if a.definition == nil || a.definition.Reference() != "builtin/ubuntu" {
				t.Fatal("missing automatic builtin definition")
			}
			checkRequest(t, a.recheck(t.Context()))
		})
	}
}

func TestAuthorityRecheck(t *testing.T) {
	for _, change := range []string{"settings", "project alias", "revoked", "CA bytes", "canceled"} {
		t.Run(change, func(t *testing.T) {
			h := requestFixture(t)
			settings := h.home + "/.sbx/config.yaml"
			putRequestFile(t, settings, "trust_host_cas: false")
			l := h.launch()
			l.Workspace = h.home + "/alias"
			checkRequest(t, os.Symlink(h.owner.Path, l.Workspace))
			r := trustedRequest(t, h, l)
			a, err := r.captureAuthority(h.home)
			checkRequest(t, err)
			if len(a.hostCAs) != 0 {
				t.Fatal("disabled Host CAs supplied material")
			}
			checkRequest(t, a.recheck(t.Context()))
			switch change {
			case "settings":
				putRequestFile(t, settings, "trust_host_cas: false\ndefault_image: pi")
			case "project alias":
				checkRequest(t, os.Mkdir(h.home+"/other", 0700))
				checkRequest(t, os.Remove(l.Workspace))
				checkRequest(t, os.Symlink(h.home+"/other", l.Workspace))
			case "revoked":
				w := h.owner
				project := config.Project{Home: h.home, Path: w.Path, Identity: config.Identity(w.Directory), WorkspaceID: w.ID}
				checkRequest(t, project.Revoke())
			case "CA bytes":
				a.hostCAs = []byte("private-marker")
			case "canceled":
				ctx, cancel := context.WithCancel(t.Context())
				cancel()
				if !errors.Is(a.recheck(ctx), context.Canceled) {
					t.Fatal("canceled recheck succeeded")
				}
				return
			}
			requireRejected(t, a.recheck(t.Context()))
		})
	}
}
