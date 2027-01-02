package image

import (
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strings"

	"github.com/moby/buildkit/frontend/dockerfile/command"

	"sbx/images/container/builtin"
)

var (
	builtinNames = []string{"ubuntu", "claude", "codex", "pi"}
	globalName   = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$`)
	reservedName = regexp.MustCompile(`^(?:images|build|cache|ls|ps|shell|stop|run|exec|trust|sbx-.*)$`)
	publicBase   = regexp.MustCompile(`^([a-z0-9]+(?:[._/-][a-z0-9]+)*)(?::([a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}))?(?:@sha256:[0-9a-f]{64})?$`)
	bareDigest   = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

func Reference(name string) (string, error) {
	if slices.Contains(builtinNames, name) {
		return "builtin/" + name, nil
	}
	if !globalName.MatchString(name) || reservedName.MatchString(name) {
		return "", fmt.Errorf("invalid or reserved image name %q", name)
	}
	return "global/" + name, nil
}

type Definition struct {
	ref, parent      string
	recipe           []byte
	files            map[string][]byte
	sources, command []string
	downloadCA       bool
}

func Builtin(name string) (*Definition, error) {
	if !slices.Contains(builtinNames, name) {
		return nil, fmt.Errorf("unknown builtin %q", name)
	}
	recipe, err := builtin.Read(name)
	if err != nil {
		return nil, err
	}
	d, err := parseRecipe("builtin/"+name, recipe)
	if err != nil {
		return nil, err
	}
	parent := "builtin/ubuntu"
	if name == "ubuntu" {
		parent = ""
	}
	if d.parent != parent || len(d.sources) != 0 || d.downloadCA != (name != "ubuntu") {
		return nil, fmt.Errorf("unexpected inputs for builtin %s", name)
	}
	return d, nil
}

func (d *Definition) Parent() string { return d.parent }

func managedParent(source string) (string, error) {
	if strings.HasPrefix(source, "sbx/") && strings.HasSuffix(source, ":latest") {
		return Reference(strings.TrimSuffix(source[4:], ":latest"))
	}
	match := publicBase.FindStringSubmatch(source)
	if match == nil || match[1] == "scratch" || match[1] == "sha256" || bareDigest.MatchString(match[1]) {
		return "", errors.New("expected a literal public base or sbx/<name>:latest")
	}
	for _, part := range append(strings.Split(match[1], "/"), strings.ToLower(match[2])) {
		if part == "sbx" || strings.HasPrefix(part, "sbx-") {
			return "", errors.New("managed parents must use sbx/<name>:latest")
		}
	}
	return "", nil
}

const filename = `[a-zA-Z0-9_][a-zA-Z0-9_.-]*`

var (
	plainText    = regexp.MustCompile(`^[\t\n -~]*$`)
	directive    = regexp.MustCompile(`^#\s*[\w.-]+\s*=`)
	continuation = regexp.MustCompile(`^[ \t]+&& [a-zA-Z0-9_/]`)
	nextCommand  = regexp.MustCompile(`^[ \t]+([a-zA-Z0-9_/][a-zA-Z0-9_./-]*)(?:[ \t]|$)`)
	copyLine     = regexp.MustCompile(`^COPY (` + filename + `(?:/` + filename + `)*) (?:/` + filename + `)+/?$`)
	runLine      = regexp.MustCompile(`^RUN [a-zA-Z0-9_/]`)
	envLine      = regexp.MustCompile(`^ENV [a-zA-Z_][a-zA-Z0-9_]*=[a-zA-Z0-9_./:-]+$`)
	cmdLine      = regexp.MustCompile(`^CMD \["[a-zA-Z0-9_./-]+"(?:, *"[a-zA-Z0-9_./-]+")*\]$`)
)

func validContinuation(raw string, afterAnd bool) bool {
	if !afterAnd {
		return continuation.MatchString(raw)
	}
	match := nextCommand.FindStringSubmatch(raw)
	if match == nil {
		return false
	}
	// An indented shell command must not look like a separate build instruction.
	_, isInstruction := command.Commands[strings.ToLower(match[1])]
	return !isInstruction
}

// The approved context must not depend on expansion, a different frontend,
// extra stages, or Dockerfile options interpreted only by the builder.
func parseRecipe(ref string, recipe []byte) (*Definition, error) {
	text := strings.ReplaceAll(string(recipe), "\r\n", "\n")
	if !plainText.MatchString(text) {
		return nil, errors.New("use plain ASCII Containerfile instructions")
	}
	d := &Definition{ref: ref, recipe: recipe}
	var hasBase, pending, afterAnd bool
	for raw := range strings.SplitSeq(text, "\n") {
		line := strings.TrimLeft(raw, " \t")
		if pending && !validContinuation(raw, afterAnd) {
			return nil, errors.New("indent the next RUN command and put && before or after the line break")
		}
		isContinuation := pending
		pending = (pending || strings.HasPrefix(line, "RUN ")) && strings.HasSuffix(line, ` \`)
		afterAnd = pending && strings.HasSuffix(line, ` && \`)
		if pending {
			line = line[:len(line)-1]
		}
		if strings.Contains(line, `\`) || directive.MatchString(line) {
			return nil, errors.New("unsupported escape or parser directive")
		}
		line = strings.TrimRight(line, " \t")
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		if !hasBase {
			source, ok := strings.CutPrefix(line, "FROM ")
			if !ok {
				return nil, errors.New("expected a literal FROM at the start of Containerfile")
			}
			parent, err := managedParent(source)
			if err != nil {
				return nil, err
			}
			d.parent, hasBase = parent, true
			continue
		}
		if command, ok := strings.CutPrefix(line, "RUN --mount=type=secret,id=sbx-download-ca "); ok && !d.downloadCA && strings.HasPrefix(ref, "builtin/") && ref != "builtin/ubuntu" {
			d.downloadCA = true
			line = "RUN " + command
		}
		switch {
		case (isContinuation || runLine.MatchString(line)) && !strings.Contains(line, "<<"):
		case line == "USER root", line == "USER sandbox", envLine.MatchString(line):
		case cmdLine.MatchString(line):
			if err := json.Unmarshal([]byte(line[4:]), &d.command); err != nil {
				return nil, err
			}
		default:
			match := copyLine.FindStringSubmatch(line)
			if match == nil || strings.EqualFold(match[1], "Containerfile") || strings.EqualFold(match[1], "Containerfile.dockerignore") {
				return nil, fmt.Errorf("unsupported Containerfile instruction: %q", strings.Fields(line)[0])
			}
			if !slices.Contains(d.sources, match[1]) {
				d.sources = append(d.sources, match[1])
			}
		}
	}
	if !hasBase || pending {
		return nil, errors.New("incomplete Containerfile")
	}
	return d, nil
}
