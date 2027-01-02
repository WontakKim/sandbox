package image

// #include <sys/attr.h>
// #include <unistd.h>
import "C"

import (
	"errors"
	"fmt"
	"log/slog"
	"os"
	"strconv"
	"strings"
	"time"
	"unsafe"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/storage"
)

// APFS reports the private size through the extended common bitmap, in
// forkattr. An unsupported or partial response is unknown, not zero.
func exclusiveBytes(f *os.File, allocated int64) *int64 {
	attr := C.struct_attrlist{bitmapcount: C.ATTR_BIT_MAP_COUNT, commonattr: C.ATTR_CMN_RETURNED_ATTRS, forkattr: C.ATTR_CMNEXT_PRIVATESIZE}
	var result struct {
		Size     uint32
		Returned C.attribute_set_t
		Bytes    int64
	}
	size := C.size_t(unsafe.Sizeof(result))
	if C.fgetattrlist(C.int(f.Fd()), unsafe.Pointer(&attr), unsafe.Pointer(&result), size, C.FSOPT_ATTR_CMN_EXTENDED) != 0 || result.Size != uint32(size) || result.Returned != (C.attribute_set_t{commonattr: attr.commonattr, forkattr: attr.forkattr}) || result.Bytes < 0 || result.Bytes > allocated {
		return nil
	}
	return &result.Bytes
}

// The optional timestamp belongs to this directory, never the immutable files.
const cacheUse = "sbx.last-use"

func lastUse(dir *os.File, r preparedRoot, update bool) (time.Time, error) {
	info, err := dir.Stat()
	if err != nil || storage.Identity(info) != r.Directory {
		return time.Time{}, errCache
	}
	fd := int(dir.Fd())
	prefix := fmt.Sprintf("%s:%s:%d:", r.Reference, r.Manifest, r.Disk.Inode)
	var b [256]byte
	var used time.Time
	n, err := unix.Fgetxattr(fd, cacheUse, b[:])
	flags := unix.XATTR_CREATE
	if err == nil {
		raw, ok := strings.CutPrefix(string(b[:n]), prefix)
		ns, err := strconv.ParseInt(raw, 10, 64)
		if !ok || err != nil || ns <= 0 {
			return used, errCache
		}
		used = time.Unix(0, ns)
		flags = unix.XATTR_REPLACE
	} else if !errors.Is(err, unix.ENOATTR) {
		return used, err
	}
	if update {
		err = unix.Fsetxattr(fd, cacheUse, []byte(prefix+strconv.FormatInt(time.Now().UnixNano(), 10)), flags)
		return used, err
	}
	return used, nil
}

func (p *Prepared) recordUse() {
	dir, err := storage.PrivateDirectory(p.dir)
	if err == nil {
		_, err = lastUse(dir, p.root, true)
		dir.Close()
	}
	if err != nil {
		slog.Warn("could not record prepared cache use", "reference", p.root.Reference, "error", err)
	}
}
