package state

import (
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"unicode/utf8"

	"sbx/cmd/host/storage"
)

var (
	ErrDuplicate = errors.New("operation already submitted; query its result instead of replaying it")
	ErrUnknown   = errors.New("operation outcome unknown; do not retry automatically")
)

type operation struct {
	RunID    string
	ID       string
	Complete bool
	Result   []byte
}

func (s *Store) operationPath(run, id string) (string, error) {
	if !runPattern.MatchString(run) || id == "" || len(id) > 256 || !utf8.ValidString(id) {
		return "", errors.New("invalid operation identity")
	}
	name := fmt.Sprintf("%s-%x.json", run, sha256.Sum256([]byte(id)))
	return filepath.Join(s.root, "state/operations", name), nil
}

// Begin must succeed before the first send. Transport failure does not release
// the operation ID: only a result query is safe from then on.
func (s *Store) Begin(ctx context.Context, run, id string) error {
	path, err := s.operationPath(run, id)
	if err != nil {
		return err
	}
	guard, err := s.guard(ctx, "operations")
	if err != nil {
		return err
	}
	defer guard.Close()
	if _, err := os.Lstat(path); err == nil {
		return ErrDuplicate
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return saveRecord(path, operation{RunID: run, ID: id})
}

func (s *Store) Result(run, id string) ([]byte, error) {
	if err := s.checkDirectories(); err != nil {
		return nil, err
	}
	path, err := s.operationPath(run, id)
	if err != nil {
		return nil, err
	}
	var op operation
	if err := readRecord(path, &op); err != nil {
		return nil, err
	}
	if op.RunID != run || op.ID != id {
		return nil, errors.New("mismatched operation identity")
	}
	if !op.Complete {
		return nil, ErrUnknown
	}
	return op.Result, nil
}

// Complete records only the verified result, never command inputs or streamed
// data. The same result may be supplied again to retry a lost acknowledgement.
func (s *Store) Complete(ctx context.Context, run, id string, result []byte, ack func() error) error {
	if ack == nil {
		return errors.New("missing Guest acknowledgement")
	}
	if err := s.persist(ctx, run, id, result); err != nil {
		return err
	}
	return ack()
}

func (s *Store) persist(ctx context.Context, run, id string, result []byte) error {
	guard, err := s.guard(ctx, "operations")
	if err != nil {
		return err
	}
	defer guard.Close()
	saved, err := s.Result(run, id)
	if err == nil && !bytes.Equal(saved, result) {
		return errors.New("conflicting operation result")
	}
	if err != nil && !errors.Is(err, ErrUnknown) {
		return err
	}
	path, err := s.operationPath(run, id)
	if err != nil {
		return err
	}
	// A prior rename may have succeeded even if syncing its directory failed.
	return saveRecord(path, operation{RunID: run, ID: id, Complete: true, Result: result})
}

// RemoveOperations is for retired runs only, after VM detachment and all RPC
// handlers have drained. Workspace teardown calls it automatically.
func (s *Store) RemoveOperations(ctx context.Context, run string) error {
	if !runPattern.MatchString(run) {
		return errors.New("invalid run identity")
	}
	guard, err := s.guard(ctx, "operations")
	if err != nil {
		return err
	}
	defer guard.Close()
	dir, err := storage.PrivateDirectory(filepath.Join(s.root, "state/operations"))
	if err != nil {
		return err
	}
	defer dir.Close()
	entries, err := dir.ReadDir(-1)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if !strings.HasPrefix(entry.Name(), run+"-") {
			continue
		}
		path := filepath.Join(dir.Name(), entry.Name())
		var op operation
		if err := readRecord(path, &op); err != nil {
			return err
		}
		if expected, err := s.operationPath(run, op.ID); err != nil || expected != path || op.RunID != run {
			return ErrRecovery
		}
		if err := os.Remove(path); err != nil {
			return err
		}
	}
	return dir.Sync()
}
