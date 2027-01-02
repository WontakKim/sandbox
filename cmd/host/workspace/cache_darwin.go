package workspace

import (
	"crypto/rand"
	"errors"
	"fmt"
	"path/filepath"
	"strings"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/host/builder"
	"sbx/cmd/host/image"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/proto/host"
)

func cacheTarget(store *state.Store, remove *host.RemoveCache) (string, func() error, error) {
	if remove.Image != "." {
		ref, err := image.Reference(remove.Image)
		return ref, func() error { return nil }, err
	}
	w, err := resolveWorkspace(store, remove.Workspace)
	if err != nil {
		return "", nil, err
	}
	r := &request{store: store, workspace: w, path: remove.Workspace}
	return "workspace/" + w.ID, r.checkWorkspace, nil
}

func confirmCache(stream host.Host_ChangeServer, entries []image.CacheEntry, prune bool) error {
	var text strings.Builder
	if len(entries) > 0 {
		var incomplete int
		for _, e := range entries {
			if e.Incomplete {
				incomplete++
			}
			fmt.Fprintf(&text, "- %s\n", e.Reference)
		}
		fmt.Fprintf(&text, "Permanently remove these cache entries (%d incomplete)? The next use may unpack images again. Packed images and running workspaces stay intact.", incomplete)
	}
	if prune {
		text.WriteString(" Remove verified temporary files from interrupted builds?")
	}
	p := &host.Prompt{Kind: host.Prompt_CONFIRM, Id: rand.Text(), Text: strings.TrimSpace(text.String())}
	d, err := (&request{change: stream}).prompt(p)
	if err != nil || !p.IsValidReply(d) || d.Choice != host.Decision_APPROVE {
		return contextCanceled
	}
	return stream.Context().Err()
}

var contextCanceled = status.Error(codes.Canceled, "cache removal canceled")

func (s *service) changeCache(change *host.Change, stream host.Host_ChangeServer) error {
	ctx := stream.Context()
	store, err := image.Open(filepath.Join(s.home, ".sbx"))
	if err != nil {
		return failure(err, "Cannot open image storage. Check ~/.sbx permissions.")
	}
	message := "No matching cache entries."
	if remove := change.GetRemove(); remove != nil {
		ref, recheck, err := cacheTarget(s.peers.Store, remove)
		if err != nil {
			return status.Error(codes.InvalidArgument, "Choose an image name or . for the current project.")
		}
		err = store.RemoveCache(ctx, ref, func(rows []image.CacheEntry) error {
			if err := confirmCache(stream, rows, false); err != nil {
				return err
			}
			message = "Removed the cache for " + ref + "."
			return recheck()
		})
		if err != nil {
			return cacheFailure(err)
		}
	} else {
		confirmed := false
		err := store.Prune(ctx, s.peers.Store, change.GetPrune().All, func(rows []image.CacheEntry) error {
			confirmed = true
			return confirmCache(stream, rows, true)
		})
		if err != nil {
			return cacheFailure(err)
		}
		if !confirmed {
			if err := confirmCache(stream, nil, true); err != nil {
				return err
			}
		}
		message = "Cache pruning complete."
		err = (builder.Builder{Home: s.home}).Recover(ctx)
		if errors.Is(err, storage.ErrBusy) {
			message += " Skipped interrupted build cleanup because the build lock is busy."
		} else if err != nil {
			return failure(err, "Cache pruned, but interrupted build cleanup could not be confirmed. Check image storage.")
		}
	}
	return stream.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Completed{Completed: message}})
}

func cacheFailure(err error) error {
	if err == contextCanceled {
		return err
	}
	return failure(err, "Cache removal not confirmed. Review sbx cache ls and check for active operations.")
}
