package command_test

import (
	"os"
	"strings"
	"testing"

	"google.golang.org/protobuf/proto"

	"sbx/cmd/cli/command"
	"sbx/proto/host"
)

func TestInspect(t *testing.T) {
	cwd, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	id := strings.Repeat("b", 64)
	for _, tc := range []struct {
		args    string
		want    *host.InspectRequest
		format  string
		running bool
	}{
		{"ls", &host.InspectRequest{View: host.InspectRequest_WORKSPACES}, "table", false},
		{"ls --running -q " + id, &host.InspectRequest{View: host.InspectRequest_WORKSPACES, Id: id}, "quiet", true},
		{"ps --format=json", &host.InspectRequest{View: host.InspectRequest_PROCESSES}, "json", false},
		{"ps abcdef123456 --image ruby --quiet", &host.InspectRequest{View: host.InspectRequest_PROCESSES, Id: "abcdef123456", Image: "ruby"}, "quiet", false},
		{"images --format table", &host.InspectRequest{View: host.InspectRequest_IMAGES, Workspace: cwd}, "table", false},
		{"cache ls", &host.InspectRequest{View: host.InspectRequest_CACHE}, "table", false},
	} {
		got, err := command.Parse(strings.Fields(tc.args))
		if err != nil || !proto.Equal(got.Inspect, tc.want) || got.Format != tc.format || got.Running != tc.running {
			t.Errorf("%s: %+v, %v", tc.args, got, err)
		}
	}
}

func TestChanges(t *testing.T) {
	cwd, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	ids := map[string]bool{}
	for _, tc := range []struct {
		args string
		want *host.Change
	}{
		{"build", &host.Change{Action: &host.Change_Build{Build: &host.Build{Workspace: cwd}}}},
		{"build ruby --no-config -w /work", &host.Change{Action: &host.Change_Build{Build: &host.Build{Workspace: "/work", Image: "ruby", NoConfig: true}}}},
		{"stop", &host.Change{Action: &host.Change_Stop{Stop: &host.Stop{Workspace: cwd}}}},
		{"stop --all", &host.Change{Action: &host.Change_Stop{Stop: &host.Stop{All: true}}}},
		{"stop -af", &host.Change{Action: &host.Change_Stop{Stop: &host.Stop{All: true, Force: true}}}},
		{"stop --workspace /work -f", &host.Change{Action: &host.Change_Stop{Stop: &host.Stop{Workspace: "/work", Force: true}}}},
		{"stop 123456abcdef --force", &host.Change{Action: &host.Change_Stop{Stop: &host.Stop{Id: "123456abcdef", Force: true}}}},
		{"stop -- 123456abcdef", &host.Change{Action: &host.Change_Stop{Stop: &host.Stop{Id: "123456abcdef"}}}},
		{"cache remove claude", &host.Change{Action: &host.Change_Remove{Remove: &host.RemoveCache{Workspace: cwd, Image: "claude"}}}},
		{"cache remove .", &host.Change{Action: &host.Change_Remove{Remove: &host.RemoveCache{Workspace: cwd, Image: "."}}}},
		{"cache prune --all", &host.Change{Action: &host.Change_Prune{Prune: &host.PruneCache{All: true}}}},
		{"cache prune", &host.Change{Action: &host.Change_Prune{Prune: &host.PruneCache{}}}},
		{"trust revoke", &host.Change{Action: &host.Change_Revoke{Revoke: &host.RevokeTrust{Workspace: cwd}}}},
	} {
		got, err := command.Parse(strings.Fields(tc.args))
		id := got.Change.GetOperationId()
		tc.want.OperationId = id
		if err != nil || id == "" || ids[id] || !proto.Equal(got.Change, tc.want) {
			t.Errorf("%s: %v, %v", tc.args, got.Change, err)
		}
		ids[id] = true
	}
}

func TestMissingOptionValue(t *testing.T) {
	for _, tc := range []struct {
		command, option string
		supported       bool
	}{
		{"ps", "--image", true}, {"stop", "--image", false},
		{"stop", "-w", true}, {"ls", "-w", false},
		{"images", "--format", true}, {"build", "--format", false},
		{"run", "--forward", true}, {"ps", "--forward", false},
	} {
		_, err := command.Parse([]string{tc.command, tc.option})
		if err == nil || strings.Contains(err.Error(), "requires a value") != tc.supported {
			t.Errorf("%s %s: only a supported option should ask for a value, got %v", tc.command, tc.option, err)
		}
	}
}

func TestManagementBoundaries(t *testing.T) {
	reject(t, []string{"cache prune", "--all"})
	reject(t, []string{"trust revoke"})
	for _, args := range []string{
		"ls -- private", "ls -f 3000", "ls -q --format json", "ls --format quiet", "ls ABCDEF123456", "ps abc", "ps --running", "ps -q --format table", "ps --image ../bad",
		"images -q", "images --format arbitrary", "images -- private", "build --image ruby", "build ruby -- x", "build ../image", "build -r 3000", "build -i",
		"stop -a 123456abcdef", "stop -w . --all", "stop 123456abcdef -w .", "stop -f 3000", "stop -f -- --all", "stop --force=yes", "stop --no-config",
		"cache", "cache remove", "cache remove --all", "cache remove ..", "cache remove a b", "cache prune --force", "cache ls --all", "trust revoke --all", "trust allow", "vm start",
	} {
		reject(t, strings.Fields(args))
	}
}
