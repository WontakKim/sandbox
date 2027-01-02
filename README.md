# sbx

Run Linux ARM64 development tools, Claude Code, Codex or Pi in a project Workspace on your Mac. Keep a server open in one terminal and test it from another on guest `localhost`. Each active project gets its own Linux VM.

**Your project is live, not a copy.** Commands can edit and delete Mac files under `/workspace`, including `.git` and `.env`. Only the project's top-level `.sbx` directory is mounted read-only there. Guest-only files and logins disappear when their Container ends. Changes to writable Mac mounts remain.

[Installation](#installation) · [Quick start](#quick-start) · [Usage](#usage) · [Documentation](#documentation)

## Requirements

- Apple silicon Mac running macOS Tahoe (26) or later with virtualization support.
- APFS storage for `~/.sbx`, with room for Images, caches and temporary disks.
- Apple developer tools, Go 1.26.8 or later and internet access for dependencies, system resources and first-use builds.

## Installation

To run **this checkout**, start in its root with a fresh `build` location. Stop on any error. `make build` compiles the CLI, signs the Host and builds the Linux Guest. The second command assembles the VM system images and requires `build/system` **not to exist**.

```sh
make build
make system-image
export PATH="$PWD/build:$PATH"
```

Keep the binaries and `system` directory together. [Check the installation](docs/how-tos/install.md#check-the-installation) from a separate directory. The [Homebrew formula](Formula/sbx.rb) builds from source; `--HEAD` follows the tap's committed `main`, not this working tree. Its stable section is empty. The CLI version alone doesn't identify a release of this code.

## Quick start

Use a new, empty test directory outside the checkout and installation. Never use your home directory, `~/.sbx` or a directory containing it. Review [what the guest can access](docs/explanations/host-access.md) before sharing any existing project.

1. **On the Mac**, in the shell where you set `PATH`, create and enter a disposable project. Check that `command -v sbx` points to the intended CLI.

   ```sh
   project=$(mktemp -d "$HOME/sbx-demo.XXXXXXXX")
   cd "$project"
   command -v sbx
   sbx images
   ```

   Look for `ubuntu`, `claude`, `codex` and `pi` under `builtin`. Listing does not build them.

2. Open a shell. At the trust prompt choose **R** for a restricted run. It skips both configuration files, automatic Mac settings and the project recipe. **The project remains writable and outbound access defaults to allow** subject to [built-in exclusions](docs/reference/configuration.md#built-in-exclusions). The first launch can download packages, build Ubuntu and prepare its filesystem.

   ```sh
   sbx shell --image ubuntu
   ```

3. **In the guest**, run `pwd` and `id -un`. Expect `/workspace` and `sandbox`. Run `exit`. Back on the Mac, run `sbx ls`. After the last command exits and cleanup finishes, the project disappears from the list. Its Mac directory and the `.sbx` directory created at launch remain.

## Usage

### Choose a command

Launch from the project root or select it with `-w DIRECTORY` (`--workspace`). `sbx` doesn't search for a Git root. Before choosing **T** to trust a project, review `.sbx/config.yaml`, `.sbx/Containerfile`, its `COPY` inputs and your Mac defaults. Trust covers future changes, including branch switches. **T also approves any defaults listed for T**, now and for future requests from this project. Review other access requests before answering `y`: those approvals persist too. Press Enter to cancel. See [trust and revocation](docs/explanations/host-access.md#project-trust).

```text
sbx run [OPTIONS] [-- ARGS...]
sbx shell [OPTIONS] [-- ARGS...]
sbx exec [OPTIONS] -- COMMAND [ARGS...]
```

| On your Mac | Result |
| --- | --- |
| `sbx run` | Run the selected Image's default command. Ubuntu starts Bash. |
| `sbx run --image claude`, `sbx run --image codex`, `sbx run --image pi` | Start the named agent. Sign-in may be required. |
| `sbx shell --image claude` | Run `/bin/bash` instead of Claude, with the same applicable Claude shares. |
| `sbx exec -- git status` | Run Git directly in the selected Image. Use a Git project with Git available in the Image. |
| `sbx shell --no-config` | Select Ubuntu without YAML, automatic host settings or project recipe selection. **Not a restricted run**: trust still applies and configured network restrictions are skipped. |

For a trusted configured launch, `--image NAME` wins, then the project recipe, project `default_image`, Mac `default_image` and finally Ubuntu. An explicit Image doesn't turn off settings. Builtins and project recipes build as needed; [global Images need an explicit build](docs/how-tos/build-an-image.md#share-an-image-between-projects). A selection or build failure stops the launch.

### Pass arguments to the guest

Put options before `--`. Quote for your Mac shell. **Don't pass secrets in arguments**: other processes can see them.

- `sbx --help` shows CLI help. `sbx --version` prints the CLI version.
- `sbx run --image claude -- --version` appends `--version` to the Image command.
- `sbx shell --image claude -- -c 'command -v claude'` passes two arguments to Bash.
- `sbx exec --image ubuntu -- git --version` supplies the entire command after the required separator. For shell syntax, invoke a shell explicitly.

With terminal input and output, the guest command gets a terminal. With redirected streams you can pipe input and capture output. If approval is needed, run interactively first: standard input and stderr must be terminals.

`sbx run` shows setup progress on stderr and clears the screen (not scrollback) before guest output, even with arguments such as `--version` after `--`. `sbx shell` does this only without guest arguments. `sbx exec` skips both. This display requires all three streams to be terminals and your Mac's `TERM` to be nonempty and neither `dumb` nor `unknown`.

You can see when sbx reuses a cached filesystem or joins a running Workspace. `Monitoring` for forward ports and `Allowed` for reverse ports describe the network policy. Neither confirms that a service is listening. `Detached.` counts other foreground Processes listed in the Workspace at exit, not pending launches. If the Host can't confirm any others, `Session ended.` means your command ended, not that the Workspace stopped.

The CLI needs both a start notification and a confirmed result to return the guest exit code or 128 plus the terminating signal number. If the Host recovers the result without the start notification, the CLI returns `1` and reports the guest code or signal on stderr. Check the command's effects before retrying.

### Share a Workspace

Each launch starts a new foreground Process. Compatible overlapping commands share a Container, including its guest home and `/tmp`. Use `sbx shell -i` or `--isolated` for a fresh Container. **The project, applicable Mac mounts, kernel, network and guest `localhost` remain shared.** Don't run mutually untrusted jobs together. [Try two terminals](docs/tutorials/two-terminals.md).

Keep a server's owning command open. Its descendants end with it. The last Process in a Container leaves no guest-only changes for the next Container. The Workspace stops when no commands or pending launches remain. A [settings conflict](docs/reference/setting-lifetimes.md#running-workspace) doesn't automatically restart it.

Use `sbx ls` to find Workspaces and `sbx ps` to see commands. To stop an active Workspace, save everyone's work and [review the stop confirmation](docs/how-tos/manage-disks.md#stop-an-active-workspace). Revoking trust alone doesn't stop running commands.

### Reach a development server from your Mac

**Any local Mac client can connect, and any process in the Workspace can serve the port.** Start with a free port. Run `sbx shell --image ubuntu -f 3000`. In the guest, start your server on TCP port 3000. It must accept IPv4 connections to `127.0.0.1`, for example by listening on `127.0.0.1` or `0.0.0.0`. An IPv6-only listener won't work.

The Host watches for a listener and tries to bind `127.0.0.1:3000` on the Mac. It retries a busy port. `sbx ls` shows the grant, not who owns the listener.

Before sending cookies or credentials, check the listener with `lsof -nP -iTCP:3000 -sTCP:LISTEN` and verify the service independently. A process name or response alone doesn't authenticate it. Don't connect if ownership is unclear.

### Reach a Mac service from the guest

**Every process in the Workspace can use a reverse port, even under outbound deny.** Only expose services that can safely accept those clients. The grant also covers a replacement listener. For a test HTTP service on Mac `127.0.0.1:8080`, run `sbx shell --image ubuntu -r 8080`. In the guest, run `curl -q --noproxy '*' --max-time 5 http://host.sbx:8080/` and check for the test response.

### Choose ports for a Workspace

Repeat `-f` (`--forward`) or `-r` (`--reverse`) for TCP ports 1024–65535. Flags replace the [configured list](docs/reference/configuration.md#tcp-ports) in their direction. Ports belong to the Workspace, not the terminal. Check [join rules](docs/reference/setting-lifetimes.md#review-a-network-change) before changing them.

## Documentation

| I want to… | Guides |
| --- | --- |
| Install or update `sbx` | [Install, update, or remove sbx](docs/how-tos/install.md) |
| Work in multiple terminals | [Use one Workspace from two terminals](docs/tutorials/two-terminals.md) · [How Processes share a Workspace](docs/explanations/workspace-lifecycle.md) |
| Inspect Workspaces or reclaim cache space | [Manage Workspaces and caches](docs/how-tos/manage-disks.md) · [Recover after losing a terminal](docs/how-tos/recover-a-workspace.md) |
| Configure access | [Local configuration](docs/reference/configuration.md) · [What the guest can access](docs/explanations/host-access.md) · [When settings take effect](docs/reference/setting-lifetimes.md) |
| Customize an image | [Inspect and build images](docs/how-tos/build-an-image.md) · [When image changes take effect](docs/explanations/image-generations.md) |
| Test or release `sbx` | [Test the checkout](docs/development/testing.md) · [Publish a release](docs/development/release.md) |
