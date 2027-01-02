package bootstrap

import (
	"reflect"
	"testing"

	"sbx/proto/guest"
)

func TestDiskCommands(t *testing.T) {
	const size = 256 << 20
	disk := &guest.Disk{Id: "new-abc", SizeBytes: size, Kind: guest.Disk_NEW}
	blank := Device{Serial: disk.Id, Size: size, Blank: true}
	var calls []string
	run := func(tool string, args ...string) error {
		if args[len(args)-1] != "/dev/vdb" {
			t.Fatalf("unexpected disk %v", args)
		}
		calls = append(calls, tool)
		return nil
	}
	for _, bad := range []Device{{Serial: "wrong", Size: size, Blank: true},
		{Serial: disk.Id, Size: size + 512, Blank: true},
		{Serial: disk.Id, Size: size},
		{Serial: disk.Id, Size: size, Blank: true, ReadOnly: true},
		{Serial: disk.Id, Size: size, Blank: true, InUse: true}} {
		if err := Initialize(guest.Mode_RUNTIME, disk, bad, run); err == nil || len(calls) > 0 {
			t.Fatalf("unsafe action %v on %+v", calls, bad)
		}
	}
	if err := Initialize(guest.Mode_RUNTIME, disk, blank, run); err != nil || !reflect.DeepEqual(calls, []string{"/sbin/mkfs.ext4"}) {
		t.Fatalf("%v: %v", calls, err)
	}
	calls = nil
	disk.Kind = guest.Disk_PARENT
	parent := Device{Serial: disk.Id, Size: size}
	for _, mode := range []guest.Mode{guest.Mode_BUILDER, guest.Mode_RUNTIME} {
		if err := Initialize(mode, disk, parent, run); err == nil || len(calls) > 0 {
			t.Fatalf("parent permitted: %v", mode)
		}
	}
	if err := Initialize(guest.Mode_PREPARATION, disk, parent, run); err != nil ||
		!reflect.DeepEqual(calls, []string{
			"/sbin/e2fsck",
			"/sbin/resize2fs",
		}) {
		t.Fatalf("%v: %v", calls, err)
	}
}
