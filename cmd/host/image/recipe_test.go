package image

import (
	"slices"
	"strings"
	"testing"
)

func TestRecipe(t *testing.T) {
	for _, source := range []string{"ubuntu:24.04", "alpine", "ghcr.io/org/tool:1.2", "docker.io/library/ubuntu@sha256:" + strings.Repeat("a", 64)} {
		d, err := parseRecipe("global/dev", []byte("FROM "+source+"\n"))
		if err != nil || d.Parent() != "" {
			t.Fatalf("public base %q: %v, %v", source, d, err)
		}
	}
	for source, want := range map[string]string{"ubuntu": "builtin/ubuntu", "java": "global/java", "0": "global/0", "code--2": "global/code--2"} {
		recipe := "# comment\r\nFROM sbx/" + source + ":latest\nUSER root\nRUN apt-get update \\\n    && apt-get install -y clang\nUSER sandbox\nENV MODE=dev\nCOPY bin/x /opt/bin/\nCOPY config /etc/conf\nCOPY config /opt/config\nCMD [\"clang\", \"--version\"]\n"
		d, err := parseRecipe("global/dev", []byte(recipe))
		if err != nil || d.Parent() != want || !slices.Equal(d.sources, []string{"bin/x", "config"}) || !slices.Equal(d.command, []string{"clang", "--version"}) {
			t.Fatalf("managed base %s: %+v, %v", source, d, err)
		}
	}
}

func TestRecipeCaptureRunContinuation(t *testing.T) {
	t.Run("global", func(t *testing.T) {
		const recipe = `FROM sbx/ubuntu:latest

USER root

RUN apt-get update && \
    apt-get install -y ruby-full

USER sandbox
`
		root := temp(t)
		write(t, root+"/images/global/ruby/Containerfile", recipe)
		d, err := CaptureNamed(root, "ruby")
		check(t, err)
		if string(d.recipe) != recipe || d.Parent() != "builtin/ubuntu" || len(d.files) != 0 || d.downloadCA {
			t.Fatal("unexpected global recipe or build inputs")
		}
	})
	t.Run("workspace", func(t *testing.T) {
		const recipe = `FROM sbx/ubuntu:latest

USER root

RUN apt-get update && \
    apt-get install -y build-essential

USER sandbox
`
		project := temp(t)
		write(t, project+"/.sbx/Containerfile", recipe)
		d, err := CaptureWorkspace(project, stat(t, project), strings.Repeat("a", 64))
		check(t, err)
		if d == nil || string(d.recipe) != recipe || d.Parent() != "builtin/ubuntu" || len(d.files) != 0 || d.downloadCA {
			t.Fatal("unexpected workspace recipe or build inputs")
		}
	})
}

func TestRecipeMixedRunContinuations(t *testing.T) {
	const recipe = `FROM alpine
RUN true && \
    printf ok \
    && true && \
    test -d /tmp
COPY input /dest
CMD ["sh"]
`
	d, err := parseRecipe("global/dev", []byte(recipe))
	check(t, err)
	if !slices.Equal(d.sources, []string{"input"}) || !slices.Equal(d.command, []string{"sh"}) {
		t.Fatal("continuation consumed a separate instruction")
	}
}

func TestRecipeRejectsAmbiguity(t *testing.T) {
	reject := func(recipe string) {
		t.Helper()
		if _, err := parseRecipe("global/dev", []byte(recipe)); err == nil {
			t.Errorf("accepted %q", recipe)
		}
	}
	hex := strings.Repeat("a", 64)
	for _, source := range []string{
		"", "$BASE", "${BASE:-ubuntu}", "'ubuntu'", "ubuntu:24.04 AS stage", "--platform=linux/arm64 ubuntu",
		"ubuntu # comment", "scratch", "https://example.org/file", "../local", "ubuntu@sha256:abcd",
		"sbx/ubuntu", "sbx/ubuntu:old", "sbx/sbx-private:latest", "sbx/ls:latest", "sbx/a/b:latest",
		"sbx/foo:latest@sha256:" + hex, "sbx/Bad:latest", "sbx/../foo:latest", "SBX/ubuntu:latest",
		"docker.io/sbx/ubuntu:latest", "index.docker.io/sbx/code:latest", "sbx-stage/build:latest",
		"docker.io/sbx-private/build:latest", "ubuntu:sbx-candidate", "sha256:" + hex, hex, "sbx@sha256:" + hex,
	} {
		reject("FROM " + source)
	}
	const base = "FROM ubuntu\n"
	for _, prefix := range []string{"# syntax=docker/dockerfile:1\n", "  #EsCape = `\n", "# check=skip=all\n", "\ufeff", "ARG BASE=ubuntu\n", "RUN true\n", "# hidden\rFROM other\n"} {
		reject(prefix + base)
	}
	for _, instruction := range []string{
		"FROM another", "  fRoM another", "FRO\\\nM another", "ARG BASE",
		"COPY --from=external /file /dest", "COPY --fr\\\nom=x /file /dest",
		"ADD https://example.org/file /dest", "ONBUILD COPY --from=x /a /b",
		"RUN --mount=type=bind,from=x true", "RUN  --mount=type=secret true",
		"RUN \\\n    --mount=type=ssh true", "RUN --mo\\\nunt=type=cache true",
		"RUN <<EOF\ntrue\nEOF", "RUN true\x00", "RUN true \\", "RUN true \\ \nFROM other",
		"RUN true \\\n    # comment\nFROM other", "RUN true\vFROM other", "RUN true\xff",
		"RUN true \\\n    FROM sbx/other:latest", "RUN true \\\n    COPY --from=x /a /b",
		"USER $ACTOR", "CMD $EXEC", "ENV FOO", "NOTANINSTRUCTION x",
	} {
		reject(base + instruction)
	}
	for _, next := range []string{
		"", "true", "    # comment\nFROM other", "    <<EOF", "    cat <<EOF", "    $COMMAND", "    tr\\ue",
		"    FROM other", "    fRoM other", "    COPY input /dest", "    copy --from=x /a /b",
		"    ADD https://example.org/file /dest", "    ONBUILD COPY file /dest", "    ARG BASE",
		"    USER root", "    ENV VALUE=1", `    CMD ["sh"]`, "    RUN --mount=type=ssh true",
		"    --mount=type=secret,id=sbx-download-ca true", "    --network=host true",
		"    true \\\n    COPY input /dest",
	} {
		reject(base + "RUN true && \\\n" + next)
	}
	for _, args := range []string{
		"../outside /dest", "sub/../../foo /dest", "/etc/passwd /dest", "* /dest", "$VAR /dest",
		"a/./b /dest", "a//b /dest", "a b /dest", "--chown=root a /dest", `"a" /dest`,
		"a relative", "a /../dest", "a /$DEST", ".ssh/key /dest", "Containerfile /dest",
		"Containerfile.dockerignore /dest", "https://example.org/file /dest",
	} {
		reject(base + "COPY " + args)
	}
}
