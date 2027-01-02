package main

import (
	"maps"
	"os"
	"slices"
	"strings"
	"testing"

	"go.yaml.in/yaml/v4"
)

func TestReleaseWorkflow(t *testing.T) {
	data, err := os.ReadFile("../../.github/workflows/release.yml")
	if err != nil {
		t.Fatal(err)
	}
	type values = map[string]string
	var workflow struct {
		On          map[string]struct{ Branches []string }
		Permissions values
		Jobs        map[string]struct {
			If, Needs                              string
			Env, Outputs, Permissions, Concurrency values
			Steps                                  []struct {
				Uses, Run, ID string
				Env, With     values
			}
		}
	}
	if err := yaml.Load(data, &workflow); err != nil {
		t.Fatal(err)
	}
	if _, manual := workflow.On["workflow_dispatch"]; !manual || len(workflow.On) != 2 || !slices.Equal(workflow.On["push"].Branches, []string{"main"}) {
		t.Error("expected only main pushes and manual dispatch")
	}
	check, publish := workflow.Jobs["check"], workflow.Jobs["publish"]
	// Preserve the reviewed job gates; these expressions are evaluated by GitHub, not the CLI.
	gate := "github.ref == 'refs/heads/main' && github.server_url == 'https://github.com' && github.event.repository.visibility == 'public' && !github.event.deleted && !github.event.forced"
	if strings.Join(strings.Fields(check.If), " ") != gate || publish.Needs != "check" || publish.If != "needs.check.outputs.tag != ''" {
		t.Error("release eligibility or checked-tag gate changed")
	}
	if !maps.Equal(workflow.Permissions, values{"contents": "read"}) || len(check.Permissions) != 0 ||
		!maps.Equal(publish.Permissions, values{"contents": "write"}) {
		t.Error("only the publish job may write")
	}
	// GitHub serializes publish jobs across workflow revisions only if they share the same group.
	if publish.Concurrency["group"] != "sbx-release" || publish.Concurrency["cancel-in-progress"] != "false" {
		t.Error("publish jobs must share the sbx-release group without canceling an active release")
	}
	if check.Outputs["tag"] != "${{ steps.version.outputs.tag }}" || check.Outputs["source_sha256"] != "${{ steps.version.outputs.source_sha256 }}" ||
		publish.Env["TAG"] != "${{ needs.check.outputs.tag }}" || publish.Env["SOURCE_SHA256"] != "${{ needs.check.outputs.source_sha256 }}" {
		t.Error("publication must consume the checked tag and digest")
	}
	for name, job := range workflow.Jobs {
		var checkedOut, invoked bool
		var binary string
		for _, step := range job.Steps {
			if strings.HasPrefix(step.Uses, "actions/checkout@") {
				checkedOut = step.With["ref"] == "${{ github.sha }}" && step.With["persist-credentials"] == "false"
			}
			args := strings.Fields(step.Run)
			if checkedOut && len(args) > 2 && args[0] == "go" && args[1] == "build" && args[len(args)-1] == "./scripts/release" {
				if i := slices.Index(args, "-o"); i >= 0 && i+1 < len(args)-1 {
					binary = args[i+1]
				}
			}
			if binary != "" && slices.Equal(args, []string{binary, name}) {
				invoked = name == "check" && step.ID == "version" && step.Env["BEFORE"] == "${{ github.event.before }}" ||
					name == "publish" && step.Env["GH_TOKEN"] == "${{ github.token }}"
			}
		}
		if !invoked {
			t.Errorf("%s must check out the event commit, build the Go command and run it with the job inputs", name)
		}
	}
	if strings.Count(string(data), "${{ github.token }}") != 1 {
		t.Error("expose the token only to the publication command")
	}
}
