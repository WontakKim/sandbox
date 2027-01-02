package workspace

import (
	"crypto/rand"
	"fmt"
	"strings"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/host/config"
	"sbx/cmd/host/state"
	"sbx/proto/host"
)

// The caller has consumed the initial Change. Neither the prompt nor the reply holds the fence.
func revokeTrust(home string, store *state.Store, change *host.Change, stream host.Host_ChangeServer) error {
	if change.GetRevoke() == nil || change.OperationId == "" || len(change.OperationId) > 256 || strings.ContainsRune(change.OperationId, 0) {
		return status.Error(codes.InvalidArgument, "invalid trust revocation request")
	}
	path := change.GetRevoke().Workspace
	w, err := resolveWorkspace(store, path)
	if err != nil {
		return status.Error(codes.InvalidArgument, "cannot verify the current project directory")
	}
	r := &request{store: store, path: path, workspace: w, change: stream}
	p := &host.Prompt{Id: rand.Text(), Kind: host.Prompt_CONFIRM, Text: fmt.Sprintf(`Project %q
  Future launches will require a new trust decision.
  Running commands keep their access. Revoking trust won't stop them.
  To end access, save everyone's work and stop the Workspace.
Revoke trust and saved permissions?`, w.Path)}
	d, err := r.prompt(p)
	if err != nil || !p.IsValidReply(d) || d.Choice != host.Decision_APPROVE {
		return status.Error(codes.Canceled, "trust revocation canceled")
	}
	if err := r.revoke(home); err != nil {
		return err
	}
	message := fmt.Sprintf("Revoked trust for project %q.", w.Path)
	return stream.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Completed{Completed: message}})
}

func (r *request) revoke(home string) error {
	ctx := r.change.Context()
	w := r.workspace
	release, err := lockAuthority(ctx, home, w)
	if err != nil {
		return status.Error(codes.Aborted, "could not lock the project for trust revocation")
	}
	defer release()
	if err := r.checkWorkspace(); err != nil {
		return status.Error(codes.Aborted, err.Error())
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	project := config.Project{Home: home, Path: w.Path, WorkspaceID: w.ID, Identity: config.Identity(w.Directory)}
	if err := project.Revoke(); err != nil {
		return status.Error(codes.Aborted, "could not confirm trust revocation; check the project directory and private trust records")
	}
	return nil
}
