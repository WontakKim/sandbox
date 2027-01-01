package share

import (
	"errors"
	"io"
	"math"
	"os"
	"unsafe"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/config"
	"sbx/proto/guest"
)

type descriptors map[string]*file

func (files descriptors) handle(r *guest.FileRequest) *guest.FileReply {
	denied := &guest.FileReply{Status: guest.FileReply_DENIED}
	f := files[r.FileId]
	if f == nil || r.Offset < 0 || r.Length > guest.MaxFileIO || len(r.Data) > guest.MaxFileIO ||
		r.Kind != guest.FileRequest_READ && r.Length != 0 || r.Kind != guest.FileRequest_WRITE && len(r.Data) != 0 ||
		r.Offset > math.MaxInt64-int64(r.Length)-int64(len(r.Data)) {
		return denied
	}
	st, ok := f.stat()
	if !ok {
		return denied
	}
	reply := &guest.FileReply{Status: guest.FileReply_OK}
	var err error
	switch {
	case r.Kind == guest.FileRequest_STAT && r.Offset == 0:
		reply.Size = st.Size
		reply.ModifiedNs = st.Mtim.Nano()
		reply.Executable = st.Mode&0100 != 0
	case r.Kind == guest.FileRequest_READ:
		data := make([]byte, r.Length)
		var n int
		n, err = f.ReadAt(data, r.Offset)
		if err == io.EOF {
			err = nil
		}
		reply.Data = data[:n]
	case r.Kind == guest.FileRequest_WRITE && f.writable:
		_, err = f.WriteAt(r.Data, r.Offset)
	case r.Kind == guest.FileRequest_TRUNCATE && f.writable:
		err = f.Truncate(r.Offset)
	case r.Kind == guest.FileRequest_SYNC && f.writable && r.Offset == 0:
		err = f.Sync()
	default:
		return denied
	}
	if err != nil {
		return &guest.FileReply{Status: guest.FileReply_IO_ERROR}
	}
	return reply
}

type file struct {
	*os.File
	path     string
	identity config.Identity
	writable bool
}

func pin(g config.Grant) (*file, error) {
	invalid := errors.New("cannot verify approved file; check its identity, links and permissions")
	mode := unix.O_RDONLY
	if g.Writable {
		mode = unix.O_RDWR
	}
	fd, err := unix.Open(g.Source.Path, mode|unix.O_NOFOLLOW_ANY|unix.O_NONBLOCK|unix.O_CLOEXEC, 0)
	if err != nil {
		return nil, invalid
	}
	f := &file{os.NewFile(uintptr(fd), "approved file"), g.Source.Path, g.Source.Identity, g.Writable}
	if _, ok := f.stat(); !ok {
		f.Close()
		return nil, invalid
	}
	return f, nil
}

func (f *file) stat() (unix.Stat_t, bool) {
	var st unix.Stat_t
	if unix.Fstat(int(f.Fd()), &st) != nil {
		return st, false
	}
	// Reject moves out of the grant without resolving or reopening any path.
	var buf [unix.PathMax]byte
	_, _, errno := unix.Syscall(unix.SYS_FCNTL, f.Fd(), unix.F_GETPATH, uintptr(unsafe.Pointer(&buf[0])))
	return st, errno == 0 && unix.ByteSliceToString(buf[:]) == f.path &&
		st.Dev == f.identity.Device && st.Ino == f.identity.Inode &&
		st.Mode&unix.S_IFMT == unix.S_IFREG && st.Nlink == 1 && st.Uid == uint32(os.Geteuid()) &&
		st.Mode&0022 == 0 && st.Mode&0400 != 0 && (!f.writable || st.Mode&0200 != 0)
}
