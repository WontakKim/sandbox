package command_test

import (
	"bufio"
	"bytes"
	"encoding/json"
	"os"
	"regexp"
	"strings"
	"testing"

	"github.com/creack/pty"
	"google.golang.org/protobuf/proto"

	"sbx/cmd/cli/command"
	"sbx/cmd/cli/internal/termtest"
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

func TestInventoryHeaders(t *testing.T) {
	enableColor(t)
	for args, want := range map[string]string{
		"ls":       "ID STATUS PROCESSES FORWARD REVERSE PROJECT",
		"ps":       "ID WORKSPACE IMAGE ISOLATED STATUS STARTED COMMAND",
		"images":   "SOURCE NAME PACKED UNPACKED STATUS",
		"cache ls": "SOURCE NAME ALLOCATED EXCLUSIVE LAST USED",
	} {
		for _, columns := range []uint16{120, 32} {
			got := renderTerminal(t, args, &host.InspectReply{}, columns)
			plain, styles := termtest.Styles(t, got)
			if strings.Join(strings.Fields(plain), " ") != want {
				t.Errorf("%s: want borderless labels, got %q", args, got)
			}
			for i, r := range plain {
				if r != ' ' && r != '\n' && !styles[i].Bold {
					t.Fatalf("%s: unstyled header at %q", args, plain[i:])
				}
			}
			for line := range strings.Lines(plain) {
				if len(strings.TrimSuffix(line, "\n")) > int(columns) {
					t.Errorf("%s: headers exceed %d columns: %q", args, columns, got)
				}
			}
		}
	}
}

func TestInventoryStatusStyles(t *testing.T) {
	enableColor(t)
	for _, tc := range []struct {
		args, status string
		style        termtest.Style
	}{
		{"ls", "starting", termtest.Style{Color: 36}},
		{"ls", "running", termtest.Style{Color: 32}},
		{"ls", "stopping", termtest.Style{Color: 33}},
		{"ls", "recovery required", termtest.Style{Bold: true, Color: 31}},
		{"ps", "running", termtest.Style{Color: 32}},
		{"images", "available", termtest.Style{Dim: true}},
		{"images", "ready", termtest.Style{Color: 32}},
		{"images", "built", termtest.Style{Color: 36}},
		{"images", "outdated", termtest.Style{Color: 33}},
		{"images", "unavailable; check project trust and .sbx/Containerfile", termtest.Style{Color: 31}},
	} {
		reply := &host.InspectReply{
			Workspaces: []*host.Workspace{{Id: "ws", Status: tc.status, Path: "/ready\x1b[2J\n\u202eend"}},
			Processes:  []*host.Process{{Id: "job", WorkspaceId: "ws", Image: "ready", Command: "running", Status: tc.status}},
			Images:     []*host.Image{{Source: "global", Name: "running", Status: tc.status}},
		}
		for _, columns := range []uint16{160, 32} {
			got := renderTerminal(t, tc.args, reply, columns)
			plain, styles := termtest.Styles(t, got)
			start := strings.Index(plain, tc.status)
			if start < 0 || strings.Contains(plain, "\x1b") {
				t.Fatalf("%s: unsafe output or missing %q in %q", tc.args, tc.status, got)
			}
			rowStart := strings.IndexByte(plain, '\n') + 1
			for i, r := range plain {
				if r == ' ' || r == '\n' {
					continue
				}
				var want termtest.Style
				if i >= start && i < start+len(tc.status) {
					want = tc.style
				} else if columns == 32 || i < rowStart {
					continue // Stacked records and headers also style their field labels.
				}
				if styles[i] != want {
					t.Fatalf("%s: want %+v at %q in %q", tc.args, want, plain[i:], got)
				}
			}
			if tc.args == "ls" && !strings.Contains(plain, `/ready\x1b[2J\n\u202eend`) {
				t.Errorf("unsafe project path: %q", plain)
			}
		}
	}
}

func TestInventoryAlignment(t *testing.T) {
	enableColor(t)
	reply := &host.InspectReply{
		Workspaces: []*host.Workspace{
			{Id: "foo", Status: "running", ProcessCount: 3, Path: "/a"},
			{Id: "bar", Status: "recovery required", ProcessCount: 14, Path: "/b"},
		},
		Images: []*host.Image{
			{Source: "builtin", Name: "界界界", PackedBytes: proto.Uint64(42 << 20), UnpackedBytes: proto.Uint64(2 << 30), Status: "ready"},
			{Source: "global", Name: "e\u0301", PackedBytes: proto.Uint64(7), Status: "built"},
		},
		Cache: []*host.CacheEntry{
			{Source: "builtin", Name: "ruby", AllocatedBytes: 15 << 20, ExclusiveBytes: proto.Uint64(0)},
			{Source: "global", Name: "dev", AllocatedBytes: 8, ExclusiveBytes: proto.Uint64(245 << 10)},
		},
	}
	plain := regexp.MustCompile(`\x1b\[[0-9;]*m`)
	for _, tc := range []struct{ args, heading, first, second string }{
		{"ls", "PROCESSES", "3", "14"},
		{"images", "PACKED", "42 MiB", "7 B"}, {"images", "UNPACKED", "2 GiB", "-"},
		{"cache ls", "ALLOCATED", "15 MiB", "8 B"}, {"cache ls", "EXCLUSIVE", "0 B", "245 KiB"},
	} {
		got := renderTerminal(t, tc.args, reply, 120)
		// Express this fixture's double-width and combining characters in ASCII cells.
		cells := strings.NewReplacer("界", "xx", "e\u0301", "e").Replace(plain.ReplaceAllString(got, ""))
		lines := strings.Split(strings.TrimSpace(cells), "\n")
		if len(lines) != 3 || !strings.Contains(cells, tc.heading) {
			t.Fatalf("want a heading and two rows: %q", got)
		}
		edge := strings.Index(lines[0], tc.heading) + len(tc.heading)
		for i, value := range []string{tc.first, tc.second} {
			start := strings.Index(lines[i+1], value)
			if start < 0 || start+len(value) != edge {
				t.Errorf("%s: %q must end under %s:\n%s", tc.args, value, tc.heading, cells)
			}
		}
	}
}

func TestInventoryWorkspacePrefixes(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	shared := strings.Repeat("a", 63)
	first, second := shared+"1", shared+"2"
	unique := strings.Repeat("b", 64)
	reply := &host.InspectReply{Workspaces: []*host.Workspace{
		{Id: first, Status: "running", Path: "/first"},
		{Id: second, Status: "stopping", Path: "/second"},
		{Id: unique, Status: "running", Path: "/third"},
	}}
	for _, args := range []string{"ls", "ls --running"} {
		got := renderTerminal(t, args, reply, 160)
		// Even the hidden stopping Workspace can make a copied selector ambiguous.
		if !strings.Contains(got, first) || strings.Contains(got, second) != (args == "ls") {
			t.Errorf("%s: colliding IDs or incorrect filter: %q", args, got)
		}
		assertShortID(t, got, unique)
	}
	if got := renderTerminal(t, "ls", reply, 20); !strings.Contains(got, first) || !strings.Contains(got, second) {
		t.Errorf("narrow layout cut or split a colliding ID: %q", got)
	}
	// The Host returns only the selected Workspace; a shorter ID can be ambiguous.
	selected := &host.InspectReply{Workspaces: reply.Workspaces[:1]}
	if got := renderTerminal(t, "ls "+first, selected, 160); !strings.Contains(got, first) {
		t.Errorf("lost the distinguishing digit of the supplied selector: %q", got)
	}
}

func TestInventoryRepeatedWorkspace(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	id := strings.Repeat("f", 64)
	process := "r7dqk4v6ewv3anzpxb65jev35q"
	reply := &host.InspectReply{Processes: []*host.Process{
		{WorkspaceId: id, Id: process, Status: "running"},
		{WorkspaceId: id, Id: "job", Status: "running"},
	}}
	got := renderTerminal(t, "ps", reply, 160)
	short := assertShortID(t, got, id)
	count := 0
	for _, token := range strings.Fields(got) {
		if token == short {
			count++
		}
	}
	if count != 2 || !strings.Contains(got, process) {
		t.Errorf("expected two identical Workspace references and the opaque Process ID: %q", got)
	}
}

func TestInventoryCacheWorkspace(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	id := strings.Repeat("d", 64)
	name := strings.Repeat("e", 63)
	reply := &host.InspectReply{Cache: []*host.CacheEntry{
		{Source: "workspace", Name: id}, {Source: "global", Name: name},
	}}
	got := renderTerminal(t, "cache ls", reply, 160)
	assertShortID(t, got, id)
	if !strings.Contains(got, name) {
		t.Errorf("shortened a global image name: %q", got)
	}
}

func assertShortID(t *testing.T, output, id string) string {
	t.Helper()
	if strings.Contains(output, id) {
		t.Fatalf("unexpected full ID %s: %q", id, output)
	}
	for _, token := range strings.Fields(output) {
		if len(token) >= 12 && len(token) < len(id) && strings.HasPrefix(id, token) {
			return token
		}
	}
	t.Fatalf("missing copyable short prefix for %s: %q", id, output)
	return ""
}

func TestInventoryProjectPaths(t *testing.T) {
	t.Setenv("HOME", "/home/dev")
	enableColor(t)
	reply := &host.InspectReply{Workspaces: []*host.Workspace{
		{Path: "/home/dev"}, {Path: "/home/dev/界\x1b[1m"}, {Path: "/home/developer/repo"},
	}}
	got := renderTerminal(t, "ls", reply, 120)
	for _, path := range []string{"~", `~/界\x1b[1m`, "/home/developer/repo"} {
		if !strings.Contains(got, path+"\n") {
			t.Errorf("expected project %q in %q", path, got)
		}
	}
}

func TestInventoryNarrowTerminal(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	const columns = 32
	const process = "r7dqk4v6ewv3anzpxb65jev35q"
	reply := &host.InspectReply{
		Workspaces: []*host.Workspace{
			{Id: "ws1", Status: "running", Path: "/a/project/with a long name"},
			{Id: "ws2", Status: "starting", Path: "/b"},
		},
		Processes: []*host.Process{{WorkspaceId: "ws1", Id: process, Image: "ruby", Command: "sh", Status: "running"}},
		Images:    []*host.Image{{Source: "global", Name: "ruby", Status: "built"}},
		Cache:     []*host.CacheEntry{{Source: "builtin", Name: "base", AllocatedBytes: 50}},
	}
	for args, pairs := range map[string][]string{
		"ls":       {"ID", "ws1", "STATUS", "running", "PROJECT", "/a/project/with a long name", "ID", "ws2", "STATUS", "starting", "PROJECT", "/b"},
		"ps":       {"ID", process, "WORKSPACE", "ws1", "IMAGE", "ruby", "COMMAND", "sh"},
		"images":   {"SOURCE", "global", "NAME", "ruby", "STATUS", "built"},
		"cache ls": {"SOURCE", "builtin", "NAME", "base", "ALLOCATED", "50 B", "LAST USED", "?"},
	} {
		got := renderTerminal(t, args, reply, columns)
		rest := got
		for _, field := range pairs {
			var ok bool
			_, rest, ok = strings.Cut(rest, field)
			if !ok {
				t.Errorf("%s: missing or misplaced %q in stacked records: %q", args, field, got)
				break
			}
		}
		for line := range strings.Lines(got) {
			if len(strings.TrimSuffix(line, "\n")) > columns || strings.Contains(line, "\x1b") {
				t.Errorf("%s: expected plain ASCII fitting %d columns: %q", args, columns, line)
			}
		}
	}
}

func TestInventoryMachineOutput(t *testing.T) {
	enableColor(t)
	t.Setenv("HOME", "/home/dev")
	id := strings.Repeat("a", 64)
	process := "r7dqk4v6ewv3anzpxb65jev35q"
	reply := &host.InspectReply{
		Workspaces: []*host.Workspace{{Id: id, Status: "running", Path: "/home/dev/project"}},
		Processes:  []*host.Process{{Id: process, WorkspaceId: id, Status: "running"}},
		Cache:      []*host.CacheEntry{{Source: "workspace", Name: id}},
	}
	for args, want := range map[string]string{"ls": id, "ps": process, "cache ls": id} {
		got := render(t, args, reply)
		if !strings.Contains(got, id) || !strings.Contains(got, want) || strings.Contains(got, "\x1b") || args == "ls" && !strings.Contains(got, "/home/dev/project") {
			t.Errorf("redirected %s: %q", args, got)
		}
		if args == "cache ls" {
			continue
		}
		if quiet := renderTerminal(t, args+" -q", reply, 36); quiet != want+"\n" {
			t.Errorf("%s -q: %q", args, quiet)
		}
		data := renderTerminal(t, args+" --format json", reply, 36)
		var rows []map[string]any
		if err := json.Unmarshal([]byte(data), &rows); err != nil || len(rows) != 1 {
			t.Fatalf("%s: expected one JSON row, got %q: %v", args, data, err)
		}
		if rows[0]["id"] != want || args == "ls" && rows[0]["path"] != "/home/dev/project" || args == "ps" && rows[0]["workspace_id"] != id {
			t.Errorf("%s JSON: %q", args, data)
		}
	}
	t.Setenv("NO_COLOR", "")
	if got := renderTerminal(t, "ls", reply, 160); strings.Contains(got, "\x1b") {
		t.Errorf("unexpected styles with NO_COLOR: %q", got)
	}
}

func enableColor(t *testing.T) {
	t.Helper()
	t.Setenv("TERM", "xterm")
	t.Setenv("NO_COLOR", "")
	if err := os.Unsetenv("NO_COLOR"); err != nil {
		t.Fatal(err)
	}
}

func renderTerminal(t *testing.T, args string, reply *host.InspectReply, columns uint16) string {
	t.Helper()
	request, err := command.Parse(strings.Fields(args))
	if err != nil {
		t.Fatal(err)
	}
	master, slave, err := pty.Open()
	if err != nil {
		t.Fatal(err)
	}
	defer master.Close()
	defer slave.Close()
	if err := pty.Setsize(master, &pty.Winsize{Rows: 24, Cols: columns}); err != nil {
		t.Fatal(err)
	}
	if err := request.Print(slave, reply); err != nil {
		t.Fatal(err)
	}
	if _, err := slave.WriteString("\x00"); err != nil {
		t.Fatal(err)
	}
	text, err := bufio.NewReader(master).ReadString(0)
	if err != nil {
		t.Fatal(err)
	}
	return strings.ReplaceAll(strings.TrimSuffix(text, "\x00"), "\r\n", "\n")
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
