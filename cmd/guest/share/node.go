package share

import (
	"context"
	"math"
	"syscall"
	"time"

	"github.com/hanwen/go-fuse/v2/fs"
	"github.com/hanwen/go-fuse/v2/fuse"

	"sbx/proto/guest"
)

type node struct {
	fs.Inode
	files *Files
	mount *guest.Mount
	owner fuse.Owner
}

type directory struct{ fs.Inode }

// The default go-fuse lookup ignores Getattr errors on static children.
func (d *directory) Lookup(ctx context.Context, name string, out *fuse.EntryOut) (*fs.Inode, syscall.Errno) {
	child := d.GetChild(name)
	if child == nil {
		return nil, syscall.ENOENT
	}
	var attrs fuse.AttrOut
	if errno := child.Operations().(*node).Getattr(ctx, nil, &attrs); errno != 0 {
		return nil, errno
	}
	out.Attr = attrs.Attr
	return child, 0
}

func (f *Files) filesystem(uid, gid uint32) fuse.RawFileSystem {
	root := &directory{}
	return fs.NewNodeFS(root, &fs.Options{
		OnAdd: func(ctx context.Context) {
			for _, m := range f.offer.Files {
				n := &node{files: f, mount: m, owner: fuse.Owner{Uid: uid, Gid: gid}}
				root.AddChild(m.FileId, root.NewPersistentInode(ctx, n, fs.StableAttr{Mode: syscall.S_IFREG}), false)
			}
		},
	})
}

func (n *node) call(r *guest.FileRequest) (*guest.FileReply, syscall.Errno) {
	f := n.files
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.Active() {
		return nil, syscall.EIO
	}
	// Never leave a stalled RPC blocking Container setup or unmount. Returning
	// the stream handler cancels the pending transport operation.
	deadline := time.AfterFunc(10*time.Second, f.Close)
	defer deadline.Stop()
	r.FileId = n.mount.FileId
	if err := f.stream.Send(r); err != nil {
		f.Close()
		return nil, syscall.EIO
	}
	reply, err := f.stream.Recv()
	if err != nil {
		f.Close()
		return nil, syscall.EIO
	}
	switch reply.Status {
	case guest.FileReply_OK:
		return reply, 0
	case guest.FileReply_DENIED:
		return nil, syscall.EACCES
	default:
		return nil, syscall.EIO
	}
}

func (n *node) Getattr(_ context.Context, _ fs.FileHandle, out *fuse.AttrOut) syscall.Errno {
	stat, errno := n.call(&guest.FileRequest{Kind: guest.FileRequest_STAT})
	if errno != 0 {
		return errno
	}
	out.Owner = n.owner
	out.Mode = 0400
	if stat.Executable {
		out.Mode |= 0100
	}
	if n.mount.Writable {
		out.Mode |= 0200
	}
	out.Size = uint64(stat.Size)
	modified := time.Unix(0, stat.ModifiedNs)
	out.SetTimes(nil, &modified, nil)
	return 0
}

func (n *node) Open(_ context.Context, flags uint32) (fs.FileHandle, uint32, syscall.Errno) {
	if !n.mount.Writable && flags&(syscall.O_ACCMODE|syscall.O_TRUNC) != 0 {
		return nil, 0, syscall.EROFS
	}
	return nil, fuse.FOPEN_DIRECT_IO, 0
}

func (n *node) Read(_ context.Context, _ fs.FileHandle, dest []byte, offset int64) (fuse.ReadResult, syscall.Errno) {
	reply, errno := n.call(&guest.FileRequest{Kind: guest.FileRequest_READ, Offset: offset, Length: uint32(len(dest))})
	if errno != 0 {
		return nil, errno
	}
	if len(reply.Data) > len(dest) {
		return nil, syscall.EIO
	}
	return fuse.ReadResultData(reply.Data), 0
}

func (n *node) Write(_ context.Context, _ fs.FileHandle, data []byte, offset int64) (uint32, syscall.Errno) {
	if !n.mount.Writable {
		return 0, syscall.EROFS
	}
	_, errno := n.call(&guest.FileRequest{Kind: guest.FileRequest_WRITE, Offset: offset, Data: data})
	if errno != 0 {
		return 0, errno
	}
	return uint32(len(data)), 0
}

func (n *node) Setattr(ctx context.Context, fh fs.FileHandle, in *fuse.SetAttrIn, out *fuse.AttrOut) syscall.Errno {
	if !n.mount.Writable {
		return syscall.EROFS
	}
	size, ok := in.GetSize()
	if !ok || size > math.MaxInt64 || in.Valid&(fuse.FATTR_MODE|fuse.FATTR_UID|fuse.FATTR_GID) != 0 {
		return syscall.EPERM
	}
	if _, errno := n.call(&guest.FileRequest{Kind: guest.FileRequest_TRUNCATE, Offset: int64(size)}); errno != 0 {
		return errno
	}
	return n.Getattr(ctx, fh, out)
}

func (n *node) Fsync(_ context.Context, _ fs.FileHandle, _ uint32) syscall.Errno {
	if !n.mount.Writable {
		return 0
	}
	_, errno := n.call(&guest.FileRequest{Kind: guest.FileRequest_SYNC})
	return errno
}
