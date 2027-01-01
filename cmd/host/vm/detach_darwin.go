package vm

// #include <libproc.h>
// #include <stdlib.h>
import "C"

import (
	"errors"
	"os"
	"sync"
	"unsafe"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
)

// Detached is the proof callback for state.Owner.Finish and state.Store.Recover.
func Detached(r state.Record) error {
	if !validRun.MatchString(r.RunID) || r.Disk.ReadOnly {
		return state.ErrRecovery
	}
	return CheckDetached(r.Disk)
}

// CheckDetached requires exclusive lifecycle ownership. Darwin's path inventory
// must include our control descriptor and no other process, including the VZ
// service which holds the working disk open for the lifetime of a running VM.
func CheckDetached(disk storage.Disk) error {
	if _, ok := attaching.Load(disk.ID); ok {
		return errPending
	}
	return checkIdle(disk)
}

var ErrDiskInUse = errors.New("another process has the working disk open")

var attaching sync.Map
var errPending = errors.New("native VM attachment has not settled; preserve the disk")

func checkIdle(disk storage.Disk) error {
	if err := disk.Check(); err != nil {
		return err
	}
	f, err := os.OpenFile(disk.Path, unix.O_NOFOLLOW_ANY|unix.O_NONBLOCK, 0)
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return err
	}
	if storage.Identity(info) != disk.ID {
		return errors.New("working disk changed during detachment check")
	}
	name := C.CString(disk.Path)
	defer C.free(unsafe.Pointer(name))
	var holders [2]C.pid_t
	n := C.proc_listpidspath(C.PROC_ALL_PIDS, 0, name, 0, unsafe.Pointer(&holders[0]), C.int(unsafe.Sizeof(holders)))
	if int(n) == int(unsafe.Sizeof(holders)) && holders[0] != holders[1] {
		return ErrDiskInUse
	}
	if int(n) != int(unsafe.Sizeof(holders[0])) || int(holders[0]) != os.Getpid() {
		return errors.New("cannot confirm exclusive access to the working disk")
	}
	if err := unix.Flock(int(f.Fd()), unix.LOCK_EX|unix.LOCK_NB); err != nil {
		return err
	}
	return disk.Check()
}
