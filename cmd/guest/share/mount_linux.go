package share

import (
	"errors"
	"fmt"
	"os"

	"github.com/hanwen/go-fuse/v2/fuse"
	"golang.org/x/sys/unix"

	"sbx/cmd/guest/container"
	"sbx/proto/guest"
)

// Mount serves only opaque entries in a private directory. runc receives
// individual bind pins, never this directory or the FUSE descriptor.
func (f *Files) Mount(dir string, user container.User) (func() error, error) {
	if err := os.Mkdir(dir, 0700); err != nil {
		return nil, err
	}
	// Open atomically close-on-exec: another Container may launch concurrently.
	fd, err := unix.Open("/dev/fuse", unix.O_RDWR|unix.O_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	options := fmt.Sprintf("fd=%d,rootmode=40000,user_id=0,group_id=0,max_read=%d,allow_other,default_permissions", fd, guest.MaxFileIO)
	if err := unix.Mount("sbx-files", dir, "fuse.sbx-files", unix.MS_NODEV|unix.MS_NOSUID, options); err != nil {
		unix.Close(fd)
		return nil, err
	}
	server, err := fuse.NewServer(f.filesystem(user.UID, user.GID), fmt.Sprintf("/dev/fd/%d", fd), &fuse.MountOptions{MaxWrite: guest.MaxFileIO})
	if err != nil {
		return nil, errors.Join(err, unix.Unmount(dir, 0))
	}
	// Serve closes the descriptor after its worker loops exit.
	done := make(chan struct{})
	go func() {
		server.Serve()
		close(done)
	}()
	return func() error {
		if err := unix.Unmount(dir, 0); err != nil {
			return err
		}
		<-done
		return nil
	}, nil
}
