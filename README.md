# sbx

Run Bash, Claude Code, Codex or Pi in a Linux ARM64 VM while editing the same project on your Mac. Each active project has its own **Workspace**. Keep a server open in one terminal and test it from another on guest `localhost`.

**Guest Environments are ephemeral. Your project isn’t.** `sbx` mounts original Mac files at `/workspace` read-write, including `.git` and `.env`. Guest edits and deletions survive shutdown. `sbx` creates the top-level `.sbx` directory if missing and mounts `/workspace/.sbx` read-only.

Declare the tools you need on every run in [`.sbx/Containerfile`](docs/how-tos/build-an-image.md) and host access in [`.sbx/config.yaml`](docs/reference/configuration.md). When an Environment ends, it loses files, package installs and logins stored only in the guest. Files on writable Mac mounts, including project build output and any shared history, remain.

- [Installation](#installation)
- [Quick start](#quick-start)
- [Usage](#usage)
- [Documentation](#documentation)

## Requirements

- An Apple Silicon Mac running macOS 26 or later.
- [Apple Container](https://github.com/apple/container/releases) **1.8.0** with the configured `vminit` image cached locally for `linux/arm64`.
- APFS storage for `~/.sbx`, with space for cached Images, disk clones and temporary exports.
- [Matching Mac helpers and Linux ARM64 tools](docs/how-tos/install.md#install-matching-helpers). Keep the Linux tools off your Mac’s `PATH`.
- Internet access for initial image downloads.

## Installation

| Goal | Installation |
| --- | --- |
| Run this branch or local edits | [Run from a checkout with `uv` and matching helpers](docs/how-tos/install.md#run-from-a-checkout). |
| Build an installed `sbx` command from committed local `main` | Use the Homebrew procedure below. |
| Use the published version | [Install Homebrew stable](docs/how-tos/install.md#install-homebrew-stable) and follow the instructions for that version. |

Homebrew 7 builds both stable and `--HEAD` from source on your Mac. You need Swift 6.2 or later. The standalone Command Line Tools are sufficient for the build. If they’re missing, run `xcode-select --install`, then check `swift --version`. Homebrew installs Python 3.14, Go (for the build), and Container, but **doesn't pin Container to 1.8.0**.

Before installing from a trusted `sbx` checkout:

- Review the committed `main` branch and its [formula](Formula/sbx.rb).
- Keep the checkout outside any project you plan to share.
- Confirm that the `local/sbx` tap name is unused.

Run each step separately. If a command fails, stop and resolve the error before continuing.

1. **Create the local tap** from the root of the `sbx` checkout. Only committed files from `main` are included.

   ```sh
   git clone \
     --origin source \
     --branch main \
     --single-branch \
     "file://$PWD" \
     "$(brew --repository)/Library/Taps/local/homebrew-sbx"
   ```

2. **Trust the formula** you reviewed.

   ```sh
   brew trust --formula local/sbx/sbx
   ```

3. **Preview the installation** to check which dependencies Homebrew would install.

   ```sh
   brew install --dry-run --HEAD local/sbx/sbx
   ```

   If the dry run would install a Container version other than 1.8.0, stop and [use `uv` with matching helpers](docs/how-tos/install.md#run-from-a-checkout) instead.

4. **Install `sbx`** from the local tap.

   ```sh
   brew install --HEAD local/sbx/sbx
   ```

5. **Check the Container version.** Expect `1.8.0`.

   ```sh
   container --version
   ```

6. **List the available images.** Look for `ubuntu`, `claude`, `codex` and `pi` with source `builtin`.

   ```sh
   sbx images
   ```

   The [image status](docs/how-tos/build-an-image.md#check-the-image-inventory) may show `not built` or `unknown` before the first launch.

## Quick start

Choose an existing writable project without secrets or an active Workspace, and replace `~/Projects/example` below with its path. Never share `~/.sbx`, anything inside it, or any parent directory containing it (including your home directory). Keep the `sbx` checkout, its `.venv`, and helper binaries outside the workspace; placing them inside would let the guest modify launcher or helper code that your Mac runs later.

Before launching, review [what the guest can access](docs/explanations/host-access.md). Even without a configuration file, the guest can read selected host files, **including the targets of symbolic links** in `~/.ssh/known_hosts` and [tool share paths](docs/reference/configuration.md#ssh-and-tool-sharing). The guest may also see your Git name and email and can trust eligible Mac root certificates for TLS connections.

**Launch only projects you trust. Review `.sbx/Containerfile`, its `COPY` inputs and `.sbx/config.yaml` before each launch, including joins and isolated shells.** Without an explicit Image, `sbx` can build the project recipe automatically. Project YAML can [override Mac defaults](docs/reference/configuration.md#defaults-and-precedence) without separate approval. Contributors can choose an Image, import exported Mac variables, forward your SSH agent, share Claude settings and writable history, change host CA trust or loosen outbound restrictions.

Only the selected project’s top-level `.sbx` gets read-only protection. Nested copies and `.git` remain writable. Additional project [host paths](docs/reference/configuration.md#additional-host-paths) and [ports](docs/reference/configuration.md#project-port-requests) beyond your Mac grants need approval at each Workspace start. [Replaced sources](docs/how-tos/manage-disks.md#reapprove-a-replaced-file) can also require review between runs. Press Enter at `[y/N]` to cancel.

1. **On the Mac**, [check the VM init image](docs/how-tos/install.md#check-the-vm-init-image), then open an Ubuntu shell. The first launch may start Container services, install a kernel, build Images and prepare a disk cache; [Workspace network rules](docs/reference/configuration.md#outbound-network-rules) don't restrict image builds.

   ```sh
   sbx ubuntu -w ~/Projects/example
   ```

2. **In the guest**, check the working directory and user:

   ```sh
   pwd
   id -un
   ```

   Expect `/workspace` from `pwd` and `sandbox` from `id -un`. Run `exit` to return to your Mac.

3. **On the Mac**, run `sbx ls`. If this was the only Process, expect the project’s row to disappear after cleanup. Run the launch command again for a fresh guest home, not a rollback of your project files.

## Usage

### Choose a command

**The guest can modify your workspace.** By default, `sbx` shares the current directory (`.`). Run the examples below from your project, **not the `sbx` checkout**. When using `uv` from the checkout, pass `-w` for launches and project builds, for example `uv run --locked sbx -w ~/Projects/example`. Use `sbx stop ID` or `sbx stop -w ~/Projects/example` to target that project.

```text
sbx [OPTIONS] [IMAGE] [-- ARGS...]
sbx shell [OPTIONS] [IMAGE] [-- ARGS...]
```

**The positional argument is an Image, not a directory.** Use `-w DIRECTORY` or `--workspace DIRECTORY` before or after the image name. For example, `sbx claude` runs Claude in the current directory even if a subdirectory named `claude` exists. Use `sbx -w claude` to open that subdirectory with your default image.

Both `sbx` and `sbx shell` choose the first applicable Image:

1. An explicit name, such as `ubuntu`, `claude`, `codex`, `pi` or a previously built global Image.
2. The project’s [`.sbx/Containerfile`](docs/how-tos/build-an-image.md#define-the-project-environment).
3. [`default_image`](docs/reference/configuration.md#defaults-and-precedence) in `.sbx/config.yaml`, then in `~/.sbx/config.yaml`.
4. Builtin Ubuntu.

`sbx` doesn’t search parent directories or the Git root. It automatically builds builtin and workspace Images when needed. If the selected build fails, launch stops. An explicit Image skips the project recipe but still uses the project’s access settings.

**`--no-config` isn't a security mode.** It skips both configuration files, automatic workspace Image selection, host shares outside the project, SSH forwarding, Git defaults and host CA import. It also skips **configured network restrictions**. The project stays writable. Explicit Image and port flags and [built-in network exclusions](docs/reference/configuration.md#built-in-exclusions) still apply. Switching between configured launches and `--no-config` in a running Workspace requires a confirmed restart.

| Command | Result |
| --- | --- |
| `sbx` | Run the selected Image’s default command in the current directory. |
| `sbx claude`, `sbx codex`, `sbx pi` | Run Claude Code, Codex or Pi. |
| `sbx shell` | Run `/bin/bash` instead of the selected Image’s command as the same non-root `sandbox` user. |
| `sbx shell claude` | Open Bash in the shared Claude Environment if available, or start one. The shell gets the same Claude mounts. |
| `sbx -i`, `sbx claude -i`, `sbx shell claude --isolated` | Create a fresh Environment in the same Workspace. **Project files, guest localhost and applicable host mounts stay shared.** |
| `sbx --no-config` | Run builtin Ubuntu without configuration. `sbx --no-config pi` selects Pi instead. |

Each launch starts a new foreground Process. It doesn’t reconnect to a terminal or resume a conversation. When all three standard streams are terminals, `sbx` can clear the visible screen before guest entry without erasing scrollback. It skips this if you pass arguments after `--` or set `TERM=dumb` on your Mac.

Agent sign-in and authenticated API calls aren’t verified end to end. Don’t assume a login will survive the Environment or stay private from other Processes using it.

Use `sbx -w ls` for a directory named `ls` and `sbx ls` to list Workspaces. **`sbx -- ls` doesn’t select that directory.** It shares the current directory read-write and passes `ls` to the default command. With Ubuntu, Bash treats `ls` as a script name. For a directory name starting with a hyphen, use `=` as in `sbx --workspace=-project`.

### Pass arguments to the guest

**Don’t pass secrets.** Arguments can appear in process listings, and the guest can read or save them. `--` doesn’t enable a separate stdin or automation mode.

Put all `sbx` options before the first standalone `--`. `sbx` appends the following arguments to the Image’s full `CMD` for this Process only. With `sbx shell`, they go to Bash instead. Quote spaces and shell metacharacters on your Mac.

- `sbx --version` or `sbx -v` prints the `sbx` version without launching a Workspace.
- `sbx --help` and `sbx claude --help` show `sbx` help.
- `sbx claude -- --help` passes `--help` to Claude.
- `sbx shell claude -- -c 'command -v claude'` asks Bash to locate Claude.

### Share a Workspace

Open `sbx ubuntu` in two terminals in the same project. By default, both Processes use one **Environment** and share guest files, including credentials in the guest home. Other Images and `-i` launches get separate writable filesystems. They still share one VM, kernel and network. **Don’t treat them as a boundary between mutually untrusted jobs.** [Try the two-terminal walkthrough](docs/tutorials/two-terminals.md).

Keep a server’s owning Process open: when it exits, `sbx` cleans up its background jobs even if a peer stays open. On normal exit of the last Process in an Environment, `sbx` discards that Environment’s guest changes. The last Environment’s exit stops the Workspace and removes its runtime disk.

**Save work before confirming a restart or shutdown.** A launch can ask to stop runs in other projects if their `sbx` version differs. [Review mount and network changes](docs/reference/setting-lifetimes.md#review-changes-to-a-running-workspace) in a Mac terminal. Restarting ends every Process and its descendants in the Workspace, even if the new launch fails. Press Enter to cancel.

| On your Mac | What to check |
| --- | --- |
| `sbx ls`, `sbx ls ID` | [Active Workspaces and recovery records](docs/how-tos/manage-disks.md), then Environments and ports for one Workspace. |
| `sbx ps`, `sbx ps ID` | Recorded Processes and Mac terminals. `lost` doesn’t prove guest work ended. [Check recovery](docs/how-tos/recover-a-workspace.md) if activity is uncertain. |
| `sbx stop`, `sbx stop ID`, `sbx stop --all` | Stop the current, selected or all Workspaces if idle. A [confirmed forced stop](docs/how-tos/manage-disks.md#stop-an-active-workspace) ends active jobs and discards guest changes. |
| `sbx images`, `sbx build`, `sbx build pi` | Inspect builds, build the project recipe or build a named Image. Builds include cache preparation. |
| `sbx cache ls`, `sbx cache prune` | [Inspect and prune regenerable caches](docs/how-tos/manage-disks.md#inspect-and-prune-prepared-caches) without stopping Workspaces or removing Images. |
### Reach a development server from your Mac

`sbx` doesn't open any host ports by default. `--forward PORT` (`-f`) forwards a guest TCP port to the same port on `127.0.0.1` on your Mac.

**Any local client on the Mac can connect, and any process in the Workspace can serve the port.** Closing the terminal that requested it doesn't revoke access while the Workspace runs.

Seeing `Monitoring` next to a forwarded port only means `sbx` is watching for a service—not that forwarding is active. If the Mac port is already in use, `sbx` warns and retries without replacing the existing service. **Don't open `http://127.0.0.1:<PORT>` yet**, because your browser could send cookies to the wrong local service.

1. **On the Mac**, note the terminal path printed by `tty`, then open an Ubuntu shell with forwarding. If the Workspace is running with different settings, [review the change](docs/reference/setting-lifetimes.md#review-a-network-change). Save your work before confirming a restart: it ends all Processes and their descendants.

   ```sh
   tty
   sbx ubuntu --forward 3000 -w ~/Projects/example
   ```

2. **In the guest**, start your HTTP server on port `3000`, bound to localhost or a wildcard address.

3. **In another Mac terminal**, replace `TTY` with the path from step 1 (for example, `/dev/ttys003`). Keep the output private: command lines can include sensitive arguments.

   ```sh
   ps -ww -t TTY -o pid,ppid,command
   lsof -nP -iTCP:3000 -sTCP:LISTEN
   ```

   Find the `container exec -it` process whose `PPID` matches your `sbx` launcher's `PID`. Note the full `sbx-r-…` VM ID immediately before `/opt/sbx/sbx-guest attach`. `sbx ls` shows the Workspace ID, not this VM ID.

4. **On the Mac**, replace `PID` with the PID that `lsof` shows for the `127.0.0.1:3000` listener:

   ```sh
   ps -ww -x -p PID -o tty,command
   ```

   Look for a detached Python process that imports and calls `run_monitor` from `sbx.workspace.publish`. Check for the **exact VM ID from step 3** followed by a port list containing `3000`. If you can't confirm the match, don't connect. Check again later or choose another port for both the server and `--forward`.

5. **On the Mac**, inspect the response without sending browser cookies:

   ```sh
   curl -q \
     --noproxy '*' \
     --max-time 5 \
     http://127.0.0.1:3000/
   ```

   Open `http://127.0.0.1:3000/` in your browser only if you recognize your application's response.

These checks help catch port conflicts, but they don't authenticate the service: another process can imitate the response or take the port after you check. If forwarding stops or restarts, repeat steps 3 through 5 before opening or reloading the URL.

Port forwarding requires `/usr/bin/perl` with the `Socket`, `IO::Handle`, and `IO::Select` modules in the VM’s managed Ubuntu anchor. If port forwarding fails to start, launch can fail. If monitoring fails later, your shell continues without forwarding. Over a forwarded connection, blocked writes can time out, and a client that closes its sending side has up to 10 seconds to receive the remaining response.

### Reach a Mac service from the guest

**Only grant access to a service you trust every process in the Workspace to use.** `--reverse PORT` (`-r`) lets the guest connect through `host.sbx:PORT` to `127.0.0.1:PORT` on your Mac, even with outbound traffic denied. The grant applies to any service that takes over that port. Local services may trust loopback clients without authentication.

All Environments in the Workspace share this grant. Closing the terminal that requested it doesn't revoke access while the Workspace runs.

For example, if your Mac serves a test HTTP endpoint on `127.0.0.1:8080`, open a shell from your Mac:

```sh
sbx ubuntu --reverse 8080 -w ~/Projects/example
```

In the guest, request the endpoint directly:

```sh
curl -q --noproxy '*' --max-time 5 http://host.sbx:8080/
```

Expect your test server's response. `Allowed` means the gateway permits the connection, not that the service is running. `sbx` doesn't set a service URL or proxy environment variable.

### Choose ports for a Workspace

Use TCP ports `1024`–`65535`. You can combine and repeat the flags, for example `sbx -f 3000 -f 5173 -r 8080`. At Workspace start, flags for one direction replace its entire [configured list](docs/reference/configuration.md#tcp-ports) without changing the other direction. A list in `.sbx/config.yaml` takes precedence over the Mac default for that direction, even if the list is empty.

A new terminal inherits running ports for directions it omits.

If you request different ports or change outbound rules, [review the changes in a terminal](docs/reference/setting-lifetimes.md#review-a-network-change). **Restarting ends all Processes and their descendants.** Save your work first and repeat any port flags you still need, even if you’re restarting only to change a mount.

## Documentation

| I want to… | Guides |
| --- | --- |
| Install or update `sbx` | [Install, update, or remove sbx](docs/how-tos/install.md) |
| Work in multiple terminals | [Use one Workspace from two terminals](docs/tutorials/two-terminals.md) · [How Processes share a Workspace](docs/explanations/workspace-lifecycle.md) |
| Inspect Workspaces or reclaim cache space | [Manage Workspaces and caches](docs/how-tos/manage-disks.md) · [Recover after losing a terminal](docs/how-tos/recover-a-workspace.md) |
| Configure access | [Local configuration](docs/reference/configuration.md) · [What the guest can access](docs/explanations/host-access.md) · [When settings take effect](docs/reference/setting-lifetimes.md) |
| Customize an image | [Inspect and build images](docs/how-tos/build-an-image.md) · [When image changes take effect](docs/explanations/image-generations.md) |
| Test or release `sbx` | [Test the checkout](docs/development/testing.md) · [Publish a release](docs/development/release.md) |
