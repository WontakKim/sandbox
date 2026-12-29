package main

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"

	tasks "github.com/containerd/containerd/api/services/tasks/v1"
	client "github.com/containerd/containerd/v2/client"
	"github.com/containerd/containerd/v2/core/images"
	"github.com/containerd/containerd/v2/core/mount"
	"github.com/containerd/containerd/v2/pkg/cio"
	"github.com/containerd/errdefs"
	"golang.org/x/sys/unix"
)

type unit struct {
	Container string
	Slot      string
	Init      identityStamp
	UID, GID  int
	SSH       bool
	Mounts    []share
}

func (u unit) verifyMounts() error {
	table, err := os.ReadFile(proc(u.Init.PID, "mountinfo"))
	if err != nil {
		return err
	}
	if err := verifyUserMounts(string(table), u.Mounts); err != nil {
		return err
	}
	root, err := unix.Open(proc(u.Init.PID, "root"), unix.O_PATH|unix.O_DIRECTORY|unix.O_CLOEXEC, 0)
	if err != nil {
		return err
	}
	defer unix.Close(root)
	for _, grant := range workspaceShares(u.Mounts) {
		fd, err := openMount(root, grant.Destination)
		if err != nil {
			return unsafeMount
		}
		matches := sameFile(descriptor(fd), sharePath(grant.Destination))
		unix.Close(fd)
		if !matches {
			return unsafeMount
		}
	}
	return nil
}

type inventory struct {
	Slots      []slotRecord
	Containers []reply
}

func unitPath(id string) string { return stateDir + "/" + id + ".unit" }

func (m machine) processIDs(id string) ([]string, error) {
	entries, err := os.ReadDir(m.home)
	if err != nil {
		return nil, err
	}
	list := []string{}
	for _, entry := range entries {
		process, ok := strings.CutSuffix(entry.Name(), ".exec")
		if !ok {
			continue
		}
		var rec receipt
		if !token.MatchString(process) || readJSON(m.home+"/"+entry.Name(), &rec) != nil || rec.Generation != m.Generation {
			return nil, conflict
		}
		if rec.Container == id && rec.State != "clean" {
			list = append(list, process)
		}
	}
	return list, nil
}

func (m machine) currentTask(ctx context.Context, id string) (unit, client.Task, error) {
	var u unit
	if readJSON(unitPath(id), &u) != nil || u.Container != id || !token.MatchString(u.Slot) || !current(u.Init, toolDir(id)+"/sbx-guest") {
		return u, nil, conflict
	}
	obj, err := m.LoadContainer(ctx, id)
	if err != nil {
		return u, nil, err
	}
	info, err := obj.Info(ctx)
	if err != nil || info.Snapshotter != snapshotter || info.SnapshotKey != "slot-"+u.Slot || info.Labels[generationLabel] != m.Generation {
		return u, nil, conflict
	}
	task, err := obj.Task(ctx, nil)
	if err != nil {
		return u, nil, err
	}
	status, err := task.Status(ctx)
	if err != nil || int(task.Pid()) != u.Init.PID || status.Status != client.Running {
		return u, nil, conflict
	}
	return u, task, nil
}

func (m machine) inventory(ctx context.Context, recoverStale bool) (inventory, error) {
	out := inventory{[]slotRecord{}, []reply{}}
	slots, err := listSlots(ctx, m.SnapshotService(snapshotter))
	if err != nil {
		return out, err
	}
	for _, slot := range slots {
		img, err := m.GetImage(ctx, slot.imageName())
		if err != nil {
			return out, err
		}
		if _, err := imageConfig(ctx, m.ContentStore(), img.Target(), slot.Identity); err != nil {
			return out, err
		}
		out.Slots = append(out.Slots, slot)
	}
	objects, err := m.ContainerService().List(ctx)
	if err != nil {
		return out, err
	}
	if err := checkBindings(slots, objects); err != nil {
		return out, err
	}
	live, err := m.TaskService().List(ctx, &tasks.ListTasksRequest{})
	if err != nil {
		return out, err
	}
	remaining := map[string]bool{}
	for _, t := range live.Tasks {
		remaining[t.ID] = true
	}
	stale := map[string]string{}
	for _, obj := range objects {
		if recoverStale && obj.Labels[generationLabel] != m.Generation && !remaining[obj.ID] {
			stale[obj.ID] = obj.SnapshotKey
			continue
		}
		if !remaining[obj.ID] {
			return out, conflict
		}
		u, _, err := m.currentTask(ctx, obj.ID)
		if err != nil {
			return out, err
		}
		ids, err := m.processIDs(obj.ID)
		if err != nil {
			return out, err
		}
		out.Containers = append(out.Containers, reply{"container": obj.ID, "slot": u.Slot, "parent": slots[obj.SnapshotKey].Parent, "pid": u.Init.PID, "start": u.Init.Start, "processes": ids})
		delete(remaining, obj.ID)
	}
	if len(remaining) != 0 {
		return out, conflict
	}
	for id, key := range stale {
		if err := deleteIdleMetadata(ctx, m.Client, id, key); err != nil {
			return out, err
		}
	}
	return out, nil
}

func (m machine) localImage(ctx context.Context, path string, r request) (client.Image, error) {
	name := (slotRecord{Identity: r.Identity}).imageName()
	if r.Create {
		f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
		if err != nil {
			return nil, err
		}
		defer f.Close()
		if fi, err := f.Stat(); err != nil || !fi.Mode().IsRegular() {
			return nil, badImage
		}
		store := m.ContentStore()
		target, err := importManifest(ctx, store, f, r.Identity)
		if err != nil {
			return nil, err
		}
		if _, err := images.SetChildrenLabels(store, images.ChildrenHandler(store))(ctx, target); err != nil {
			return nil, err
		}
		if _, err := m.ImageService().Create(ctx, images.Image{Name: name, Target: target}); err != nil && !errdefs.IsAlreadyExists(err) {
			return nil, err
		}
	}
	img, err := m.GetImage(ctx, name)
	if err != nil {
		return nil, err
	}
	if _, err := imageConfig(ctx, m.ContentStore(), img.Target(), r.Identity); err != nil {
		return nil, err
	}
	if r.Create {
		if err := img.Unpack(ctx, snapshotter); err != nil {
			return nil, err
		}
	}
	return img, nil
}

func (m machine) prepareRoot(ctx context.Context, slot slotRecord, r request) (unit, error) {
	u := unit{Container: r.Container, Slot: r.Slot, SSH: r.SSH, Mounts: r.Mounts}
	mounts, err := m.SnapshotService(snapshotter).Mounts(ctx, slot.key())
	if err != nil {
		return u, err
	}
	err = mount.WithTempMount(ctx, mounts, func(root string) error {
		if err := checkTargets(root, r.Mounts, r.Previous); err != nil {
			return err
		}
		p := root + "/etc/passwd"
		fi, err := os.Lstat(p)
		if err != nil || !fi.Mode().IsRegular() || fi.Size() > maxRequest {
			return badImage
		}
		passwd, err := os.ReadFile(p)
		if err != nil {
			return err
		}
		u.UID, u.GID, err = sandboxID(string(passwd))
		if err != nil {
			return err
		}
		// runc creates missing parents as root. A new home subdirectory must
		// remain usable by the sandbox account after the mount is retired.
		for _, g := range r.Mounts {
			if !strings.HasPrefix(g.Destination, "/home/sandbox/") {
				continue
			}
			parent := root + "/home/sandbox"
			for component := range strings.SplitSeq(strings.TrimPrefix(filepath.Dir(g.Destination)+"/", "/home/sandbox/"), "/") {
				if component == "" {
					continue
				}
				parent += "/" + component
				if err := os.Mkdir(parent, 0700); errors.Is(err, os.ErrExist) {
					continue
				} else if err != nil {
					return err
				}
				if err := os.Chown(parent, u.UID, u.GID); err != nil {
					return err
				}
			}
		}
		return nil
	})
	if err != nil {
		return u, err
	}
	if r.SSH {
		var s unix.Stat_t
		sock := sharePath(agentSocket)
		if unix.Lstat(sock, &s) != nil || s.Mode != unix.S_IFSOCK|0600 {
			return u, unsafeMount
		}
		if s.Uid == 0 && s.Gid == 0 {
			if err := os.Chown(sock, u.UID, u.GID); err != nil {
				return u, err
			}
		}
		if unix.Lstat(sock, &s) != nil || int(s.Uid) != u.UID || int(s.Gid) != u.GID {
			return u, unsafeMount
		}
	}
	dir := toolDir(r.Container)
	if err := os.Mkdir(dir, 0700); err != nil {
		return u, err
	}
	source, err := os.Open("/proc/self/exe")
	if err != nil {
		return u, err
	}
	defer source.Close()
	out, err := os.OpenFile(dir+"/sbx-guest", os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0500)
	if err != nil {
		return u, err
	}
	_, err = io.Copy(out, source)
	return u, errors.Join(err, out.Close())
}

func (m machine) ensure(ctx context.Context, path string, r request) (reply, error) {
	if err := checkShares(m.Mounts, r.Mounts); err != nil {
		return nil, err
	}
	if r.SSH && !m.SSH || r.Create && len(r.Previous) > 0 {
		return nil, invalid
	}
	active, err := m.inventory(ctx, false)
	if err != nil {
		return nil, err
	}
	for _, obj := range active.Containers {
		if obj["slot"] == r.Slot || obj["container"] == r.Container {
			return nil, conflict
		}
	}
	ctx, done, err := m.WithLease(ctx)
	if err != nil {
		return nil, err
	}
	defer done(ctx)
	img, err := m.localImage(ctx, path+".tar", r)
	if err != nil {
		return nil, err
	}
	slot, err := bindSlot(ctx, m.SnapshotService(snapshotter), r.Slot, r.Identity, r.Create)
	if err != nil {
		return nil, err
	}
	u, err := m.prepareRoot(ctx, slot, r)
	if err != nil {
		return nil, err
	}
	spec, err := taskSpec(ctx, r.Container, r.Mounts, r.SSH)
	if err != nil {
		return nil, err
	}
	obj, err := m.NewContainer(ctx, r.Container, client.WithRuntime("io.containerd.runc.v2", nil), client.WithContainerLabels(map[string]string{generationLabel: r.Generation}), client.WithImage(img), client.WithSnapshotter(snapshotter), client.WithSnapshot(slot.key()), client.WithSpec(spec))
	if err != nil {
		return nil, err
	}
	t, err := obj.NewTask(ctx, cio.NullIO)
	if err != nil {
		return nil, err
	}
	if err := t.Start(ctx); err != nil {
		return nil, err
	}
	u.Init, err = stamp(int(t.Pid()))
	if err != nil || u.Init.Group != "/sbx/"+r.Container || !sameFile(proc(u.Init.PID, "ns/net"), "/proc/1/ns/net") {
		return nil, conflict
	}
	if err := writeJSON(unitPath(r.Container), u); err != nil {
		return nil, err
	}
	if _, _, err := m.currentTask(ctx, r.Container); err != nil {
		return nil, err
	}
	if err := u.verifyMounts(); err != nil {
		return nil, err
	}
	return reply{"state": "running", "container": r.Container, "slot": r.Slot, "parent": slot.Parent, "pid": u.Init.PID, "start": u.Init.Start}, nil
}

func (m machine) retire(ctx context.Context, id string) (reply, error) {
	inv, err := m.inventory(ctx, false)
	if err != nil {
		return nil, err
	}
	if !slices.ContainsFunc(inv.Containers, func(c reply) bool { return c["container"] == id }) {
		return nil, conflict
	}
	ids, err := m.processIDs(id)
	if err != nil || len(ids) != 0 {
		return nil, conflict
	}
	u, t, err := m.currentTask(ctx, id)
	if err != nil {
		return nil, err
	}
	pids, err := t.Pids(ctx)
	if err != nil || len(pids) != 1 || int(pids[0].Pid) != u.Init.PID {
		return nil, conflict
	}
	wait, err := t.Wait(ctx)
	if err != nil {
		return nil, err
	}
	if err := t.Kill(ctx, syscall.SIGTERM); err != nil {
		return nil, err
	}
	status := <-wait
	if status.Error() != nil || status.ExitCode() != 0 {
		return nil, conflict
	}
	if _, err := t.Delete(ctx); err != nil {
		return nil, err
	}
	if err := deleteIdleMetadata(ctx, m.Client, id, "slot-"+u.Slot); err != nil {
		return nil, err
	}
	if _, err := listSlots(ctx, m.SnapshotService(snapshotter)); err != nil {
		return nil, err
	}
	if err := os.RemoveAll(toolDir(id)); err != nil {
		return nil, err
	}
	return reply{"state": "retired"}, nil
}
