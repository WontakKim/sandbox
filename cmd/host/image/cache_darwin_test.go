package image

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"syscall"
	"testing"
	"time"

	"golang.org/x/sys/unix"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
	wire "sbx/proto/guest"
)

func TestCacheEmpty(t *testing.T) {
	root := temp(t)
	s, err := Open(root)
	check(t, err)
	rows, err := s.ListCache(t.Context())
	check(t, err)
	if len(rows) != 0 || len(namesAt(t, root)) != 0 {
		t.Fatal("inspection created state on an empty host")
	}
}

func TestCacheSelection(t *testing.T) {
	c := cacheSetup(t)
	ctx := t.Context()
	rows, err := c.ListCache(ctx)
	check(t, err)
	if len(rows) != 0 {
		t.Fatal("packed image shown as prepared")
	}
	c.ready(t, c.pin)
	other := global(t, c.root, "other", "FROM alpine")
	publish(t, c.Store, other, "base", "second")
	alias := pinned(t, c.Store, other)
	if alias.Manifest.Digest != c.pin.Manifest.Digest {
		t.Fatal("fixture must share digest")
	}
	c.ready(t, alias)
	never := func([]CacheEntry) error { t.Error("offered ineligible cache"); return errors.New("unexpected") }
	check(t, c.Prune(ctx, c.journal, false, never))
	if err := c.RemoveCache(ctx, "../ubuntu", never); err == nil {
		t.Fatal("allowed relative path")
	}
	rows, err = c.ListCache(ctx)
	check(t, err)
	if len(rows) != 2 || rows[0].Reference != c.pin.Reference || rows[1].Reference != alias.Reference {
		t.Fatal("lost distinct cache", rows)
	}
	root := stat(t, c.dir+"/rootfs.ext4")
	first := rows[0]
	if first.ExclusiveBytes != nil && (*first.ExclusiveBytes < 0 || *first.ExclusiveBytes > first.AllocatedBytes) {
		t.Fatal("invalid exclusive storage estimate")
	}
	if first.Manifest != c.pin.Manifest.Digest || !first.Current || first.Incomplete || first.LogicalBytes != root.Size() || first.AllocatedBytes != root.Sys().(*syscall.Stat_t).Blocks*512 || first.AllocatedBytes >= first.LogicalBytes || first.LastUsed.IsZero() {
		t.Fatal(first)
	}
	publish(t, c.Store, c.definition, "changed")
	rows, err = c.ListCache(ctx)
	check(t, err)
	if len(rows) != 2 || rows[0].Current || !rows[1].Current {
		t.Fatal("invalidation not scoped by reference", rows)
	}
	confirm := func(entries []CacheEntry) error {
		if len(entries) != 1 || entries[0].Reference != first.Reference || entries[0].Current {
			t.Fatal("wrong prune targets", entries)
		}
		lock, err := c.lock(unix.LOCK_EX | unix.LOCK_NB)
		check(t, err)
		check(t, lock.Close())
		_, err = c.ListCache(ctx)
		return err
	}
	check(t, c.Prune(ctx, c.journal, false, confirm))
	absent(t, c.dir)
	if pinned(t, c.Store, c.definition).Manifest.Digest == first.Manifest {
		t.Fatal("prune restored obsolete image")
	}
	check(t, c.RemoveCache(ctx, alias.Reference, func(entries []CacheEntry) error {
		if len(entries) != 1 || !entries[0].Current || entries[0].Reference != alias.Reference {
			t.Fatal(entries)
		}
		return nil
	}))
	absent(t, c.root+"/cache/prepared/global/other")
	if pinned(t, c.Store, other).Manifest.Digest != alias.Manifest.Digest {
		t.Error("removed packed image")
	}
}

func TestCacheConfirmation(t *testing.T) {
	for _, change := range []string{"cancel", "withdrawn", "lock", "manifest", "bytes", "new target", "busy", "used", "invalid index", "current again"} {
		t.Run(change, func(t *testing.T) {
			c := cacheSetup(t)
			ctx := t.Context()
			c.ready(t, c.pin)
			other := global(t, c.root, "other", "FROM alpine")
			publish(t, c.Store, other, "other")
			pin := pinned(t, c.Store, other)
			if change != "new target" {
				c.ready(t, pin)
			}
			second := c.root + "/cache/prepared/" + pin.Reference
			if change == "current again" {
				publish(t, c.Store, other, "changed")
				publish(t, c.Store, c.definition, "changed")
			}
			prompted := false
			confirm := func(rows []CacheEntry) error {
				prompted = true
				f := second + "/rootfs.ext4"
				switch change {
				case "cancel":
					return context.Canceled
				case "withdrawn":
					check(t, os.Rename(second, temp(t)+"/withdrawn"))
				case "lock":
					check(t, os.Rename(c.cacheLock(pin.Reference), temp(t)+"/old"))
					write(t, c.cacheLock(pin.Reference), "")
				case "manifest":
					path := second + "/manifest.json"
					b := load(t, path)
					check(t, os.Rename(path, temp(t)+"/old"))
					check(t, os.WriteFile(path, b, 0400))
				case "bytes":
					check(t, os.Chmod(f, 0600))
					fd, err := os.OpenFile(f, os.O_WRONLY, 0)
					check(t, err)
					_, err = fd.WriteAt([]byte("damage"), 8292)
					check(t, err)
					check(t, fd.Close())
					check(t, os.Chmod(f, 0400))
				case "new target", "used":
					c.ready(t, pin)
				case "busy":
					holdDisk(t, f)
				case "invalid index":
					write(t, c.Store.dir+"/index.json", "{}")
				case "current again":
					publish(t, c.Store, other, "other")
				}
				return nil
			}
			if err := c.Prune(ctx, c.journal, change != "current again", confirm); err == nil || !prompted {
				t.Fatal("missing confirmation or accepted changed targets", err)
			}
			stat(t, c.dir+"/rootfs.ext4")
		})
	}
}

func holdDisk(t *testing.T, path string) func() {
	t.Helper()
	f, err := os.Open(path)
	check(t, err)
	check(t, unix.Flock(int(f.Fd()), unix.LOCK_EX|unix.LOCK_NB))
	t.Cleanup(func() { f.Close() })
	return func() { check(t, f.Close()) }
}

func TestCacheHolds(t *testing.T) {
	c := cacheSetup(t)
	ctx := t.Context()
	c.ready(t, c.pin)
	path := c.dir + "/rootfs.ext4"
	never := func([]CacheEntry) error { t.Fatal("offered unverified or busy target"); return nil }
	held, err := c.Prepare(ctx, c.pin, c.journal, "unused-on-hit", nil)
	check(t, err)
	if err := c.RemoveCache(ctx, c.pin.Reference, never); !errors.Is(err, storage.ErrBusy) {
		t.Fatal(err)
	}
	check(t, held.Close())
	release := holdDisk(t, path)
	if err := c.Prune(ctx, c.journal, true, never); err == nil {
		t.Fatal("ignored locked disk")
	}
	release()
	lock := c.cacheLock(c.pin.Reference)
	check(t, os.Rename(lock, lock+".old"))
	if err := c.Prune(ctx, c.journal, true, never); err == nil {
		t.Fatal("ignored missing lock")
	}
	absent(t, lock)
	if p, err := c.Prepare(ctx, c.pin, c.journal, "unused", nil); err == nil {
		p.Close()
		t.Fatal("used a root without its publication lock")
	}
	absent(t, lock)
	check(t, os.Rename(lock+".old", lock))
	write(t, c.dir+"/foreign", "keep")
	if err := c.Prune(ctx, c.journal, true, never); err == nil {
		t.Fatal("ignored unexpected file")
	}
	if string(load(t, c.dir+"/foreign")) != "keep" {
		t.Fatal("removed unrelated data")
	}
	stat(t, path)
}

func TestCacheInterrupted(t *testing.T) {
	for _, change := range []string{"none", "disk", "layer", "manifest", "sealed"} {
		t.Run(change, func(t *testing.T) {
			c := cacheSetup(t)
			ctx := t.Context()
			unrelated := c.staging + "/build-abcdef/other"
			write(t, unrelated, "keep")
			write(t, c.staging+"/unknown/private", "untouched")
			var disk storage.Disk
			var dir string
			var release func()
			_, err := c.prepare(ctx, c.pin, c.journal, nil, func(_ context.Context, cfg vm.Config, _ *wire.Prepare) error {
				disk = cfg.Disk
				dir = filepath.Dir(disk.Path)
				cleanHeader(t, disk)
				release = holdDisk(t, disk.Path)
				return nil
			})
			if err == nil {
				t.Fatal("unconfirmed detach published")
			}
			if err := c.Prune(ctx, c.journal, true, func([]CacheEntry) error { t.Fatal("offered attached stage"); return nil }); err == nil {
				t.Fatal("missing busy error")
			}
			release()
			var saved string
			switch change {
			case "layer":
				path := dir + "/layers/" + namesAt(t, dir+"/layers")[0]
				saved = temp(t) + "/layer"
				check(t, os.Rename(path, saved))
				check(t, os.Symlink(saved, path))
			case "manifest":
				write(t, dir+"/manifest.json", "invalid")
			case "sealed":
				info := stat(t, c.cacheLock(c.pin.Reference))
				_, err := sealRoot(disk, c.pin.Reference, c.pin.Manifest.Digest, storage.Identity(info))
				check(t, err)
			}
			prompted := false
			err = c.Prune(ctx, c.journal, false, func(rows []CacheEntry) error {
				prompted = true
				if len(rows) != 1 || !rows[0].Incomplete || rows[0].Reference != c.pin.Reference {
					t.Fatal(rows)
				}
				if change == "disk" {
					saved = temp(t) + "/saved"
					check(t, os.Rename(disk.Path, saved))
					write(t, disk.Path, "foreign")
				}
				return nil
			})
			if change == "none" || change == "sealed" {
				check(t, err)
				if !prompted {
					t.Fatal("not confirmed")
				}
				absent(t, dir)
			} else {
				if err == nil || prompted != (change == "disk") {
					t.Fatalf("changed stage not protected: prompted=%v err=%v", prompted, err)
				}
				stat(t, disk.Path)
				if saved != "" {
					stat(t, saved)
				}
			}
			if !slices.Contains(namesAt(t, c.staging), "unknown") || string(load(t, unrelated)) != "keep" {
				t.Fatal("swept other staging")
			}
		})
	}
}

func TestCacheSuperseded(t *testing.T) {
	c := cacheSetup(t)
	c.ready(t, c.pin)
	digest := publish(t, c.Store, c.definition, "new image")
	check(t, os.Remove(blob(c.Store.dir, digest)))
	if err := c.Prune(t.Context(), c.journal, false, func([]CacheEntry) error { t.Fatal("trusted unverified replacement"); return nil }); err == nil {
		t.Fatal("missing integrity error")
	}
	stat(t, c.dir+"/rootfs.ext4")
}

func TestCacheSealedRecovery(t *testing.T) {
	c := cacheSetup(t)
	c.ready(t, c.pin)
	dir := c.staging + "/prepare-0123456789abcdef0123456789abcdef"
	check(t, os.Rename(c.dir, dir))
	check(t, c.Prune(t.Context(), c.journal, false, func(rows []CacheEntry) error {
		if len(rows) != 1 || !rows[0].Incomplete {
			t.Fatal(rows)
		}
		return nil
	}))
	absent(t, dir)
}

func TestCacheWorkspace(t *testing.T) {
	c := cacheSetup(t)
	project := temp(t)
	workspace, err := c.journal.Resolve(project)
	check(t, err)
	recipe := project + "/.sbx/Containerfile"
	write(t, recipe, "FROM alpine")
	d, err := CaptureWorkspace(project, stat(t, project), workspace.ID)
	check(t, err)
	publish(t, c.Store, d, "shared")
	c.ready(t, pinned(t, c.Store, d))
	dir := c.root + "/cache/prepared/workspace/" + workspace.ID
	stat(t, dir+"/rootfs.ext4")
	check(t, c.RemoveCache(t.Context(), d.Reference(), func(entries []CacheEntry) error {
		if len(entries) != 1 || entries[0].Reference != d.Reference() {
			t.Fatal(entries)
		}
		return nil
	}))
	absent(t, dir)
	if string(load(t, recipe)) != "FROM alpine" {
		t.Error("cache removal touched a workspace input")
	}
	pinned(t, c.Store, d)
}

func TestCacheDisappeared(t *testing.T) {
	c := cacheSetup(t)
	c.ready(t, c.pin)
	moved := temp(t) + "/moved"
	err := c.RemoveCache(t.Context(), c.pin.Reference, func([]CacheEntry) error { return os.Rename(c.root+"/cache", moved) })
	if err == nil {
		t.Error("reported success after cache root disappeared")
	}
	stat(t, moved+"/prepared/builtin/ubuntu/rootfs.ext4")
}

func TestCacheUse(t *testing.T) {
	c := cacheSetup(t)
	c.ready(t, c.pin)
	past := time.Unix(99, 0)
	check(t, os.Chtimes(c.dir, past, past))
	rows, err := c.ListCache(t.Context())
	check(t, err)
	if len(rows) != 1 || !rows[0].LastUsed.After(past) {
		t.Fatal("inferred last use from timestamps", rows)
	}
	check(t, unix.Setxattr(c.dir, cacheUse, []byte("unknown"), 0))
	c.ready(t, c.pin)
	rows, err = c.ListCache(t.Context())
	check(t, err)
	if !rows[0].LastUsed.IsZero() {
		t.Fatal("trusted or replaced foreign usage data")
	}
}
