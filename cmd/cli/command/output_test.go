package command_test

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"

	"google.golang.org/protobuf/proto"

	"sbx/cmd/cli/command"
	"sbx/proto/host"
)

func TestInspectionOutput(t *testing.T) {
	id := strings.Repeat("a", 64)
	reply := &host.InspectReply{
		Workspaces: []*host.Workspace{{Id: id, Status: "running", Path: "/a\x1b[2J\n\u202eend", Forward: []uint32{3000}, Reverse: []uint32{8080}}, {Id: "other", Status: "recovery required"}},
		Processes:  []*host.Process{{WorkspaceId: id, Id: "job", Image: "ruby", Command: "git", Status: "running", Isolated: true}},
		Images:     []*host.Image{{Source: "global", Name: "ruby", PackedBytes: proto.Uint64(55 << 20), Status: "built"}, {Source: "workspace", Name: "current", UnpackedBytes: proto.Uint64(2 << 30), Status: "ready"}},
		Cache:      []*host.CacheEntry{{Source: "builtin", Name: "ubuntu", AllocatedBytes: 10 << 20, ExclusiveBytes: proto.Uint64(0), LastUsedUnix: 1700000000}, {Source: "global", Name: "ruby", AllocatedBytes: 12}},
	}
	for args, fields := range map[string][]string{
		"ls":       {id, "running", "recovery required", "3000", "8080", "/a", "end"},
		"ps":       {id, "job", "ruby", "git", "running", "yes"},
		"images":   {"global", "ruby", "55 MiB", "built", "-", "workspace", "current", "2 GiB", "ready"},
		"cache ls": {"builtin", "ubuntu", "10 MiB", "0 B", "2023", "12 B", "?"},
	} {
		s := render(t, args, reply)
		for _, field := range fields {
			if !strings.Contains(s, field) {
				t.Errorf("%s lacks %q: %q", args, field, s)
			}
		}
		if strings.ContainsAny(s, "\x1b\u202e") || strings.Contains(s, "\n\\u202e") {
			t.Errorf("unescaped control sequence: %q", s)
		}
	}
	if got := render(t, "ls --running -q", reply); got != id+"\n" {
		t.Fatal(got)
	}
	if got := render(t, "ps -q", reply); got != "job\n" {
		t.Fatal(got)
	}
	var rows []map[string]any
	got := render(t, "images --format json", reply)
	if err := json.Unmarshal([]byte(got), &rows); err != nil || len(rows) != 2 || rows[0]["name"] != "ruby" || rows[0]["packed_bytes"] != float64(55<<20) {
		t.Fatalf("%s: %v", got, err)
	}
	if got := render(t, "ls --format json", &host.InspectReply{}); strings.TrimSpace(got) != "[]" {
		t.Fatal(got)
	}
}

func render(t *testing.T, args string, reply *host.InspectReply) string {
	t.Helper()
	request, err := command.Parse(strings.Fields(args))
	if err != nil {
		t.Fatal(err)
	}
	var out bytes.Buffer
	if err := request.Print(&out, reply); err != nil {
		t.Fatal(err)
	}
	return out.String()
}
