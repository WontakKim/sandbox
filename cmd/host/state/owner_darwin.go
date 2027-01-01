package state

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"sync"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/storage"
)

type Process struct {
	PID   int
	Start int64 // Darwin process start time in microseconds since the Unix epoch.
}

func process(pid int) (Process, error) {
	info, err := unix.SysctlKinfoProc("kern.proc.pid", pid)
	if err != nil {
		return Process{}, err
	}
	start := info.Proc.P_starttime
	if int(info.Proc.P_pid) != pid || start.Sec <= 0 {
		return Process{}, errors.New("cannot verify Host process identity")
	}
	return Process{PID: pid, Start: start.Sec*1e6 + int64(start.Usec)}, nil
}

type Record struct {
	Workspace Workspace
	RunID     string
	Host      Process
	Lock      storage.FileID
	Runtime   storage.FileID
	Metadata  storage.FileID
	Removing  bool
	Mounts    []claim
	Socket    string
	SocketDir storage.FileID
	SocketID  storage.FileID
	Disk      storage.Disk
	BootID    string
	ImageDir  storage.FileID
	Images    []storage.Disk
}

func (r Record) copy() Record {
	r.Images = slices.Clone(r.Images)
	r.Mounts = slices.Clone(r.Mounts)
	for i := range r.Mounts {
		r.Mounts[i].Route = slices.Clone(r.Mounts[i].Route)
	}
	return r
}

type Owner struct {
	store  *Store
	lock   *storage.Lock
	mu     sync.Mutex
	record Record
}

func (o *Owner) Record() Record {
	o.mu.Lock()
	defer o.mu.Unlock()
	return o.record.copy()
}

func (o *Owner) check() error {
	if err := o.lock.Check(); err != nil {
		return err
	}
	current, err := o.store.read(o.record.Workspace.ID)
	if err != nil || !reflect.DeepEqual(current, o.record) {
		return errors.Join(ErrRecovery, err)
	}
	return nil
}

func (o *Owner) update(ctx context.Context, change func(*Record) error) error {
	o.mu.Lock()
	defer o.mu.Unlock()
	guard, err := o.store.guard(ctx, "admission")
	if err != nil {
		return err
	}
	defer guard.Close()
	if err := o.check(); err != nil {
		return err
	}
	if o.record.Removing {
		return ErrRecovery
	}
	next := o.record.copy()
	if err := change(&next); err != nil {
		return err
	}
	if err := o.check(); err != nil {
		return err
	}
	if err := saveRecord(o.store.recordPath(next.Workspace.ID), next); err != nil {
		return err
	}
	o.record = next
	return nil
}

func (o *Owner) Close() error {
	o.mu.Lock()
	defer o.mu.Unlock()
	return o.lock.Close()
}

func randomID() string {
	var b [16]byte
	rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

func (s *Store) Start(ctx context.Context, w Workspace) (*Owner, error) {
	if !workspacePattern.MatchString(w.ID) {
		return nil, errors.New("invalid workspace ID")
	}
	lock, err := storage.TryLock(s.lockPath(w.ID))
	if err != nil {
		return nil, err
	}
	r, err := s.reserve(ctx, w, lock)
	if err != nil {
		lock.Close()
		return nil, err
	}
	return &Owner{store: s, lock: lock, record: r}, nil
}

func (s *Store) reserve(ctx context.Context, w Workspace, lock *storage.Lock) (Record, error) {
	guard, err := s.guard(ctx, "admission")
	if err != nil {
		return Record{}, err
	}
	defer guard.Close()
	current, err := s.Resolve(w.Path)
	if err != nil || current != w {
		return Record{}, errors.New("workspace directory changed; review the project again")
	}
	rows, err := s.inventory()
	if err != nil {
		return Record{}, err
	}
	for _, row := range rows {
		if row.Workspace.ID == w.ID {
			return Record{}, ErrRecovery
		}
	}
	r := Record{Workspace: w, RunID: randomID()}
	if err := s.checkClaims(r, rows); err != nil {
		return Record{}, err
	}
	r.Host, err = process(os.Getpid())
	if err != nil {
		return Record{}, err
	}
	r.Lock, err = lock.Identity()
	if err != nil {
		return Record{}, err
	}
	r.Metadata, err = directoryID(filepath.Join(s.root, "state/workspaces"))
	if err != nil {
		return Record{}, err
	}
	dir, err := storage.PrivateDirectory(filepath.Join(s.root, "runtime"))
	if err != nil {
		return Record{}, err
	}
	defer dir.Close()
	if err := unix.Mkdirat(int(dir.Fd()), w.ID, 0700); err != nil {
		return Record{}, err
	}
	if err := dir.Sync(); err != nil {
		return Record{}, err
	}
	r.Runtime, err = directoryID(s.runtimePath(w.ID))
	if err != nil {
		return Record{}, err
	}
	if err := errors.Join(lock.Check(), guard.Check()); err != nil {
		return Record{}, err
	}
	if err := saveRecord(s.recordPath(w.ID), r); err != nil {
		return Record{}, err
	}
	return r, errors.Join(lock.Check(), guard.Check())
}
