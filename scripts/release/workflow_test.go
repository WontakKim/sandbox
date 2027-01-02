package main

import (
	"maps"
	"os"
	"regexp"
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
		On               map[string]struct{ Branches []string }
		Permissions, Env values
		Jobs             map[string]struct {
			If, Needs                              string
			Env, Outputs, Permissions, Concurrency values
			Steps                                  []struct {
				Uses, Run, ID, If string
				Env, With         values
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
	if workflowExpression(check.Outputs["tag"]) != "steps.version.outputs.tag" ||
		workflowExpression(check.Outputs["source_sha256"]) != "steps.version.outputs.source_sha256" {
		t.Error("the check job must export the checked tag and digest")
	}
	for name, job := range workflow.Jobs {
		var checkedOut, invoked bool
		var binary string
		for _, step := range job.Steps {
			// Only count steps guaranteed by the normal success path, not arbitrary predicates.
			if step.If != "" && !runsOnSuccess(step.If) {
				continue
			}
			if strings.HasPrefix(step.Uses, "actions/checkout@") {
				checkedOut = workflowExpression(step.With["ref"]) == "github.sha" && step.With["persist-credentials"] == "false"
			}
			args := strings.Fields(step.Run)
			if checkedOut && len(args) > 2 && args[0] == "go" && args[1] == "build" && args[len(args)-1] == "./scripts/release" {
				if i := slices.Index(args, "-o"); i >= 0 && i+1 < len(args)-1 {
					binary = args[i+1]
				}
			}
			if binary == "" || !slices.Equal(args, []string{binary, name}) {
				continue
			}
			// Only BEFORE can come from workflow scope: needs is job-specific and the token must be step-local.
			env := values{"BEFORE": workflow.Env["BEFORE"]}
			maps.Copy(env, job.Env)
			maps.Copy(env, step.Env)
			switch name {
			case "check":
				invoked = step.ID == "version" && workflowExpression(env["BEFORE"]) == "github.event.before"
			case "publish":
				invoked = workflowExpression(env["TAG"]) == "needs.check.outputs.tag" &&
					workflowExpression(env["SOURCE_SHA256"]) == "needs.check.outputs.source_sha256" &&
					isGitHubToken(workflowExpression(step.Env["GH_TOKEN"]))
			}
			if !invoked {
				break
			}
		}
		if !invoked {
			t.Errorf("%s must check out the event commit, build the Go command and run it with the job inputs", name)
		}
	}
	// Include aliases and fields outside the typed job checks, but not YAML comments.
	var parsed map[string]any
	if err := yaml.Load(data, &parsed); err != nil {
		t.Fatal(err)
	}
	if countTokenReferences(parsed) != 1 {
		t.Error("expose the token only to the publication command")
	}
}

var (
	workflowProperty = regexp.MustCompile(`\s*(?:\.\s*([\w-]+)|\[\s*'([\w-]+)'\s*\])`)
	interpolation    = regexp.MustCompile(`\$\{\{(?:'[^']*'|[^'])*?\}\}`)
	literalOrPath    = regexp.MustCompile(`'(?:[^']|'')*'|[\w-]+(?:\.[\w-]+)+`)
)

// Normalize dot and literal index access inside expressions. Surrounding text changes the input.
func workflowExpression(value string) string {
	if !strings.HasPrefix(value, "${{") || !strings.HasSuffix(value, "}}") {
		return ""
	}
	body := strings.TrimSpace(value[3 : len(value)-2])
	return strings.ToLower(workflowProperty.ReplaceAllString(body, ".$1$2"))
}

func runsOnSuccess(condition string) bool {
	condition = strings.TrimSpace(condition)
	if strings.HasPrefix(condition, "${{") {
		condition = workflowExpression(condition)
	}
	return strings.EqualFold(condition, "true") || strings.EqualFold(condition, "success()")
}

func isGitHubToken(path string) bool {
	return path == "github.token" || path == "secrets.github_token"
}

// Count explicit context references, not strings that only spell a token path.
func countTokenReferences(value any) int {
	count := 0
	switch value := value.(type) {
	case map[string]any:
		for key, child := range value {
			// GitHub accepts bare expressions in if conditions.
			if condition, ok := child.(string); key == "if" && ok && !strings.Contains(condition, "${{") {
				child = "${{" + condition + "}}"
			}
			count += countTokenReferences(child)
		}
	case []any:
		for _, child := range value {
			count += countTokenReferences(child)
		}
	case string:
		for _, expression := range interpolation.FindAllString(value, -1) {
			for _, path := range literalOrPath.FindAllString(workflowExpression(expression), -1) {
				if isGitHubToken(path) {
					count++
				}
			}
		}
	}
	return count
}
