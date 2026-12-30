# sbx

Run Bash, Claude Code, or Codex inside a Linux ARM64 VM while you edit the same project on your Mac. By default, one Workspace shares one VM and one data disk across Images. Keep a dev server open in one terminal and run tests against it on guest `localhost` from another.

**The guest can change your original files.** `sbx` mounts your project read-write at `/workspace`, including `.git` and `.env`. Even a disposable VM can edit or delete those files, and removing the VM doesn't undo those changes. The exception is `/workspace/.sbx`: `sbx` creates this directory on your Mac if missing and mounts it read-only in every mode.

- [Installation](#installation)
- [Quick start](#quick-start)
- [Usage](#usage)
- [Documentation](#documentation)

## Requirements

- An Apple Silicon Mac running macOS 26 or later.
- [Apple Container](https://github.com/apple/container/releases) **1.8.0** for image builds and the `sbx-runtime` disk helper.
- For persistent VM starts and restarts, Container's configured `vminit` image must be cached locally for `linux/arm64`.
- [Matching Mac helpers and Linux ARM64 tools](docs/how-tos/install.md#install-matching-helpers). Keep the Linux tools off your Mac’s `PATH`.
- Internet access for initial image downloads.

## Installation

| Goal | Installation |
| --- | --- |
| Run this branch or local edits | [Run from a checkout with `uv` and matching helpers](docs/how-tos/install.md#run-from-a-checkout). |
| Follow this guide with an installed `sbx` command | Build with Homebrew below **only if your committed `main` includes the Workspace runtime**. |
| Use the published version | [Install Homebrew stable](docs/how-tos/install.md#install-homebrew-stable) and follow the instructions for that version. |

Homebrew 7 builds both stable and `--HEAD` from source on your Mac. You need Swift 6.2 or later. The standalone Command Line Tools are sufficient for the build. If they’re missing, run `xcode-select --install`, then check `swift --version`. If you already have `sbx` installed, [check how to switch installations](docs/how-tos/install.md#before-you-switch) first. Homebrew installs Python 3.14, Go (for the build), and Container, but **doesn't pin Container to 1.8.0**.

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

   If the dry run would install an incompatible Container version, stop and [use `uv` with matching helpers](docs/how-tos/install.md#run-from-a-checkout) instead.

4. **Install `sbx`** from the local tap.

   ```sh
   brew install --HEAD local/sbx/sbx
   ```

5. **Check the Container version.** Expect `1.8.0`.

   ```sh
   container --version
   ```

6. **List the available images.** Look for `ubuntu`, `claude`, and `codex` with source `packaged`.

   ```sh
   sbx images
   ```

   The [image status](docs/how-tos/build-an-image.md#check-the-image-inventory) may show `not built` or `unknown` before the first launch.

## Quick start

Choose an existing writable project without secrets or a running VM, and replace `~/Projects/example` below with its path. Never share `~/.sbx`, anything inside it, or any parent directory containing it (including your home directory). Keep the `sbx` checkout, its `.venv`, and helper binaries outside the workspace; placing them inside would let the guest modify launcher or helper code that your Mac runs later.

Before launching, review [what the guest can access](docs/explanations/host-access.md). Even without a configuration file, the guest can read selected host files, **including the targets of symbolic links** in `~/.ssh/known_hosts` and [tool share paths](docs/reference/configuration.md#ssh-and-tool-sharing). The guest may also see your Git name and email and can trust eligible Mac root certificates for TLS connections.

**Launch only projects you trust. Review `.sbx/config.yaml` in the selected workspace before each launch, including joins and `-e`.** It accepts the [same settings](docs/reference/configuration.md#defaults-and-precedence) as `~/.sbx/config.yaml` and can override them without separate approval. Contributors can choose the image, import exported Mac variables, forward your SSH agent, share Claude settings and writable history, change host CA trust, or loosen [outbound restrictions](docs/reference/configuration.md#outbound-network-rules).

Only the selected workspace's top-level `.sbx` gets read-only protection. Nested copies and `.git` remain writable. Additional project [host paths](docs/reference/configuration.md#additional-host-paths) (`share`) and [ports](docs/reference/configuration.md#project-port-requests) beyond your Mac grants require approval in a Mac terminal each time the VM starts. Writable shares let the guest change your Mac files even with `-e`. Press Enter at `[y/N]` to cancel.

1. **On the Mac**, [check the VM init image](docs/how-tos/install.md#check-the-vm-init-image), then open an Ubuntu shell. The first launch may start Container services, install a kernel, and build images; [VM network rules](docs/reference/configuration.md#outbound-network-rules) don't restrict image builds.

   ```sh
   sbx ubuntu -w ~/Projects/example
   ```

2. **In the guest**, check the working directory and user:

   ```sh
   pwd
   id -un
   ```

   Expect `/workspace` from `pwd` and `sandbox` from `id -un`. Run `exit` to return to your Mac.

3. **On the Mac**, run `sbx ls`. If this was the only Process, expect `STATE` `stopped` and `PROCESSES` `0` after cleanup. Run the launch command again to open a new shell with the same guest files.

## Usage

### Choose a command

**The guest can modify your workspace.** By default, `sbx` shares the current directory (`.`). Run the examples below from your project, **not the `sbx` checkout**. When launching from the checkout with `uv`, always specify your project with `-w`, for example `uv run --locked sbx -w ~/Projects/example`.

```text
sbx [OPTIONS] [IMAGE] [-- ARGS...]
```

**The positional argument is an Image, not a directory.** Use `-w DIRECTORY` or `--workspace DIRECTORY` before or after the image name. For example, `sbx claude` runs Claude in the current directory even if a subdirectory named `claude` exists. Use `sbx -w claude` to open that subdirectory with your default image.

Both launch modes use `IMAGE` first, then [`default_image`](docs/reference/configuration.md#defaults-and-precedence) in the selected workspace, then your Mac default, then managed Ubuntu. `sbx` doesn't search parent directories or the Git root. If a packaged image isn't built yet, `sbx` can build it on first use. [Custom images](docs/how-tos/build-an-image.md) must be built explicitly. `sbx build IMAGE` ignores workspace settings.

**`--no-config` skips both files, including configured network restrictions and port lists**, as well as built-in and additional host shares, Git defaults, and host CA trust. Explicit `-f` and `-r` flags and [built-in network exclusions](docs/reference/configuration.md#built-in-exclusions) still apply, and neither `--no-config` nor `-e` makes the workspace read-only.

| Command | Result |
| --- | --- |
| `sbx` or `sbx -w .` | Start a foreground Process with your default Image. |
| `sbx claude` or `sbx codex` | Start the selected agent in its Image’s Container on the same Workspace VM. |
| `sbx -e ubuntu` | Start a separate VM with the configured shares and network rules. `sbx` tries to remove it on exit. |
| `sbx --no-config` | Use a separate writable Ubuntu Snapshot on the same disk. Switching modes on a running VM requires a confirmed restart that ends all Processes. |
| `sbx --no-config -e` | Start a disposable Ubuntu VM without host defaults. |

In both launch modes, `sbx` finishes startup progress before handing the terminal to the guest. When standard input, output, and error are all terminals, `sbx` clears the visible screen and moves the cursor to the top left without erasing scrollback. It skips this step if you pass arguments after `--` or set `TERM=dumb` on your Mac.

Note that coding-agent sign-in and authenticated API calls haven't been verified end to end.

Use `sbx -w ls` for a directory named `ls` and `sbx ls` to list sandboxes. **`sbx -- ls` doesn’t select that directory.** It shares the current directory read-write and passes `ls` to the default image command. With Ubuntu, Bash treats `ls` as a script name. For a directory name starting with a hyphen, use `=` as in `sbx --workspace=-e`.

### Pass arguments to the guest

**Don't pass secrets.** Arguments can appear in process listings, and the guest can read or save them. `sbx` still opens an interactive terminal (TTY); `--` doesn't enable a separate stdin or automation mode.

Put all `sbx` options before the first standalone `--`. For this Process only, `sbx` appends each following argument to the image's full `CMD`, including any arguments already in it. Quote spaces and shell metacharacters on your Mac. A trailing `--` alone adds nothing.

- `sbx --version` or `sbx -v` prints the `sbx` version without starting a sandbox.
- `sbx --help` and `sbx claude --help` show `sbx` options and commands.
- `sbx claude -- --help` passes `--help` to Claude.
- `sbx -e ubuntu -- -c 'printf "%s\n" "$PWD"'` asks Bash in a disposable VM to print `/workspace`.

### Keep a project sandbox

The resolved project directory selects a **Workspace**. Its persistent disk keeps a separate writable **Snapshot** for each Image name and configuration mode (configured or `--no-config`). Run the same command in two terminals without `-e` to share one **Container**, including its guest home and saved credentials. Each launch starts a new foreground **Process** rather than resuming an earlier command or conversation. [Try it with two shells](docs/tutorials/two-terminals.md).

**Keep the owning Process open while you need its background jobs.** When the command exits, `sbx` cleans up its descendants even if another shell is open. Other Processes keep running. Normally the last Process in each Container stops that Container, and the last Container stops the VM. The disk and its Snapshots remain.

Your terminal may show `Reused` when joining a running VM, `Detached` when another Process remains, or `Stopped` after VM shutdown. `Detached` doesn’t mean you can reconnect. `Removed` on a disposable launch means the VM was removed; Container services and caches can remain on the Mac.

After changing `sbx` versions, a persistent launch can ask to [stop runs in other Workspaces](docs/how-tos/manage-disks.md#resolve-a-runtime-version-mismatch). **Save everyone’s work before confirming.** Press Enter to cancel.

If the VM is running, [review mount, mode and network changes together](docs/reference/setting-lifetimes.md#review-changes-to-a-running-vm) in a Mac terminal. Cancel by default, or continue without adding access when offered. **Confirming a restart ends all Processes and their descendants, even if the new launch fails.** Save your work first. Replaced sources need approval, and a mount that would hide guest data can block launch.

Run `sbx ls` on the Mac to [inspect a disk](docs/how-tos/manage-disks.md). Each row shows one Workspace and its total foreground Process count. Run `sbx ls ID` for resource details and counts by Image and configuration mode.

Run [`sbx ps ID`](docs/how-tos/manage-disks.md#find-the-terminals-using-a-workspace) to see recorded Processes and their Mac terminals. Omit `ID` to check all persistent Workspaces. `lost` means the launcher is gone, not that guest work ended.

`sbx stop ID` targets one idle VM. [`sbx stop -a`](docs/how-tos/manage-disks.md#stop-all-persistent-workspaces) checks all persistent Workspaces first. If any of those initial checks fail, it stops none. Both commands keep the disks.

**Save everyone’s work before using `sbx stop ID --force` or `sbx stop -af`.** A [confirmed forced stop](docs/how-tos/manage-disks.md#stop-an-active-vm) ends all active Processes in the selected VMs. `-af` asks once for all listed runs. Answer `y` to confirm or press Enter to cancel.

**`sbx rm ID` permanently deletes the stopped disk and every Snapshot.** To confirm removal, type the exact short or full ID shown in the prompt.

If `PROCESSES` shows `?`, don’t assume the VM is idle. [Check whether recovery is safe](docs/how-tos/recover-a-workspace.md) before using `sbx stop -f ID`.

### Reach a development server from your Mac

`sbx` doesn't open any host ports by default. `--forward PORT` (`-f`) forwards a guest TCP port to the same port on `127.0.0.1` on your Mac.

**Any local client on the Mac can connect, and any process in that VM can serve the port.** All Containers in the VM share the forwarding setting. Closing the terminal that requested it doesn't revoke access while the VM runs.

Seeing `Monitoring` next to a forwarded port only means `sbx` is watching for a service—not that forwarding is active. If the Mac port is already in use, `sbx` warns and retries without replacing the existing service. **Don't open `http://127.0.0.1:<PORT>` yet**, because your browser could send cookies to the wrong local service.

1. **On the Mac**, note the terminal path printed by `tty`, then open a persistent Ubuntu shell with forwarding. If the VM is running with different settings, [review the change](docs/reference/setting-lifetimes.md#review-a-network-change). Save your work before confirming a restart: it ends all Processes and their descendants.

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

   Find the `container exec -it` process whose `PPID` matches your `sbx` launcher's `PID`. Note the full `sbx-r-…` VM ID immediately before `/opt/sbx/sbx-guest attach`. `sbx ls` shows the disk ID, not this VM ID.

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

Port forwarding requires `/usr/bin/perl` with the `Socket`, `IO::Handle`, and `IO::Select` modules in the VM’s managed Ubuntu anchor, or in the selected Image for `-e`. If port forwarding fails to start, launch can fail. If monitoring fails later, your shell continues without forwarding. Over a forwarded connection, blocked writes can time out, and a client that closes its sending side has up to 10 seconds to receive the remaining response.

### Reach a Mac service from the guest

**Only grant access to a service you trust every process in the VM to use.** `--reverse PORT` (`-r`) lets the guest connect through `host.sbx:PORT` to `127.0.0.1:PORT` on your Mac, even with outbound traffic denied. The grant applies to any service that takes over that port. Local services may trust loopback clients without authentication.

All Containers in the VM share this grant. Closing the terminal that requested it doesn't revoke access while the VM runs.

For example, if your Mac serves a test HTTP endpoint on `127.0.0.1:8080`, start a VM on the Mac:

```sh
sbx ubuntu --reverse 8080 -w ~/Projects/example
```

In the guest, request the endpoint directly:

```sh
curl -q --noproxy '*' --max-time 5 http://host.sbx:8080/
```

Expect your test server's response. `Allowed` means the gateway permits the connection, not that the service is running. `sbx` doesn't set a service URL or proxy environment variable.

### Choose ports for a VM

Use TCP ports `1024`–`65535`. You can combine and repeat the flags, for example `sbx -e -f 3000 -f 5173 -r 8080`. At VM start, flags for one direction replace its entire [configured list](docs/reference/configuration.md#tcp-ports) without changing the other direction. A list in `.sbx/config.yaml` takes precedence over the Mac default for that direction, even if the list is empty.

A new terminal inherits running ports for directions it omits.

If you request different ports or change outbound rules, [review the changes in a terminal](docs/reference/setting-lifetimes.md#review-a-network-change). **Restarting ends all Processes and their descendants.** Save your work first and repeat any port flags you still need, even if you’re restarting only to change a mount.

## Documentation

| I want to… | Guides |
| --- | --- |
| Install or update `sbx` | [Install, update, or remove sbx](docs/how-tos/install.md) |
| Work in multiple terminals | [Use one sandbox from two terminals](docs/tutorials/two-terminals.md) · [How Processes share a VM](docs/explanations/workspace-lifecycle.md) |
| Manage a sandbox | [Inspect and manage disks](docs/how-tos/manage-disks.md) · [Recover after losing a terminal](docs/how-tos/recover-a-workspace.md) |
| Configure access | [Local configuration](docs/reference/configuration.md) · [What the guest can access](docs/explanations/host-access.md) · [When settings take effect](docs/reference/setting-lifetimes.md) |
| Customize an image | [Inspect and build images](docs/how-tos/build-an-image.md) · [Why a rebuild leaves your disk unchanged](docs/explanations/image-generations.md) |
| Test or release `sbx` | [Test the checkout](docs/development/testing.md) · [Publish a release](docs/development/release.md) |
