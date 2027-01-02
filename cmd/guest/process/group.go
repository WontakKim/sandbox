package process

import (
	"errors"
	"os"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

// cgroup.procs and populated omit zombies. Track frozen members across the
// kill and also check proc for children that were already zombies at freeze.
type group struct {
	dir, proc string
	members   map[string]string
	kill      func() error
}

func newGroup(dir, proc string) *group {
	g := &group{dir: dir, proc: proc, members: map[string]string{}}
	g.kill = sync.OnceValue(func() error {
		snapshotErr := g.freeze()
		return errors.Join(snapshotErr, os.WriteFile(g.dir+"/cgroup.kill", []byte("1"), 0600))
	})
	return g
}

func waitFor(check func() (bool, error)) error {
	deadline := time.Now().Add(5 * time.Second)
	for {
		if ok, err := check(); ok || err != nil {
			return err
		}
		if time.Now().After(deadline) {
			return errors.New("timed out waiting for process cgroup")
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func (g *group) event(want string) (bool, error) {
	data, err := os.ReadFile(g.dir + "/cgroup.events")
	return slices.Contains(strings.Split(string(data), "\n"), want), err
}

func vanished(err error) bool { return errors.Is(err, os.ErrNotExist) || errors.Is(err, syscall.ESRCH) }

func (g *group) startTime(pid string) (string, error) {
	b, err := os.ReadFile(g.proc + "/" + pid + "/stat")
	if vanished(err) {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	// The comm field can contain spaces and closing parentheses.
	end := strings.LastIndexByte(string(b), ')')
	fields := strings.Fields(string(b[end+1:]))
	if end < 0 || len(fields) < 20 {
		return "", errors.New("invalid process stat record")
	}
	_, err = strconv.ParseUint(fields[19], 10, 64)
	return fields[19], err
}

func (g *group) freeze() error {
	if err := os.WriteFile(g.dir+"/cgroup.freeze", []byte("1"), 0600); err != nil {
		return err
	}
	if err := waitFor(func() (bool, error) { return g.event("frozen 1") }); err != nil {
		return err
	}
	data, err := os.ReadFile(g.dir + "/cgroup.procs")
	if err != nil {
		return err
	}
	for pid := range strings.FieldsSeq(string(data)) {
		start, err := g.startTime(pid)
		if err != nil {
			return err
		}
		if start != "" {
			g.members[pid] = start
		}
	}
	return nil
}

func (g *group) reaped() (bool, error) {
	if ok, err := g.event("populated 0"); err != nil || !ok {
		return false, err
	}
	for pid, start := range g.members {
		now, err := g.startTime(pid)
		if err != nil || now == start {
			return false, err
		}
	}
	entries, err := os.ReadDir(g.proc)
	if err != nil {
		return false, err
	}
	want := "0::" + strings.TrimPrefix(g.dir, "/sys/fs/cgroup") + "\n"
	for _, entry := range entries {
		if _, err := strconv.Atoi(entry.Name()); err != nil {
			continue
		}
		b, err := os.ReadFile(g.proc + "/" + entry.Name() + "/cgroup")
		if vanished(err) {
			continue
		}
		if err != nil || string(b) == want {
			return false, err
		}
	}
	return true, nil
}

func (g *group) clean() error {
	if err := g.kill(); err != nil {
		return err
	}
	if err := waitFor(g.reaped); err != nil {
		return err
	}
	return os.Remove(g.dir)
}
