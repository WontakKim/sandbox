# sbx

Run Bash, Claude Code, or Codex in a Linux ARM64 VM while you edit the same project on your Mac. Open a second terminal to run tests alongside a server. When the last session exits normally, the VM stops. Persistent sessions reuse the disk for the same project, image, and configuration mode (with or without `--no-config`).

**The guest can change your original files.** `sbx` mounts the project read-write at `/workspace`, including `.git`, `.env`, and project settings. Even a disposable VM can edit or delete those files. Removing the VM doesn't undo those changes.

[Installation](#installation) · [Quick start](#quick-start) · [Usage](#usage) · [Documentation](#documentation)

## Requirements

- An Apple Silicon Mac running macOS 26 or later.
- [Apple Container](https://github.com/apple/container/releases) **1.8.0**. Image builds, including automatic first-use builds, require this version.
- Internet access for the first image downloads.

## Installation

**This guide describes the current checkout.** Homebrew stable v0.1.2 reads TOML and ignores `config.yaml`, **including network restrictions**. It has no `--no-config` or automatic host CA import. Without configured defaults, `sbx -e .` on that release opens a **root shell** in stock Ubuntu.

| Goal | Installation |
| --- | --- |
| Follow this guide with an installed `sbx` command | Build your local `main` with Homebrew below. |
| Run uncommitted changes | [Run from a checkout with `uv`](docs/how-tos/install.md#run-from-a-checkout). |
| Use the published version | [Install Homebrew stable](docs/how-tos/install.md#install-homebrew-stable) and follow the instructions for that version. |

For the local build, use Homebrew 7 and select Xcode 26 or later. If you already have `sbx` installed, [check how to switch installations](docs/how-tos/install.md#before-you-switch) first. Homebrew supplies Python 3.14, Go for the build, and Container, but **doesn't pin Container to 1.8.0**.

From the root of a trusted `sbx` checkout, review the committed `main` branch and its [formula](Formula/sbx.rb). Keep this checkout outside the project you share. Check that the `local/sbx` tap name is unused. These commands create a local tap from committed files only, trust its formula, and preview the install:

```sh
git clone --origin source --branch main --single-branch "file://$PWD" "$(brew --repository)/Library/Taps/local/homebrew-sbx" &&
  brew trust --formula local/sbx/sbx &&
  brew install --dry-run --HEAD local/sbx/sbx
```

If the plan would install an incompatible Container version, stop and [use `uv` with matching helpers](docs/how-tos/install.md#run-from-a-checkout) instead. Otherwise, install and check the result:

```sh
brew install --HEAD local/sbx/sbx
container --version
sbx images
```

Check for Container `1.8.0` and `ubuntu`, `claude`, and `codex` with source `packaged`. [Image status](docs/how-tos/build-an-image.md#check-the-image-inventory) can be `not built` or `unknown` before the first launch.

## Quick start

Choose an existing project without secrets. Replace `~/Projects/example` with its path. Don't share `~/.sandbox`, its contents, or any directory containing it, including your home. Keep the launcher checkout, its `.venv`, and helper binaries outside the workspace. Otherwise the guest could change code your Mac runs later.

Before launching, review [what the guest can access](docs/explanations/host-access.md). Even without a configuration file, the guest can read selected host files and may see your Git name and email. Eligible Mac root certificates can authorize TLS connections. If you're upgrading, [migrate any TOML defaults](docs/reference/configuration.md#migrate-from-toml) and [check your retained disks](docs/how-tos/manage-disks.md#replace-a-disk-safely) first.

1. **On the Mac**, open an Ubuntu shell. The first launch may start Container services, install a kernel, and build images. [Session network rules](docs/reference/configuration.md#outbound-network-rules) don't restrict builds.

   ```sh
   sbx ubuntu ~/Projects/example
   ```

2. **In the guest**, check the working directory and user, then exit:

   ```sh
   pwd
   id -un
   exit
   ```

   Expect `/workspace`, then `sandbox`. After `exit`, you're back on the Mac.

3. **On the Mac**, run `sbx ls`. If this was the only session, expect `stopped` and `0` sessions for your project. Repeat the launch command to open a new shell on the same disk.

## Usage

### Choose a command

```text
sbx [IMAGE] [-e | --ephemeral] [--no-config] [--publish PORT] DIRECTORY
```

An explicit image overrides [`default_image`](docs/reference/configuration.md#defaults-and-precedence). If neither is set, you get managed Ubuntu. A missing packaged image can build on first use. [Build custom images](docs/how-tos/build-an-image.md) explicitly.

Here `.` means the project, **not the launcher checkout**. With `uv`, run `uv run --locked sbx` from the checkout and pass the project's path instead of `.`.

**`--no-config` skips configured network restrictions** as well as home shares, Git defaults, and host trust. [Built-in network exclusions](docs/reference/configuration.md#built-in-exclusions) still apply. Neither `--no-config` nor `-e` makes the workspace read-only.

| Command | Result |
| --- | --- |
| `sbx .` | Open a persistent session with your default image. |
| `sbx claude .` or `sbx codex .` | Start the selected coding agent on its own project disk. |
| `sbx -e ubuntu .` | Start a separate VM with the configured shares and network rules. `sbx` tries to remove it on exit. |
| `sbx --no-config .` | Use a separate persistent Ubuntu disk, even with an empty config file. |
| `sbx --no-config -e .` | Start a disposable Ubuntu VM without host defaults. |

Use `sbx ./ls` or `sbx -- ls` for a directory named like a command, and `sbx -- -e` for a directory named `-e`. Run `sbx --help` for other commands. Agent sign-in and authenticated API calls haven't been verified end to end.

### Keep a project sandbox

Run the same persistent launch command in two terminals to share a VM, including its guest home, credentials, and services. Each terminal starts a new process, not a resumed conversation. [Try it with two shells](docs/tutorials/two-terminals.md).

- `Reused` means you joined a running VM. `Detached` means another session still uses it.
- `Stopped` means the last confirmed exit stopped the VM **and its background jobs**. Guest files remain on disk.
- `Removed` means the disposable guest was removed. Container services and caches can remain on the Mac.

Run `sbx ls` on the Mac to [inspect or manage a disk](docs/how-tos/manage-disks.md). If `SESSIONS` shows `?`, don't assume the VM is idle. [Check whether recovery is safe](docs/how-tos/recover-a-session.md).

### Reach a development server from your Mac

No host ports open by default. `--publish` forwards a guest TCP port to the same port on `127.0.0.1` on the Mac. **Any local client can connect, and any process in that VM can serve the port.**

`Monitoring` doesn't mean forwarding is active. If the Mac port is busy, `sbx` warns and retries without replacing the existing service. **Don't open the URL yet.** Your browser could send cookies to the wrong service.

1. On the Mac, run `sbx ubuntu --publish 3000 ~/Projects/example`.
2. In the guest, start your HTTP server on port `3000`, bound to localhost or a wildcard address.
3. In another Mac terminal, run `lsof -nP -iTCP:3000 -sTCP:LISTEN`. For the `127.0.0.1:3000` listener, run `ps -p PID -o tty,command` with the listed PID. Check that it belongs to your `sbx` launch, which may appear as a Python process. If you can't confirm that, wait and check again or choose another port for both the server and `--publish`.
4. Check the response without browser cookies: `curl -q --noproxy '*' --max-time 5 http://127.0.0.1:3000/`. Only open `http://127.0.0.1:3000/` in your browser if you recognize your application's response.

These checks help catch port conflicts, but they don't authenticate the service. Another process can imitate the response or take the port after you check. If forwarding stops or restarts, repeat steps 3 and 4 before opening or reloading the URL.

Use ports `1024`–`65535`. Repeat the option for more ports, for example `--publish 3000 --publish 5173`. You can add forwarding by joining a running sandbox. Closing the requesting terminal ends its forwarding, even if the VM keeps running.

The guest needs `/usr/bin/perl` with `Socket`, `IO::Handle`, and `IO::Select`. A startup failure can prevent launch. If monitoring fails later, the shell continues without forwarding. Blocked writes can time out. A client that closes its sending side has up to 10 seconds to receive the remaining response.

## Documentation

| I want to… | Guides |
| --- | --- |
| Install or update `sbx` | [Install, update, or remove sbx](docs/how-tos/install.md) |
| Work in multiple terminals | [Use one sandbox from two terminals](docs/tutorials/two-terminals.md) · [How sessions share a VM](docs/explanations/session-lifecycle.md) |
| Manage a sandbox | [Inspect and manage disks](docs/how-tos/manage-disks.md) · [Recover after losing a terminal](docs/how-tos/recover-a-session.md) |
| Configure access | [Local configuration](docs/reference/configuration.md) · [What the guest can access](docs/explanations/host-access.md) · [When settings take effect](docs/reference/setting-lifetimes.md) |
| Customize an image | [Inspect and build images](docs/how-tos/build-an-image.md) · [Why a rebuild leaves your disk unchanged](docs/explanations/image-generations.md) |
| Test or release `sbx` | [Test the checkout](docs/development/testing.md) · [Publish a release](docs/development/release.md) |
