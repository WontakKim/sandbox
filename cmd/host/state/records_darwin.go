package state

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/storage"
)

var ErrRecovery = errors.New("workspace recovery required")

var (
	workspacePattern = regexp.MustCompile(`^[a-f0-9]{64}$`)
	runPattern       = regexp.MustCompile(`^[a-f0-9]{32}$`)
)

const maxRecord = 1 << 20

func readRecord(path string, record any) error {
	f, err := storage.OpenPrivate(path)
	if err != nil {
		return err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, maxRecord+1))
	if err != nil {
		return err
	}
	if len(data) > maxRecord || json.Unmarshal(data, record) != nil {
		return fmt.Errorf("invalid state file: %s", path)
	}
	// Only the Host writes these records. Duplicate keys and unknown fields
	// must not silently change the interpretation of ownership.
	canonical, err := json.Marshal(record)
	if err != nil || !bytes.Equal(canonical, data) {
		return fmt.Errorf("ambiguous state file: %s", path)
	}
	return nil
}

func saveRecord(path string, record any) error {
	data, err := json.Marshal(record)
	if err != nil {
		return err
	}
	if len(data) > maxRecord {
		return errors.New("state record too large")
	}
	dir, err := storage.PrivateDirectory(filepath.Dir(path))
	if err != nil {
		return err
	}
	defer dir.Close()
	f, err := os.CreateTemp(dir.Name(), ".record-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	_, writeErr := f.Write(data)
	if writeErr == nil {
		writeErr = f.Sync()
	}
	if err := errors.Join(writeErr, f.Close()); err != nil {
		return err
	}
	fd := int(dir.Fd())
	if err := unix.Renameat(fd, filepath.Base(f.Name()), fd, filepath.Base(path)); err != nil {
		return err
	}
	return dir.Sync()
}

func fileID(path string) (storage.FileID, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return storage.FileID{}, err
	}
	return storage.Identity(info), nil
}

func directoryID(path string) (storage.FileID, error) {
	f, err := storage.PrivateDirectory(path)
	if err != nil {
		return storage.FileID{}, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return storage.FileID{}, err
	}
	return storage.Identity(info), nil
}

func (s *Store) lockPath(id string) string {
	return filepath.Join(s.root, "state/locks", id+".lock")
}

func (s *Store) recordPath(id string) string {
	return filepath.Join(s.root, "state/workspaces", id+".json")
}

func (s *Store) runtimePath(id string) string {
	return filepath.Join(s.root, "runtime", id)
}

func (s *Store) read(id string) (Record, error) {
	var r Record
	if !workspacePattern.MatchString(id) {
		return r, ErrRecovery
	}
	if err := readRecord(s.recordPath(id), &r); err != nil {
		return Record{}, errors.Join(ErrRecovery, err)
	}
	w := r.Workspace
	if w.ID != id || workspaceID(w.Path, w.Directory) != id || !runPattern.MatchString(r.RunID) || r.Host.PID <= 0 || r.Host.Start <= 0 {
		return Record{}, ErrRecovery
	}
	lock, err := fileID(s.lockPath(id))
	if err != nil || lock != r.Lock {
		return Record{}, errors.Join(ErrRecovery, err)
	}
	metadata, err := directoryID(filepath.Dir(s.recordPath(id)))
	if err != nil || metadata != r.Metadata {
		return Record{}, errors.Join(ErrRecovery, err)
	}
	dir, err := directoryID(s.runtimePath(id))
	if r.Removing && errors.Is(err, os.ErrNotExist) {
		return r, nil
	}
	if err != nil || dir != r.Runtime {
		return Record{}, errors.Join(ErrRecovery, err)
	}
	return r, nil
}

// Records returns verified rows even if another entry needs recovery. Do not
// admit new writers from a partial inventory.
func (s *Store) Records(ctx context.Context) ([]Record, error) {
	lock, err := s.guard(ctx, "admission")
	if err != nil {
		return nil, err
	}
	defer lock.Close()
	return s.inventory()
}

func (s *Store) inventory() ([]Record, error) {
	entries, err := os.ReadDir(filepath.Join(s.root, "state/workspaces"))
	if err != nil {
		return nil, err
	}
	var rows []Record
	var failures error
	seen := make(map[string]bool)
	for _, entry := range entries {
		if strings.HasPrefix(entry.Name(), ".record-") {
			continue
		}
		id, ok := strings.CutSuffix(entry.Name(), ".json")
		if !ok {
			failures = errors.Join(failures, ErrRecovery)
			continue
		}
		r, err := s.read(id)
		if err != nil {
			failures = errors.Join(failures, fmt.Errorf("%s: %w", id, err))
			continue
		}
		seen[id] = true
		if _, err := s.resources(r); err != nil {
			failures = errors.Join(failures, fmt.Errorf("%s: %w", id, err))
			continue
		}
		rows = append(rows, r)
	}
	dirs, err := os.ReadDir(filepath.Join(s.root, "runtime"))
	if err != nil {
		return rows, errors.Join(failures, err)
	}
	for _, dir := range dirs {
		if !seen[dir.Name()] {
			failures = errors.Join(failures, fmt.Errorf("unverified runtime %q: %w", dir.Name(), ErrRecovery))
		}
	}
	return rows, failures
}
