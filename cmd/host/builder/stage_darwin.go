package builder

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/image"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
)

type Builder struct {
	Home, SystemDir string
}

type queue struct {
	root  string
	lock  *storage.Lock
	state *state.Store
}

func openQueue(home string) (*queue, error) {
	root, err := storage.Init(home)
	if err != nil {
		return nil, err
	}
	journal, err := state.Open(home)
	if err != nil {
		return nil, err
	}
	return &queue{root: root, state: journal}, nil
}

func (q *queue) lockPath() string { return filepath.Join(q.root, "state/locks/builder.lock") }
func (q *queue) staging() string  { return filepath.Join(q.root, "cache/staging") }

func acquire(ctx context.Context, home string) (*queue, error) {
	q, err := openQueue(home)
	if err != nil {
		return nil, err
	}
	q.lock, err = storage.Acquire(ctx, q.lockPath())
	if err != nil {
		return nil, err
	}
	return q, nil
}

// Recover does not wait for or interrupt an active build.
func (b Builder) Recover(ctx context.Context) error {
	q, err := openQueue(b.Home)
	if err != nil {
		return err
	}
	q.lock, err = storage.TryLock(q.lockPath())
	if err != nil {
		return err
	}
	defer q.lock.Close()
	return q.recover(ctx)
}

var stageName = regexp.MustCompile(`^build-[0-9a-f]{32}$`)
var errRecovery = errors.New("cannot verify interrupted build; preserve staging for recovery")

type stage struct {
	RunID                        string
	PID                          int
	Lock, Directory, Data, Owner storage.FileID
	Disk                         storage.Disk
}

func (s stage) dir() string  { return filepath.Dir(s.Disk.Path) }
func (s stage) data() string { return filepath.Join(s.dir(), "data") }

func directoryID(path string) (storage.FileID, error) {
	d, err := storage.PrivateDirectory(path)
	if err != nil {
		return storage.FileID{}, err
	}
	defer d.Close()
	info, err := d.Stat()
	if err != nil {
		return storage.FileID{}, err
	}
	return storage.Identity(info), nil
}

func (q *queue) createStage() (s stage, err error) {
	lock, err := q.lock.Identity()
	if err != nil {
		return s, err
	}
	parent, err := storage.PrivateDirectory(q.staging())
	if err != nil {
		return s, err
	}
	defer parent.Close()
	// Sparse capacity bounds intermediate snapshots. Check physical space
	// separately for the working set, not for the entire logical disk.
	const capacity, minimumFree = 8 << 30, 1 << 30
	if err := storage.CheckSpace(parent.Name(), minimumFree); err != nil {
		return s, err
	}
	var id [16]byte
	rand.Read(id[:])
	s = stage{RunID: fmt.Sprintf("%x", id), PID: os.Getpid(), Lock: lock}
	dir := filepath.Join(parent.Name(), "build-"+s.RunID)
	if err := os.Mkdir(dir, 0700); err != nil {
		return s, err
	}
	if s.Directory, err = directoryID(dir); err != nil {
		return s, err
	}
	defer func() {
		if err != nil {
			err = errors.Join(err, q.rollback(dir, s))
		}
	}()
	if err := os.Mkdir(filepath.Join(dir, "data"), 0700); err != nil {
		return s, err
	}
	if s.Data, err = directoryID(filepath.Join(dir, "data")); err != nil {
		return s, err
	}
	s.Disk, err = storage.CreateDisk(filepath.Join(dir, "build.ext4"), capacity, minimumFree)
	if err != nil {
		return s, err
	}
	f, err := os.OpenFile(filepath.Join(dir, "owner"), os.O_WRONLY|os.O_CREATE|os.O_EXCL|unix.O_NOFOLLOW_ANY, 0600)
	if err != nil {
		return s, err
	}
	info, err := f.Stat()
	if err != nil {
		return s, errors.Join(err, f.Close())
	}
	s.Owner = storage.Identity(info)
	data, err := json.Marshal(s)
	if err != nil {
		return s, errors.Join(err, f.Close())
	}
	_, err = f.Write(data)
	if err := errors.Join(err, f.Sync(), f.Close()); err != nil {
		return s, err
	}
	d, err := storage.PrivateDirectory(dir)
	if err != nil {
		return s, err
	}
	defer d.Close()
	return s, errors.Join(d.Sync(), parent.Sync())
}

// Before setup completes no VM has received the disk. Only unlink exact
// objects created here, never recurse into an uncommitted stage.
func (q *queue) rollback(dir string, s stage) error {
	if lock, err := q.lock.Identity(); err != nil || lock != s.Lock {
		return errRecovery
	}
	if id, err := directoryID(dir); err != nil || id != s.Directory {
		return errRecovery
	}
	if s.Disk.Path != "" {
		if err := vm.CheckDetached(s.Disk); err != nil {
			return err
		}
	}
	for name, id := range map[string]storage.FileID{"owner": s.Owner, "data": s.Data, "build.ext4": s.Disk.ID} {
		if id == (storage.FileID{}) {
			continue
		}
		path := filepath.Join(dir, name)
		info, err := os.Lstat(path)
		if err != nil || storage.Identity(info) != id {
			return errRecovery
		}
		if err := os.Remove(path); err != nil {
			return err
		}
	}
	return os.Remove(dir)
}

func (q *queue) readStage(name string) (stage, error) {
	var s stage
	if !stageName.MatchString(name) {
		return s, errRecovery
	}
	dir := filepath.Join(q.staging(), name)
	f, err := storage.OpenPrivate(filepath.Join(dir, "owner"))
	if err != nil {
		return s, err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, 8192))
	if err != nil || len(data) == 8192 || json.Unmarshal(data, &s) != nil {
		return s, errRecovery
	}
	canonical, err := json.Marshal(s)
	if err != nil || !bytes.Equal(data, canonical) || s.PID <= 0 || s.RunID != strings.TrimPrefix(name, "build-") || s.Disk.Path != filepath.Join(dir, "build.ext4") || s.Disk.ReadOnly {
		return s, errRecovery
	}
	if info, err := f.Stat(); err != nil || storage.Identity(info) != s.Owner {
		return s, errRecovery
	}
	lock, err := q.lock.Identity()
	if err != nil || lock != s.Lock {
		return s, errRecovery
	}
	for path, id := range map[string]storage.FileID{dir: s.Directory, s.data(): s.Data} {
		if current, err := directoryID(path); err != nil || current != id {
			return s, errRecovery
		}
	}
	entries, err := os.ReadDir(dir)
	if err != nil || len(entries) != 3 {
		return s, errRecovery
	}
	// Stage owns these private trees, including unfinished containerd ingests.
	entries, err = os.ReadDir(s.data())
	if err != nil {
		return s, err
	}
	for _, entry := range entries {
		switch entry.Name() {
		case "boot":
			f, err := storage.OpenPrivate(filepath.Join(s.data(), "boot"))
			if err != nil {
				return s, errRecovery
			}
			f.Close()
		case "context", "parent", "output", "verified":
			if _, err := directoryID(filepath.Join(s.data(), entry.Name())); err != nil {
				return s, errRecovery
			}
		default:
			return s, errRecovery
		}
	}
	return s, s.Disk.Check()
}

func (q *queue) recover(ctx context.Context) error {
	d, err := storage.PrivateDirectory(q.staging())
	if err != nil {
		return err
	}
	defer d.Close()
	entries, err := d.ReadDir(-1)
	if err != nil {
		return err
	}
	var recovered bool
	for _, entry := range entries {
		if !stageName.MatchString(entry.Name()) {
			continue
		}
		s, err := q.readStage(entry.Name())
		if err != nil || !errors.Is(unix.Kill(s.PID, 0), unix.ESRCH) {
			return errors.Join(errRecovery, err)
		}
		if err := q.discard(ctx, s); err != nil {
			return errors.Join(errRecovery, err)
		}
		recovered = true
	}
	if !recovered {
		return nil
	}
	store, err := image.Open(q.root)
	if err != nil {
		return err
	}
	return store.Collect(ctx)
}

func (q *queue) verify(s stage) error {
	current, err := q.readStage("build-" + s.RunID)
	if err != nil || current != s {
		return errors.Join(errRecovery, err)
	}
	return nil
}

func (q *queue) discard(ctx context.Context, s stage) error {
	if err := q.verify(s); err != nil {
		return err
	}
	if err := vm.CheckDetached(s.Disk); err != nil {
		return err
	}
	if err := q.state.RemoveOperations(ctx, s.RunID); err != nil {
		return err
	}
	if err := q.verify(s); err != nil {
		return err
	}
	dir, err := os.OpenRoot(s.dir())
	if err != nil {
		return err
	}
	defer dir.Close()
	if err := dir.RemoveAll("data"); err != nil {
		return err
	}
	if err := dir.Remove("build.ext4"); err != nil {
		return err
	}
	if err := dir.Remove("owner"); err != nil {
		return err
	}
	return os.Remove(s.dir())
}
