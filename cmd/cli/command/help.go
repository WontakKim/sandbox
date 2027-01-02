package command

import (
	"fmt"
	"io"
	"strings"

	"sbx/cmd/cli/terminal"
)

type helpPage struct {
	usage, summary, examples, details string
}

var pages = map[string]helpPage{
	"run": {
		"sbx run [OPTIONS] [-- ARGS...]",
		"Run the image's default command. Append arguments after --.",
		`sbx run -i --image ubuntu
sbx run -w ./project -f 3000
sbx run --image claude -- --version`,
		launchHelp,
	},
	"shell": {
		"sbx shell [OPTIONS] [-- ARGS...]",
		"Open Bash instead of the image's default command.",
		`sbx shell
sbx shell --image ubuntu -- -c 'pwd'`,
		launchHelp,
	},
	"exec": {
		"sbx exec [OPTIONS] -- COMMAND [ARGS...]",
		"Run a command directly. Put the command after --.",
		"sbx exec -- git status",
		launchHelp,
	},
	"ls": {
		"sbx ls [ID] [--running] [-q | --format FORMAT]",
		"List workspaces and recovery status.",
		"sbx ls --running --quiet",
		`Options:
  --running       Show only running workspaces, hiding recovery status.
  -q, --quiet     Print only workspace IDs.
  --format FORMAT Choose table (default) or json.` + workspaceIDHelp,
	},
	"ps": {
		"sbx ps [ID] [--image IMAGE] [-q | --format FORMAT]",
		"List processes in one or all workspaces.",
		"sbx ps --image ubuntu",
		`Options:
  --image IMAGE   Match an image label exactly. Use current for project images.
  -q, --quiet     Print only process IDs.
  --format FORMAT Choose table (default) or json.` + workspaceIDHelp,
	},
	"stop": {
		"sbx stop [ID | -w DIR | -a] [-f]",
		"Stop the current or selected workspaces.",
		"sbx stop -w .",
		`Options:
  -w, --workspace DIR  Select a project directory.
  -a, --all            Select all workspaces.
  -f, --force          Ask for confirmation to stop active workspaces.

Save everyone's work before confirming. A forced stop ends processes and
descendants and discards unshared files. You can lose unsaved work.
One confirmation covers the entire selection.` + workspaceIDHelp,
	},
	"trust": {
		"sbx trust COMMAND",
		"Manage saved trust for the current project.",
		"sbx trust revoke --help",
		`Commands:
  revoke    Revoke project trust and saved permissions.`,
	},
	"trust revoke": {
		"sbx trust revoke",
		"Revoke trust and saved permissions for this project.",
		"sbx trust revoke",
		`Running commands retain access. Save everyone's work and stop the workspace
to end access. Future launches require a new trust decision.`,
	},
	"images": {
		"sbx images [--format FORMAT]",
		"List image status and logical sizes.",
		"sbx images --format json",
		`Options:
  --format FORMAT Choose table (default) or json.`,
	},
	"build": {
		"sbx build [IMAGE] [-w DIR] [--no-config]",
		"Rebuild the project image or a named builtin or global image.",
		"sbx build ubuntu",
		`Options:
  -w, --workspace DIR  Choose the project (default: current directory).
  --no-config          Skip Mac settings and host CA imports.

Explicit builds ignore project settings. A project build requires project trust
and .sbx/Containerfile even with --no-config. Named builds skip the project.

` + buildWarnings,
	},
	"cache": {
		"sbx cache COMMAND",
		"Inspect or remove prepared caches. Packed images remain.",
		"sbx cache remove --help",
		`Commands:
  ls              Show allocated and exclusive disk space.
  remove IMAGE    Remove one prepared cache. Use . for the current project.
  prune [--all]   Remove obsolete caches or include valid caches with --all.`,
	},
	"cache ls": {
		"sbx cache ls",
		"List prepared caches with allocated and exclusive disk space.",
		"sbx cache ls",
		`Allocated space includes shared blocks. Exclusive space estimates unshared
bytes. A question mark (?) means the value is unknown.`,
	},
	"cache remove": {
		"sbx cache remove IMAGE",
		"Remove one prepared cache. The packed image remains.",
		`sbx cache remove ubuntu
sbx cache remove .`,
		`Use a builtin or global image name, or . for the current project.
Review the target before confirming. Running workspaces keep their copies.`,
	},
	"cache prune": {
		"sbx cache prune [--all]",
		"Prune obsolete caches and unfinished data. Packed images remain.",
		"sbx cache prune",
		`Options:
  --all    Include valid prepared caches. Review the list before confirming.`,
	},
}

// ShowHelp handles an empty command or a help flag before the guest arguments.
func ShowHelp(out io.Writer, args []string) bool {
	for i, arg := range args {
		if arg == "--" {
			return false
		}
		if arg == "-h" || arg == "--help" {
			printHelp(out, args[:i])
			return true
		}
	}
	if len(args) == 0 {
		printIndex(out)
		return true
	}
	return false
}

// Only recognized command names may reach help and usage output.
func pageFor(args []string) (string, helpPage) {
	if len(args) > 0 && !strings.Contains(args[0], " ") {
		name := args[0]
		if (name == "trust" || name == "cache") && len(args) > 1 {
			child := name + " " + args[1]
			if page, ok := pages[child]; ok {
				return "sbx " + child, page
			}
		}
		if page, ok := pages[name]; ok {
			return "sbx " + name, page
		}
	}
	return "sbx", helpPage{usage: "sbx COMMAND [OPTIONS]"}
}

func styleHeading(out io.Writer, label string) string {
	return terminal.Style(out, "1", label)
}

func styleCommand(out io.Writer, text string) string {
	return terminal.Style(out, "36", text)
}

func PrintUsage(out io.Writer, args []string) {
	name, page := pageFor(args)
	fmt.Fprintln(out, styleHeading(out, "Usage:"), styleCommand(out, page.usage))
	fmt.Fprintln(out, "See", styleCommand(out, name+" --help"))
}

func printHelp(out io.Writer, args []string) {
	name, page := pageFor(args)
	if name == "sbx" {
		printIndex(out)
		return
	}
	fmt.Fprintln(out, styleHeading(out, "Usage:"), styleCommand(out, page.usage))
	fmt.Fprintln(out, page.summary)
	if strings.Contains(page.examples, "\n") {
		fmt.Fprintln(out, "\n"+styleHeading(out, "Examples:"))
		for example := range strings.SplitSeq(page.examples, "\n") {
			fmt.Fprintln(out, "  "+styleCommand(out, example))
		}
	} else {
		fmt.Fprintln(out, "\n"+styleHeading(out, "Example:"), styleCommand(out, page.examples))
	}
	fmt.Fprintln(out)
	for line := range strings.SplitSeq(page.details, "\n") {
		if strings.HasSuffix(line, ":") {
			line = styleHeading(out, line)
		}
		fmt.Fprintln(out, line)
	}
}

func printIndex(out io.Writer) {
	fmt.Fprintf(out, "%s %s          %s %s\n",
		styleHeading(out, "Usage:"), styleCommand(out, "sbx COMMAND [OPTIONS]"),
		styleHeading(out, "Example:"), styleCommand(out, "sbx run --image ubuntu"))
	entry := func(name, label string) {
		fmt.Fprintf(out, "  %s%s\n", styleCommand(out, fmt.Sprintf("%-14s", name)), label)
	}
	fmt.Fprintln(out, "\n"+styleHeading(out, "Run"))
	entry("run", "Run the image command")
	entry("shell", "Open a Bash shell")
	entry("exec", "Run a command directly")
	fmt.Fprintln(out, "\n"+styleHeading(out, "Workspaces"))
	entry("ls", "List workspaces")
	entry("ps", "List processes")
	entry("stop", "Stop workspaces")
	entry("trust revoke", "Revoke project trust")
	fmt.Fprintln(out, "\n"+styleHeading(out, "Images"))
	entry("images", "List images")
	entry("build", "Rebuild an image")
	fmt.Fprintln(out, "\n"+styleHeading(out, "Cache"))
	entry("cache ls", "List prepared caches")
	entry("cache remove", "Remove one prepared cache")
	entry("cache prune", "Prune obsolete caches")
	fmt.Fprintln(out, "\n"+styleHeading(out, "Launch options:"), "-w, --workspace DIR   --image IMAGE   -i, --isolated")
	fmt.Fprintf(out, "%s %s (-h)         %s %s (-v)\n",
		styleHeading(out, "Help:"), styleCommand(out, "sbx COMMAND --help"),
		styleHeading(out, "Version:"), styleCommand(out, "sbx --version"))
}

const workspaceIDHelp = `

Use a workspace ID from sbx ls or a unique prefix of at least 12 lowercase
hexadecimal digits.`

const buildWarnings = `Trust and builds:
Review .sbx/config.yaml, .sbx/Containerfile and its COPY inputs before trusting
a project. Trust persists across future changes to settings and build inputs.
Later launches can automatically rebuild the image. Builds can use the network
even if workspace rules block outbound connections.`

const launchHelp = `Options:
  --image IMAGE       Select ubuntu, claude, codex, pi or a global image.
  -w, --workspace DIR Share the project read-write (default: current directory)
                      with the top-level .sbx read-only.
  -i, --isolated      Use a fresh home and writable filesystem.
  -f, --forward PORT  Serve a guest TCP port on Mac 127.0.0.1.
  -r, --reverse PORT  Let guest processes use a Mac loopback port via host.sbx.
  --no-config         Skip global and project settings, outbound restrictions
                      and automatic Host imports. Skip the project recipe.
                      Allow outbound connections by default, subject to built-in
                      exclusions. This is not a restricted run and does not
                      bypass trust checks. T trusts future configured runs too.

Any local client can connect to forwarded ports. Repeat -f or -r for more TCP
ports (1024-65535). Each flag replaces its own configured list.

Image selection:
Without --image, sbx uses .sbx/Containerfile only for trusted projects with
settings enabled. It builds as needed. A failed build stops the launch.
With settings enabled and no recipe: project default image, global default,
then Ubuntu. With settings disabled: Ubuntu unless you specify --image.

` + buildWarnings + `
Project settings can override ~/.sbx/config.yaml. T trusts the project and
approves only the listed defaults, now and for future requests. Other new
access requires separate approval. Review requests to share Mac files,
credentials or your SSH agent.

Sharing:
Even with -i, project files, approved shares, the kernel, network and guest
localhost stay shared. Without -i, compatible commands using the same image
share temporary changes until their container stops. Edits to Mac files remain.
Automatic workspace shutdown begins only when no commands or
pending launches remain. No secrets in arguments: other processes can see them.`
