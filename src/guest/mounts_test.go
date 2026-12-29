package main

import (
	"strings"
	"testing"
)

const anchorMounts = `25 1 253:32 / /run/sbx-data rw,nosuid - ext4 /dev/vdc rw
26 1 0:41 /projects /workspace rw - virtiofs host rw
27 26 0:41 /projects/.sbx /workspace/.sbx ro - virtiofs host rw
28 1 0:42 /files/my\040file /mnt/share\0401 ro - virtiofs host rw
29 1 0:43 /cache /home/sandbox/data rw - virtiofs host rw
`

func TestUserMounts(t *testing.T) {
	const table = `73 24 0:53 / / rw,relatime - overlay overlay rw
74 73 0:41 /projects /workspace rw,nosuid,nodev - virtiofs host rw
75 74 0:41 /projects/.sbx /workspace/.sbx ro,nosuid,nodev - virtiofs host rw
76 73 0:42 /files/my\040file /mnt/share\0401 ro,nosuid,nodev - virtiofs host rw
`
	grants := []share{{"/mnt/share 1", "file", false}}
	if err := verifyUserMounts(table, grants); err != nil {
		t.Fatal(err)
	}
	for _, change := range [][2]string{
		{"/projects/.sbx", "/projects/redirect"}, {"/workspace/.sbx", "/workspace/private"},
		{"/.sbx ro,", "/.sbx rw,"}, {"/.sbx ro,", "/.sbx ro,rw,"},
		{"/workspace rw,", "/workspace ro,"}, {`/mnt/share\0401 ro,`, `/mnt/share\0401 rw,`},
		{"0:41 /projects/.sbx", "0:53 /projects/.sbx"},
	} {
		if err := verifyUserMounts(strings.Replace(table, change[0], change[1], 1), grants); err == nil {
			t.Fatal("accepted", change)
		}
	}
	if err := verifyUserMounts(table+"77 73 0:43 /cache /home/sandbox/data rw - virtiofs host rw\n", grants); err == nil {
		t.Fatal("accepted unrequested anchor grant")
	}
	if err := verifyUserMounts(strings.Replace(table, strings.Split(table, "\n")[2]+"\n", "", 1), grants); err == nil {
		t.Fatal("missing settings protection")
	}
}

func TestRootNamespaceMappings(t *testing.T) {
	grants := []share{{"/mnt/share 1", "file", false}, {"/home/sandbox/data", "directory", true}}
	m, err := anchorSources(anchorMounts, grants)
	if err != nil || m[workspace] != "/run/virtiofs/projects" || m[settings] != "/run/virtiofs/projects/.sbx" || m["/mnt/share 1"] != "/run/virtiofs/files/my file" || m["/home/sandbox/data"] != "/run/virtiofs/cache" {
		t.Fatal("missing native virtiofs source", m, err)
	}
}

func TestAnchorMounts(t *testing.T) {
	grants := []share{{"/mnt/share 1", "file", false}, {"/home/sandbox/data", "directory", true}}
	device, err := anchorSources(anchorMounts, grants)
	if err != nil || device[dataMount] != "/dev/vdc" {
		t.Fatalf("device %s, error %v", device, err)
	}
	for _, change := range [][2]string{
		{"ext4", "tmpfs"}, {"/dev/vdc", "/dev/vda"}, {"/projects/.sbx", "/other"},
		{"/.sbx ro", "/.sbx rw"}, {"/workspace rw", "/workspace ro"},
		{`/mnt/share\0401 ro`, `/mnt/share\0401 rw`}, {"/files/my", "/files/../my"}, {"/cache", "/cache/sub"},
	} {
		if _, err := anchorSources(strings.Replace(anchorMounts, change[0], change[1], 1), grants); err == nil {
			t.Errorf("accepted %v", change)
		}
	}
	if _, err := anchorSources(anchorMounts+anchorMounts, grants); err == nil {
		t.Fatal("accepted shadowed mount")
	}
	for _, grants := range [][]share{{{"/opt/sbx", "directory", true}}, {{"/mnt/../etc", "file", false}}, {{"/home/sandbox/data", "file", true}, {"/home/sandbox/data/nested", "file", true}}} {
		if err := checkShares(grants, grants); err == nil {
			t.Fatalf("unsafe grants: %+v", grants)
		}
	}
	if err := checkShares(grants, grants[1:]); err != nil {
		t.Fatal(err)
	}
	if err := checkShares(grants, []share{{"/mnt/share 1", "file", true}}); err == nil {
		t.Fatal("expanded a read-only grant")
	}
}
