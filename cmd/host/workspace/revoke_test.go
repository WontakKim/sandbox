package workspace

import (
	"context"
	"errors"
	"io"
	"os"
	"os/exec"
	"testing"
	"time"

	"sbx/cmd/host/state"
	"sbx/proto/host"
)

type revokeStream struct {
	host.Host_ChangeServer
	ctx         context.Context
	prompt      *host.Prompt
	decide      func(*host.Prompt) *host.Decision
	completed   string
	onCompleted func() error
}

func (s *revokeStream) Context() context.Context { return s.ctx }

func (s *revokeStream) Send(event *host.ChangeEvent) error {
	if p := event.GetPrompt(); p != nil && s.prompt == nil {
		s.prompt = p
		return nil
	}
	if message := event.GetCompleted(); message != "" && s.completed == "" {
		s.completed = message
		if s.onCompleted != nil {
			return s.onCompleted()
		}
		return nil
	}
	return errors.New("unexpected or repeated event")
}

func (s *revokeStream) Recv() (*host.ChangeRequest, error) {
	if s.prompt == nil || s.decide == nil {
		return nil, io.EOF
	}
	d := s.decide(s.prompt)
	s.decide = nil
	return &host.ChangeRequest{Frame: &host.ChangeRequest_Decision{Decision: d}}, nil
}

func revokeChange(path string) *host.Change {
	return &host.Change{OperationId: "revoke-project", Action: &host.Change_Revoke{Revoke: &host.RevokeTrust{Workspace: path}}}
}

func confirmRevoke(p *host.Prompt) *host.Decision {
	return &host.Decision{PromptId: p.Id, Choice: host.Decision_APPROVE}
}

func TestRevokeAcrossHosts(t *testing.T) {
	if project := os.Getenv("SBX_TEST_REVOKE_PROJECT"); project != "" && os.Args[len(os.Args)-1] == "attempt-revoke" {
		home := os.Getenv("HOME")
		store, err := state.Open(home)
		checkRequest(t, err)
		ctx, cancel := context.WithTimeout(t.Context(), 250*time.Millisecond)
		defer cancel()
		s := &revokeStream{ctx: ctx, decide: confirmRevoke}
		err = revokeTrust(home, store, revokeChange(project), s)
		if ctx.Err() != context.DeadlineExceeded || err == nil || s.decide != nil || s.completed != "" {
			t.Fatalf("expected confirmation then cancellation waiting for admission; got %v", err)
		}
		return
	}
	h := requestFixture(t)
	a := launchAuthority(t, h)
	alias := h.home + "/alias"
	checkRequest(t, os.Symlink(h.owner.Path, alias))
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	bin, err := os.Executable()
	checkRequest(t, err)
	child := exec.CommandContext(ctx, bin, "-test.run=^TestRevokeAcrossHosts$", "--", "attempt-revoke")
	child.Env = []string{"HOME=" + h.home, "TMPDIR=" + os.TempDir(), "SBX_TEST_REVOKE_PROJECT=" + alias}
	release, err := a.fence(ctx)
	checkRequest(t, err)
	out, err := child.CombinedOutput()
	release()
	if err != nil {
		t.Fatalf("second Host: %v, %s", err, out)
	}
	checkRequest(t, a.recheck(ctx))
	checkRequest(t, revokeTrust(h.home, h.store, revokeChange(alias), &revokeStream{ctx: ctx, decide: confirmRevoke}))
	requireRejected(t, a.recheck(ctx))
}

func TestRevokeLostCompletion(t *testing.T) {
	h := requestFixture(t)
	a := launchAuthority(t, h)
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	var next *authority
	s := &revokeStream{ctx: ctx, decide: confirmRevoke, onCompleted: func() error {
		release, err := a.fence(ctx)
		checkRequest(t, err)
		err = a.recheck(ctx)
		release()
		requireRejected(t, err)
		next = launchAuthority(t, h)
		return io.ErrClosedPipe
	}}
	if err := revokeTrust(h.home, h.store, revokeChange(h.owner.Path), s); !errors.Is(err, io.ErrClosedPipe) || next == nil {
		t.Fatalf("missing completion loss: %v", err)
	}
	checkRequest(t, next.recheck(ctx))
}

func TestRevokeProject(t *testing.T) {
	h := requestFixture(t)
	approved := launchAuthority(t, h)
	other := launchAuthority(t, otherProject(t, h))
	alias := h.home + "/alias"
	checkRequest(t, os.Symlink(h.owner.Path, alias))
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	s := &revokeStream{ctx: ctx, decide: func(p *host.Prompt) *host.Decision {
		requireReview(t, p, host.Prompt_CONFIRM, h.owner.Path)
		requireNotices(t, p,
			`future (launches|runs) (will )?(need|require) a new trust decision`,
			`running commands (keep|retain) (their )?access`, `(will not|won t|do not|don t) stop`,
			`save (everyone s |your )?work`, `stop (the |this )?workspace`, `end (their |that )?access`)
		unlock, err := approved.fence(ctx)
		checkRequest(t, err)
		defer unlock()
		checkRequest(t, approved.recheck(ctx))
		return confirmRevoke(p)
	}}
	checkRequest(t, revokeTrust(h.home, h.store, revokeChange(alias), s))
	if s.completed == "" || s.decide != nil {
		t.Fatal("missing scoped approval or completion")
	}
	release, err := approved.fence(ctx)
	checkRequest(t, err)
	err = approved.recheck(ctx)
	release()
	requireRejected(t, err)
	checkRequest(t, other.recheck(ctx))
	fresh := launchAuthority(t, h)
	checkRequest(t, fresh.recheck(ctx))
	requireRejected(t, approved.recheck(ctx))
}

func TestRevokeConfirmation(t *testing.T) {
	for _, fault := range []string{"cancel", "wrong id", "wrong choice", "lost", "retargeted", "invalid operation", "relative"} {
		t.Run(fault, func(t *testing.T) {
			h := requestFixture(t)
			approved := launchAuthority(t, h)
			other := launchAuthority(t, otherProject(t, h))
			alias := h.home + "/alias"
			checkRequest(t, os.Symlink(h.owner.Path, alias))
			change := revokeChange(alias)
			s := &revokeStream{ctx: t.Context(), decide: func(p *host.Prompt) *host.Decision {
				d := confirmRevoke(p)
				switch fault {
				case "cancel":
					d.Choice = host.Decision_CANCEL
				case "wrong id":
					d.PromptId += "-another"
				case "wrong choice":
					d.Choice = host.Decision_TRUST
				case "retargeted":
					checkRequest(t, os.Remove(alias))
					checkRequest(t, os.Symlink(other.request.workspace.Path, alias))
				}
				return d
			}}
			switch fault {
			case "lost":
				s.decide = nil
			case "invalid operation":
				change.OperationId = ""
			case "relative":
				t.Chdir(h.owner.Path)
				change = revokeChange(".")
			}
			requireRejected(t, revokeTrust(h.home, h.store, change, s))
			if s.completed != "" || (s.prompt == nil) != (fault == "relative" || fault == "invalid operation") {
				t.Fatalf("wrong interaction for %s", fault)
			}
			checkRequest(t, approved.recheck(t.Context()))
			checkRequest(t, other.recheck(t.Context()))
		})
	}
}
