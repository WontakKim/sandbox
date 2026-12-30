package main

import (
	"context"
	"errors"
	"os"
	"strconv"
	"syscall"
	"time"

	api "github.com/containerd/containerd/api/types/task"
	client "github.com/containerd/containerd/v2/client"
	"github.com/containerd/errdefs"
	"golang.org/x/sys/unix"
)

func dispatch(ctx context.Context, home, path string, r request) (reply, error) {
	if r.Action == "prepare-image" {
		defer os.Remove(path + ".tar")
	}
	mode := unix.LOCK_SH
	if r.Action == "bootstrap" || r.Action == "shutdown" || r.Action == "retire" {
		mode = unix.LOCK_EX
	}
	access, err := lock(ctx, home+"/admission", mode)
	if err != nil {
		return nil, err
	}
	defer access.Close()
	const seedFile = stateDir + "/seed"
	if r.Action == "bootstrap" {
		result, err := bootstrap(ctx, home, r)
		if err != nil {
			return nil, err
		}
		return result, writeJSON(seedFile, r.Seed)
	}
	var seed *bool
	if readJSON(seedFile, &seed) != nil || seed == nil || !canInvoke(r.Action, *seed) {
		return nil, conflict
	}
	var b bootRecord
	if readJSON(bootFile, &b) != nil || b.Generation != r.Generation || !current(b.Daemon, home+"/containerd") {
		return nil, conflict
	}
	c, err := connect(home)
	if err != nil {
		return nil, err
	}
	defer c.Close()
	m := machine{c, b, home}
	switch r.Action {
	case "ensure", "prepare-image", "inventory":
		// Import can take seconds. Serialize writers without blocking cleanup
		// and status on unrelated, already running containers.
		store, err := lock(ctx, home+"/store", unix.LOCK_EX)
		if err != nil {
			return nil, err
		}
		defer store.Close()
		if r.Action == "prepare-image" {
			return m.prepareImage(ctx, path, r.Identity)
		}
		if r.Action == "ensure" {
			return m.ensure(ctx, path, r)
		}
		records, err := m.inventory(ctx, false)
		return reply{"state": "ready", "slots": records.Slots, "containers": records.Containers}, err
	case "retire":
		return m.retire(ctx, r.Container)
	case "shutdown":
		return m.shutdown(ctx)
	default:
		return m.control(ctx, r)
	}
}

func (m machine) control(ctx context.Context, r request) (reply, error) {
	base := m.home + "/" + r.Process
	if r.Action == "clean" {
		if err := cancelPending(base+".exec", pendingPath(r.Process), r.Generation, r.Container); err != nil {
			return nil, err
		}
	}
	serial, err := lock(ctx, base+".control", unix.LOCK_EX)
	if err != nil {
		return nil, err
	}
	defer serial.Close()
	path := base + ".exec"
	var rec receipt
	err = readJSON(path, &rec)
	if err == nil {
		if rec.Generation != m.Generation || rec.Container != r.Container || r.Action == "prepare" {
			return nil, conflict
		}
		if rec.State == "clean" && (r.Action == "clean" || r.Action == "status") {
			return rec.reply(), nil
		}
	} else if !errors.Is(err, os.ErrNotExist) || r.Action != "prepare" && r.Action != "clean" {
		return nil, conflict
	}
	u, t, err := m.currentTask(ctx, r.Container)
	if err != nil {
		return nil, err
	}
	group := execGroup{m, u, t, r.Process, &rec}
	switch r.Action {
	case "prepare":
		obj, err := m.LoadContainer(ctx, r.Container)
		if err != nil {
			return nil, err
		}
		img, err := obj.Image(ctx)
		if err != nil {
			return nil, err
		}
		cfg, err := img.Spec(ctx)
		if err != nil {
			return nil, err
		}
		cmd, err := buildCommand(u.UID, u.GID, cfg.Config.Env, r.Args, r.Env, u.SSH)
		if err != nil {
			return nil, err
		}
		if err := writeJSON(pendingPath(r.Process), cmd); err != nil {
			return nil, err
		}
		rec = receipt{Generation: m.Generation, Container: r.Container, State: "prepared"}
		if err := writeJSON(path, rec); err != nil {
			return nil, err
		}
	case "release":
		if rec.State != "prepared" || rec.Closing || rec.Stamp.PID != 0 {
			return nil, conflict
		}
		if err := group.release(ctx, path); err != nil {
			return nil, err
		}
		return reply{"state": "running", "pid": rec.Stamp.PID, "start": rec.Stamp.Start}, nil
	case "status":
		if err := rec.observe(ctx, m.TaskService(), r.Process, path); err != nil {
			return nil, err
		}
	case "clean":
		// Serialize with the anchor's short SDK Exec/Start section, never
		// with the foreground wait. Close even a not-yet-prepared intent.
		start, err := lock(ctx, base+".start", unix.LOCK_EX)
		if err != nil {
			return nil, err
		}
		defer start.Close()
		if rec.Container == "" {
			if _, err := group.process(ctx); !errdefs.IsNotFound(err) {
				return nil, conflict
			}
			rec = receipt{Generation: m.Generation, Container: r.Container, State: "prepared"}
		}
		if err := rec.clean(ctx, path, group); err != nil {
			return nil, err
		}
	default:
		return nil, invalid
	}
	return rec.reply(), nil
}

func (r receipt) reply() reply {
	out := reply{"state": r.State}
	if r.State == "draining" {
		out["state"] = "exited"
	}
	if r.Exit != nil {
		out["exit"] = *r.Exit
	}
	return out
}

type execGroup struct {
	machine
	unit
	task client.Task
	id   string
	rec  *receipt
}

func pendingPath(id string) string { return stateDir + "/pending-" + id }
func (g execGroup) permit() string { return toolDir(g.Container) + "/" + g.id }
func (g execGroup) group() string  { return g.Init.Group + "/exec-" + g.id }
func (g execGroup) dir() string    { return "/sys/fs/cgroup" + g.group() }
func (g execGroup) process(ctx context.Context) (*api.Process, error) {
	p, err := getProcess(ctx, g.TaskService(), g.Container, g.id)
	if err == nil && g.rec.Stamp.PID != 0 && int(p.Pid) != g.rec.Stamp.PID {
		return nil, conflict
	}
	return p, err
}

func (g execGroup) release(ctx context.Context, path string) error {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	var p *api.Process
	for {
		if _, err := os.Stat(pendingPath(g.id)); err != nil {
			return conflict
		}
		var err error
		p, err = g.process(ctx)
		if err == nil && p.Status != api.Status_CREATED {
			break
		}
		if err != nil && !errdefs.IsNotFound(err) {
			return err
		}
		if err := pause(ctx); err != nil {
			return err
		}
	}
	start, err := lock(ctx, g.home+"/"+g.id+".start", unix.LOCK_EX)
	if err != nil {
		return err
	}
	defer start.Close()
	var submitted uint32
	if readJSON(g.home+"/"+g.id+".claimed", &submitted) != nil || submitted != p.Pid {
		return conflict
	}
	pid := int(p.Pid)
	fd, err := unix.PidfdOpen(pid, 0)
	if err != nil {
		return err
	}
	defer unix.Close(fd)
	gate, err := stamp(pid)
	exe := toolDir(g.Container) + "/sbx-guest"
	if err != nil || !matchesGate(p, g.id, g.Init, gate) || !current(gate, exe) || !sameFile(proc(pid, "ns/mnt"), proc(g.Init.PID, "ns/mnt")) {
		return conflict
	}
	g.rec.Stamp = gate
	if err := writeJSON(path, g.rec); err != nil {
		return err
	}
	if err := os.Mkdir(g.dir(), 0700); err != nil {
		return err
	}
	if err := os.WriteFile(g.dir()+"/cgroup.procs", []byte(strconv.Itoa(pid)), 0600); err != nil {
		return err
	}
	gate.Group = g.group()
	if err := g.unit.verifyMounts(); err != nil {
		return err
	}
	p, err = g.process(ctx)
	if err != nil || p.Status != api.Status_RUNNING || !current(gate, exe) || !current(g.Init, exe) || unix.PidfdSendSignal(fd, 0, nil, 0) != nil {
		return conflict
	}
	g.rec.State = "running"
	g.rec.Stamp = gate
	if err := writeJSON(path, g.rec); err != nil {
		return err
	}
	return os.Rename(pendingPath(g.id), g.permit())
}

func (g execGroup) stop(ctx context.Context) error {
	for _, file := range []string{pendingPath(g.id), g.permit()} {
		if err := os.Remove(file); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
	}
	dir := g.dir()
	if _, err := os.Stat(dir); err == nil {
		if err := os.WriteFile(dir+"/cgroup.freeze", []byte("1"), 0600); err != nil {
			return err
		}
		if err := waitEvent(ctx, dir, "frozen 1"); err != nil {
			return err
		}
		if err := saveMembers("/proc", dir, pendingPath(g.id)+".members"); err != nil {
			return err
		}
		if err := os.WriteFile(dir+"/cgroup.kill", []byte("1"), 0600); err != nil {
			return err
		}
	} else if !errors.Is(err, os.ErrNotExist) || g.rec.State == "running" || g.rec.State == "exited" {
		return conflict
	}
	// A cancelled gate may still be in the parent, before cgroup admission.
	if g.rec.State == "prepared" {
		p, err := g.cleanupProcess(ctx)
		if err != nil || p == nil {
			return err
		}
		if p.Status == api.Status_RUNNING {
			process, err := g.task.LoadProcess(ctx, g.id, nil)
			if err != nil {
				return err
			}
			if err := process.Kill(ctx, syscall.SIGKILL); err != nil && !errdefs.IsNotFound(err) {
				return err
			}
		}
	}
	return nil
}

func (g execGroup) cleanupProcess(ctx context.Context) (*api.Process, error) {
	if g.rec.State != "prepared" {
		return g.process(ctx)
	}
	return preparedProcess(ctx, g.TaskService(), g.Container, g.id, g.home+"/"+g.id+".claimed")
}

func (g execGroup) exit(ctx context.Context) (int, error) {
	for {
		p, err := g.cleanupProcess(ctx)
		if err != nil {
			return 0, err
		}
		if p == nil {
			return 125, nil
		}
		if p.Status == api.Status_STOPPED {
			return int(p.ExitStatus), nil
		}
		if err := pause(ctx); err != nil {
			return 0, err
		}
	}
}

func (g execGroup) reap(ctx context.Context) error {
	dir := g.dir()
	if _, err := os.Stat(dir); err == nil {
		if err := verifyReaped(ctx, "/proc", dir, pendingPath(g.id)+".members"); err != nil {
			return err
		}
		if err := os.Remove(dir); err != nil {
			return err
		}
		if err := os.Remove(pendingPath(g.id) + ".members"); err != nil {
			return err
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	process, err := g.task.LoadProcess(ctx, g.id, nil)
	if err == nil {
		_, err = process.Delete(ctx)
	}
	if err != nil && !errdefs.IsNotFound(err) {
		return err
	}
	if _, err := g.process(ctx); !errdefs.IsNotFound(err) {
		return conflict
	}
	_, _, err = g.currentTask(ctx, g.Container)
	return err
}
