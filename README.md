# sbx

This README describes the CLI, configuration keys and default permissions in **this source checkout**. **Homebrew stable v0.1.2** reads `~/.sandbox/config.toml` and ignores `~/.sandbox/config.yaml`, including [network restrictions](#restrict-outbound-traffic). Without configured defaults, `sbx -e .` on v0.1.2 opens a root shell in the stock Ubuntu guest.

**`sbx .` keeps a project sandbox by default.** The last confirmed exit stops the VM, but the disk can retain credentials, installed tools and other guest files. With no [configured defaults](#set-local-defaults), `sbx DIRECTORY` means `sbx ubuntu DIRECTORY`. Use `sbx -e .` for a disposable VM with the same image selection. In this checkout, both modes default to the non-root `sandbox` user in managed Ubuntu.

Each sandbox runs in a Linux ARM64 VM on an Apple Silicon Mac and starts in the directory shared at `/workspace`.

**The directory is writable, not a copy.** Changes and deletions affect your Mac immediately and survive exit. Choose a project directory without secrets. Even `--no-config` and `-e` expose everything in the workspace, including `.git`, `.env` and `.claude`. `sbx` refuses to share `~/.sandbox`, anything inside it or any directory that contains it (including your home), even before first use. `~/.sandbox` must not be a symlink.

**Even without a configuration file**, both modes share `~/.ssh/known_hosts` and [selected tool files](#control-ssh-and-tool-sharing) read-only when present. The guest can read your instructions, skills and, for Claude, rules and agents. Your [global Git name and email](#choose-a-git-identity) may also be visible. Eligible [macOS roots](#control-host-ca-trust) can authorize HTTPS connections in the guest and for packaged agent downloads. Use `sbx --no-config .` to skip home directory shares, host trust, Git defaults and all configured settings. This isn't isolation from the workspace.

## Install with Homebrew

Use an Apple Silicon Mac with macOS 26 or later and Homebrew 7 on your `PATH`. Homebrew supplies `python@3.14` and `container` to run `sbx`. **Image builds, including first-use builds, require [Apple Container](https://github.com/apple/container/releases) 1.8.0 exactly.** Homebrew's `container` formula isn't pinned. Review dependency changes before installing or upgrading. If Homebrew would install a different version, use Container 1.8.0, [install the helpers manually](#install-the-helpers) and [run from a checkout](#run-from-a-checkout) instead.

**Stable v0.1.2** doesn't support YAML, automatic host CA import or `--no-config`. To use these features, [run from a checkout](#run-from-a-checkout) and [migrate your defaults](#set-local-defaults) if you have a TOML file.

Choose one installation. A local `--HEAD` build and a release share the same `sbx` keg. Remove the previous installation before switching and check that nothing shadows `sbx`, `sbx-network` or `sbx-builder` on `PATH`.

### Install a release

After the [first release](#publish-a-release) reaches `main`, this public GitHub repository doubles as the tap. Replace `OWNER/REPO` with its GitHub name. In tap and formula names only, use lowercase and omit any `homebrew-` or `linuxbrew-` prefix from `REPO`. The explicit URL prevents Homebrew from looking for a separate repository.

```sh
brew tap OWNER/REPO https://github.com/OWNER/REPO.git
```

Review `Formula/sbx.rb` and trust only that formula, including future updates from this tap. Preview the install before proceeding:

```sh
brew trust --formula OWNER/REPO/sbx
brew install --dry-run OWNER/REPO/sbx
```

The release provides an `arm64_tahoe` bottle for macOS 26. If Homebrew builds from source, select Xcode 26 or later (Swift 6.2+); Homebrew supplies Go 1.26 or later. If the plan looks right, install and check the result:

```sh
brew install OWNER/REPO/sbx
container --version
sbx images
```

`sbx images` should show `ubuntu`, `claude` and `codex` as `packaged` without starting a VM.

To update, run `brew update` and `brew upgrade --dry-run OWNER/REPO/sbx`. Review the updated formula and dependency plan, then run `brew upgrade OWNER/REPO/sbx` and check `container --version` again.

### Build from a local checkout

With Xcode 26 or later selected, review the local `main` commit, including `Formula/sbx.rb`. From the root of the trusted checkout, check that `local/sbx` is unused and create a private tap from committed files only. Naming its remote `source` instead of `origin` keeps `brew update` from automatically loading changes from your checkout.

```sh
git clone --origin source --branch main --single-branch "file://$PWD" "$(brew --repository)/Library/Taps/local/homebrew-sbx" &&
  brew trust --formula local/sbx/sbx &&
  brew install --dry-run --HEAD local/sbx/sbx
```

If the dependency plan preserves Container 1.8.0, build and check the installation:

```sh
brew install --HEAD local/sbx/sbx
container --version
sbx images
```

`sbx images` should list `ubuntu`, `claude` and `codex` with `packaged` in the `SOURCE` column without starting a VM. [Image status](#inspect-image-definitions-and-build-records) depends on your local tags. Homebrew links `sbx`, `sbx-network` and `sbx-builder` on the Mac. The Linux guest helper stays beside the real network executable inside the package. Running `sbx` needs neither `uv` nor the checkout.

To update, review the new `main` commit in the original checkout, then fast-forward the tap and rebuild. `brew reinstall` reuses the HEAD installation. Run it in an interactive terminal with `HOMEBREW_NO_ASK` unset and without `--no-ask`; otherwise Homebrew can skip confirmation. Review any proposed dependency changes and answer `n` if they would replace Container 1.8.0 with another version. This keeps your working installation.

```sh
git -C "$(brew --repository local/sbx)" pull --ff-only source main &&
  brew reinstall local/sbx/sbx &&
  container --version &&
  sbx images
```

Optional developer check: Homebrew 7 can persistently enable developer mode, making future `brew update` runs track Homebrew's `main` instead of stable releases. If you accept that change, run `brew test --HEAD local/sbx/sbx`. Homebrew can reject installed dependency versions that differ from its catalogue before running the test.

To remove the package and its private tap without removing dependencies, close active sessions first. This leaves `~/.sandbox`, Container images and retained disks in place.

```sh
HOMEBREW_NO_AUTOREMOVE=1 brew uninstall local/sbx/sbx
brew untrust --formula local/sbx/sbx
brew untap local/sbx
```

## Publish a release

The [Release workflow](.github/workflows/release.yml) creates `vX.Y.Z` from `[project].version` in `pyproject.toml`. Use a **public GitHub.com repository** with a protected `main` as its default branch. The source archive and bottle must be public. Enable Actions and allow the publish job's `GITHUB_TOKEN` to write contents, create `v*` tags and push a formula-only fast-forward to `main`. Restrict tag creation to the release workflow and prevent tag moves and deletions.

The [Test workflow](.github/workflows/test.yml) runs the non-VM test suite only on pull requests. Direct pushes to `main` and manual releases skip that suite. Release starts with a version and tag check on Linux.

Before releasing, review the changes to `main`, including the workflow, and keep `main` unchanged during the run. Packaging uses a GitHub-hosted `macos-latest` runner. Check that the current image still produces an `arm64_tahoe` bottle and review which `container` version Homebrew will install. The formula is unpinned and publication stops unless `container --version` reports exactly 1.8.0. CI doesn't launch VMs or build guest images.

Both manual and automatic releases need an unused `vX.Y.Z` tag. Unless the stable section of `Formula/sbx.rb` is empty, `[project].version` must be higher than the stable version. For example, if both versions are `0.1.2`, a manual run fails even if `v0.1.2` doesn't exist.

- **Push to `main`:** increase `[project].version` to a new `X.Y.Z`, run `uv lock` and merge `pyproject.toml` and `uv.lock` into `main`. Leave `Formula/sbx.rb` alone. CI compares the versions before and after the entire push. If the version is unchanged, CI skips packaging and publication.
- **Manual release:** if the current version already meets both requirements, choose **Actions → Release → Run workflow** on `main`. This works for a first release with an empty stable section. Until the first formula update, the tap supports only `--HEAD`.

Release builds the bottle from the source commit's archive, verifies a local reinstall from the bottle, runs `brew test` and checks Container and `sbx images`. Only then does it tag that commit, publish the GitHub Release and update `Formula/sbx.rb` on `main`. Check all three results. Download the bottle, its JSON metadata and `SHA256SUMS` together and run `shasum -a 256 -c SHA256SUMS` in that directory to check both files.

If a run fails, inspect the tag and any draft or published release first. If no tag or release exists, fix the failure and review the current `main` tip. Retry with **Run workflow** only if the project version still meets both requirements. CI won't reuse a tag, even at the same commit. Don't move tags or overwrite assets. If the tag exists but publication is incomplete, investigate the partial release and use a higher version for a new run.

If the release succeeded but branch rules or a new commit blocked the formula push, recover from a clean, trusted checkout of the source commit. Use Python 3.11+ and replace `COMMIT` with the full SHA from the run. Download the archive at the URL printed by `python3 -I scripts/bottle.py OWNER/REPO COMMIT source-url`. Run `python3 -I scripts/bottle.py OWNER/REPO COMMIT verify ARCHIVE ASSETS` with that file and a directory containing only the three release assets. Save the output **outside** the checkout, review it against current `main` and submit only the stable section of `Formula/sbx.rb` through the normal review process. Never overwrite a newer release.

## Run

**These commands and defaults are for [this source checkout](#run-from-a-checkout).** Homebrew stable v0.1.2 reads `config.toml` and ignores YAML, including network restrictions. On that release, an unconfigured `sbx -e .` opens a root shell in the stock Ubuntu guest.

Keep `container` on `PATH` and check that `container --version` reports 1.8.0. The first launch may start Container services, install the recommended Linux kernel if missing, and download images. These downloads need internet access; Container keeps its cache and services after you exit.

All launches need `sbx-network` and its guest binary. Builds, including the first `sbx -e .` if the image isn't built yet, also need `sbx-builder`. A failed [packaged image build](#build-a-local-image) stops the launch; `sbx` never switches to stock Bash automatically.

Concurrent launches take turns checking and preparing Container, not running shells. Leave `~/.sandbox/state/startup.lock` in place, even between runs. You must own `~/.sandbox` and be the only user who can write to it. `sbx` creates `state` (`0700`) and its lock file (`0600`) if missing and refuses links or unsafe permissions instead of changing them.

`sbx` checks stdout and stderr separately for a terminal. Set `NO_COLOR=1` to disable `sbx` styling while keeping the terminal layout and live build progress.

Pass one relative or absolute directory:

```sh
sbx .
sbx ./src
sbx ~/Projects/example
```

No configuration file is required. With no [configured defaults](#set-local-defaults), `sbx .` and `sbx -e .` open Bash as the non-root `sandbox` user in managed Ubuntu. Escape command names used as directories with `sbx ./ls` or `sbx -- ls`. For a directory named `-e` or `--ephemeral`, use `sbx -- -e` or `sbx -- --ephemeral`.

`sbx` [keeps a project sandbox](#keep-a-project-sandbox) for every image unless you specify `-e` (short for `--ephemeral`). `--ephemeral` gives you a separate disposable VM with the selected tools and trust. For a new VM, `sbx` automatically builds packaged images and their required parents on first use ([`not built`, not `missing`](#inspect-image-definitions-and-build-records)):

```sh
sbx --ephemeral ubuntu .   # Bash with the packaged tools
sbx claude --ephemeral .   # Claude Code
sbx codex . --ephemeral    # Codex
```

With [host CA trust](#control-host-ca-trust) enabled, new packaged VMs use a separate image variant when there are eligible roots. `sbx` builds a missing variant on first use. If its record exists but the image is gone or changed, verification fails instead.

For a [trusted user image](#inspect-image-definitions-and-build-records), run `sbx build codex-java` first, then `sbx codex-java .` to keep the disk or `sbx -e codex-java .` for a disposable VM. Launch uses the recorded command, never builds a user recipe and won't substitute an ordinary image for a missing variant. Rebuild after changing roots before creating a new VM.

**Upgrading with cached images?** Before relying on OpenSSH or writable guest directories for tool settings, skills and hooks, run `sbx build ubuntu`, then `sbx build claude` or `sbx build codex` as needed. Rebuild derived images last. Older images can leave mount parents owned by root. Rebuilding doesn't change retained disks: test with `-e` and [replace the disk](#inspect-recover-or-discard-a-disk) only after saving important guest files.

For managed images, `sbx` checks the selected build and the new VM's image and mounts before starting the command. It won't switch to stock Bash if verification fails. Agent authentication and API access have not been verified end to end.

When standard error is a terminal, `sbx` shows launch and cleanup progress. `Reused` means you joined a running sandbox. `Detached` shows how many sessions remain. `Stopped` keeps the disk; `Removed` does not.

In disposable mode, `sbx` tries to remove the VM when you exit the agent or close Bash with `exit` or Ctrl+D. Files on the guest disk, including credentials stored there, are lost only when removal succeeds. Host files in `/workspace` and any [shared Claude project directory](#share-claude-project-history) survive removal. If `sbx` reports `cannot confirm cleanup` or the launcher is killed, check `container list --all` for a leftover disposable container. Verify ownership before removing only its exact ID. Never remove a persistent `sbx-p-` disk this way.

Both modes use Apple Container's default CPU and memory, but **not its default network**. Each VM uses one [sandbox gateway](#test-the-standalone-network-helper) for outbound IPv4 TCP and UDP, with DNS at `192.168.127.1`. No host ports are published by default. Before forwarding, the host checks direct IPv4 destinations against the Mac's current interface addresses and rejects matches. This check doesn't run at connection time or guarantee the Mac is unreachable. Other reachable private networks are allowed by default. You can [restrict outbound traffic](#restrict-outbound-traffic) by destination address. If the helper fails, there's no fallback. Close remaining terminals and restart the project to get a fresh gateway.

The helper uses guest root for network setup. Interactive commands run as `sandbox` with no new privileges. Use only trusted images with `/usr/bin/setpriv`, Ubuntu-compatible Bash and coreutils (including `/usr/bin/sleep`).

### Run from a checkout

[Install the helpers](#install-the-helpers) from this checkout unless matching versions are already first on `PATH`. In the stable v0.1.2 release, `sbx-builder` rejects the `host-cas` command for host CA import and `sbx-network` rejects the `--policy` flag for configured network rules. With [uv](https://docs.astral.sh/uv/) and Python 3.11+, you can run the Python source directly.

**Share a separate project directory, not the `sbx` checkout.** Keep the Python launcher, `pyproject.toml`, `.venv` and the helper binaries outside the writable workspace. Otherwise, the guest can change code that runs on your Mac the next time you launch `sbx`.

From the root of the trusted `sbx` checkout, replace `~/Projects/example` with an existing project directory:

```sh
uv run sbx ~/Projects/example
```

`uv tool install .` installs only the Python CLI; use `uv tool install --reinstall .` to refresh that copy after edits.

Run the CLI tests without launching VMs: `uv run python -m unittest discover -s tests -v`.

To test guest exit reporting and port forwarding, run `uv run --offline --frozen python -I -m unittest discover -s tests -p integration_publish.py -v` from the checkout. Have Container 1.8.0 running with its default kernel installed and `ubuntu:24.04` cached. Both tests also check for the cached init image listed below. Each creates and removes a disposable VM with a temporary workspace. One checks the guest exit status, recovery marker and cleanup; the other exchanges binary data on Mac loopback through the port monitor and relay.

To test both packaged agent downloads offline, run `uv run --offline --frozen python -I -m unittest discover -s tests -p integration_download.py -v` with the same Container prerequisites plus the cached default init image `ghcr.io/apple/containerization/vminit:0.60.1`. The test runs the download steps in a disposable VM with no network or host mounts. It substitutes local fixtures for HTTPS responses and checks CA selection, checksum failures and installation without running either agent.

## Reach a development server from the Mac

Use `--publish PORT` to make a guest TCP service available at `127.0.0.1:PORT` on the Mac. **Any local client can connect, and any process in that VM can serve the requested port.** Treat responses as untrusted. Don't send credentials just because the address is local.

```sh
sbx --publish 3000 .
sbx --ephemeral --publish 3000 --publish 5173 .
```

Start the server on guest localhost or a wildcard address. For example, open `http://127.0.0.1:3000/` on the Mac once an HTTP server is listening on guest port 3000. Use decimal ports from 1024 to 65535. There's no address or port mapping. If the port is busy, `sbx` reports the conflict and retries without replacing the existing listener. Until the port is free, you may reach a different service.

`Monitoring` means the requesting terminal is watching for the service to start, stop or restart. It doesn't mean the port is open on the Mac. Closing that terminal ends its forwarding even if other terminals keep the project running. You can add forwarding by joining the same project with `--publish`; it doesn't select a different disk. Builds never publish ports.

Forwarding uses the guest's `/usr/bin/perl` with `Socket`, `IO::Handle` and `IO::Select` (included in stock Ubuntu 24.04). If the monitor can't start, the shell may fail to launch. If the monitor fails after startup, the shell keeps running without forwarding. This relay is for development: blocked writes can time out, and a client that half-closes its connection has up to 10 seconds to receive the rest of the response.

## Keep a project sandbox

Use `sbx ubuntu .` for Bash, `sbx claude .` for Claude Code or `sbx codex .` for Codex. Project images also need writable `/tmp`.

Disks created with the old default network cannot start or accept new sessions. `sbx` won't reconfigure or delete them automatically. Use `sbx ls` to identify the disk and [follow the replacement steps below](#inspect-recover-or-discard-a-disk) only after saving any important guest data.

Open `sbx codex .` in two terminals for two processes on one disk. They share a guest home, including any credentials saved there, running services and temporary files. Each has its own terminal and exit code. Opening a new terminal doesn't reattach to a conversation. The last confirmed exit stops the VM, including background jobs. Reopen it with the same command to start a new process on the retained disk.

`sbx` selects a disk by image, resolved workspace and access. A symlink to the same directory selects the same disk. `--no-config` selects a separate disk, even if the config file is empty. All writers to the same workspace still share host files, including `.git`. Use separate checkouts for independent edits.

**Upgrading from a version with CA profiles?** All disks from that version, including ones with no profile, stay on disk under their original IDs. You can list, stop, recover or remove them, but a new launch never resumes them. Save important guest data before upgrading. New disks don't inherit the old guest home.

### Inspect, recover or discard a disk

Run `sbx ls` to find a disk by image, trust mode and workspace. `TRUST` shows `host` (host trust enabled, possibly with no eligible roots), `off` (`trust_host_cas: false`), `bare` (`--no-config`), or `legacy` / `legacy=NAME` for an old disk. In a terminal, `0` under `SESSIONS` means no sessions were found and `?` means the count is uncertain. `NOTES` appears only when at least one disk has a notice.

- `update` means a different ordinary build or CA variant is recorded. Existing disks keep their original image and command. Reopening a disk doesn't build anything.
- `stale-trust` means host trust was enabled or disabled, the eligible roots changed, or the configuration or trust settings can't be verified. New sessions are blocked, even on a running VM. Existing sessions aren't interrupted. Stopping alone doesn't remove old CAs.

A `stale shares` error at launch means the effective [home shares](#control-ssh-and-tool-sharing) no longer match the disk. Adding a skill, replacing a file by renaming over it, rotating an agent socket or disabling a share can block both restart and joining. Existing sessions keep their access; close them to stop sharing. Stopping doesn't change a disk's grants. You can still manage the disk by ID without the host files or agent.

**Before replacing a disk:**

1. Check [host trust](#control-host-ca-trust), sharing settings and sources. Correct any configuration, permission or helper errors. If the original grants are still appropriate and available, restore them and retry. For a user image, run `sbx build IMAGE` with the intended settings.
2. Test the replacement with `sbx --ephemeral IMAGE DIRECTORY`. The host directory is still writable. For a `bare` disk, use `--no-config` on both build and launch.
3. Keep the old disk until the expected agent or shell works and you've saved important guest data elsewhere. Then stop and remove the old disk as described below and repeat the launch without `--ephemeral`.

For `ID` below, use the ID shown by `sbx ls`. In a terminal, that's the first 12 lowercase hexadecimal digits after `sbx-p-` unless another disk shares those digits, even one you've removed. In that case `sbx ls` shows the required full ID. At a confirmation prompt, check the image, trust mode, state and workspace before typing the full ID shown there.

Piping or redirecting `sbx ls` always gives the full ID, image, trust mode, `rw`, state, session count or `unknown`, JSON-quoted workspace and any notices.

Before checking whether the sandbox exists, `sbx stop` and `sbx rm` may start Container services or install the recommended Linux kernel if missing.

- `sbx stop ID` stops only an idle sandbox and keeps its disk.
- `sbx rm ID` permanently discards a stopped guest disk, not the workspace or images. Type the full ID at the terminal prompt. These commands also work after the workspace moves or the image tag disappears.
- If the launcher was killed or a terminal was lost, the VM may still be running. An uncertain count isn't proof that the VM is idle. If an uncertain session blocks reuse, close any remaining sessions, then use `sbx stop --recover ID` only if you accept killing unobserved jobs. Recovery requires a running VM, the full ID at the terminal prompt, no live launchers and a matching marker for each uncertain session. It stops the VM but keeps the disk.

A fresh marker in guest `/tmp` indicates that `exec` reached the guest observer, not that the selected agent or shell started or finished. Jobs under the same guest user can interfere with these markers. If ownership, command delivery or a pending create, start, stop or delete cannot be verified, `sbx` blocks reuse. Confirmation cannot cancel a late request. Preserve `~/.sandbox/state` and seek operator assistance rather than removing locks, editing records or forcing deletion.

## Set local defaults

**Migrating from TOML?** Launch and build stop if `~/.sandbox/config.toml` exists, even alongside YAML. Translate `default_image` manually into the YAML format below and move the TOML file aside. Don't just rename it. Remove `default_profile` from your settings and replace `-p`, `--profile` and `--no-profile` in scripts with the [trust settings below](#control-host-ca-trust). `sbx profiles` is gone. `sbx` ignores old profile directories and never merges or deletes your configuration files.

`~/.sandbox/config.yaml` is optional and applies across projects. You must own this regular file. Don't use symlinks or hard links. Restrict access to yourself (`chmod 600 ~/.sandbox/config.yaml`). Use UTF-8, limit the file to 64 KiB and don't include secrets. `default_image` names a packaged or previously built user image. `trust_host_cas` takes only `true` or `false`. Use a single YAML mapping without duplicate keys, tags, anchors or aliases. Quote names that YAML could interpret as numbers or booleans.

```yaml
default_image: codex
trust_host_cas: true
```

With this example, `sbx .` opens a persistent Codex disk and `sbx -e .` runs Codex in a disposable VM. `sbx ubuntu .` overrides the default. A missing or empty file selects managed Ubuntu. `sbx build IMAGE` always builds the named image. `sbx` doesn't select images from project files or environment variables.

Launch and build validate the file even with an explicit image. `sbx build` doesn't resolve session variables, look up your Git identity or require share sources. Neither explicit nor first-use builds receive these session settings. To bypass both files for one command, use `sbx --no-config .` or `sbx build --no-config IMAGE`. This also disables host CA import, Git defaults and home shares. You can still specify an image. Help, `sbx images`, `sbx ls`, `sbx stop` and `sbx rm` don't require valid defaults.

### Control SSH and tool sharing

Shares are live mounts, not copies. Every guest process with access can read them. Review the **whole** selected directories, including scripts and other files, before launching. Read-only doesn't prevent use, disclosure or copying onto the guest disk. Don't put secrets there.

`ssh` applies to all commands. Tool sharing follows the executable name (`claude` or `codex`) in the selected build's command, including custom images and retained disks, not the image name. These defaults mount existing sources read-only at the same paths under the guest home (`/home/sandbox`):

| Setting | Mac source |
| --- | --- |
| `ssh.known_hosts` | `~/.ssh/known_hosts` |
| `claude.instructions`, `claude.rules`, `claude.agents` | `~/.claude/CLAUDE.md`, `~/.claude/rules/`, `~/.claude/agents/` |
| `claude.skills` | Each skill under `~/.claude/skills/` |
| `codex.instructions`, `codex.skills` | `~/.codex/AGENTS.md` and each skill under `~/.agents/skills/` |

To turn these defaults off while keeping Git and host trust, add:

```yaml
ssh: {known_hosts: false}
claude: {instructions: false, rules: false, agents: false, skills: []}
codex: {instructions: false, skills: []}
```

Omit a setting in the table to use its default and skip missing sources. Explicit `true` requires the source. Under `claude` or `codex`, use `skills: [review, write-tests]` to require those exact directory names or `skills: ["*"]` to select all skills and require at least one match. Each must be a direct child containing `SKILL.md`. Use unique names ignoring case, starting with an ASCII letter, digit or `_`, followed by those characters, `.` or `-`.

Keep sources outside the writable workspace, readable, owned by you and not writable by group or others. Don't use links, special files or untrusted parent directories. Unsafe sources can block launch even when selected by default. `sbx` rechecks the mounts and the identity of each source root on admission, not continuously. Editing in place can change what a running guest sees.

- **SSH agent forwarding is off.** `ssh: {forward_agent: true}` gives the guest access to the whole agent's signing authority, not just a key for this repository. It requires a live, user-owned Unix socket in `SSH_AUTH_SOCK` outside the workspace. `sbx` doesn't mount private keys or the host `.ssh` directory. The packaged guest has its own writable `~/.ssh`; a shared `known_hosts` file is read-only, so disable that share to maintain a guest-only file.
- **Claude settings are off.** `claude: {settings: true}` mounts the entire `~/.claude/settings.json` read-only, including any credentials or hooks. Hooks can run commands, and native `env` entries can override session values. `sbx` doesn't separately import tool login files, tokens or Codex configuration.

### Share Claude project history

**Off by default.** `claude: {sessions: true}` shares one whole project directory **read-write**, not just a conversation. It may include tool results, memory and other files. Guest writes and deletions affect the Mac and survive `-e` cleanup and `sbx rm`. Back it up and check the directory before enabling this across projects. Avoid simultaneous writers.

`sbx` uses the resolved workspace path, limited to printable ASCII and at most 200 characters. Replacing every non-alphanumeric character with `-` gives the directory name under `~/.claude/projects/`. `sbx` creates it if missing and mounts it at `/home/sandbox/.claude/projects/-workspace`. The mapping is lossy: different paths can share a name. `sbx` rejects conflicting workspace bindings and conflicting `cwd` values it finds in the first 64 KiB of top-level `.jsonl` files. Missing metadata or `/workspace` can't prove ownership. Don't rely on this check for project isolation.

Starting another session doesn't resume a conversation automatically. An offline check with Claude Code 2.1.352 opened a synthetic session by UUID using `--resume` and appended metadata. It didn't verify authenticated chat or interactive session selection.

### Set session variables

**Only pass values you trust the guest to see and use.** `sbx` doesn't copy your shell environment into the guest by default. Add `env` to `~/.sandbox/config.yaml` to set individual variables for the image command:

```yaml
env:
  - 'MODE=debug=verbose'
  - LANG
  - PROMPT_PREFIX=
```

- `KEY=value` sets a literal string. Only the first `=` separates the name and value. After YAML decoding, `sbx` doesn't trim or expand `$VARIABLES`, `~` or shell expressions.
- `KEY` imports the value exported to `sbx` on the Mac. An empty value is valid. If the variable is unset, launch fails before Container setup, even if the image defines it.
- `KEY=` sets an empty string, not an unset variable.

Use unique, case-sensitive names matching `[A-Za-z_][A-Za-z0-9_]*` and UTF-8 values without NUL. `HOME`, `PATH`, `SSH_AUTH_SOCK` and names starting with `SBX_` or `BASH_` are reserved. These shell variables are also reserved: `_`, `BASH`, `BASHOPTS`, `BASHPID`, `DIRSTACK`, `ENV`, `EPOCHREALTIME`, `EPOCHSECONDS`, `EUID`, `FUNCNAME`, `GROUPS`, `HISTCMD`, `HISTFILESIZE`, `HISTSIZE`, `IFS`, `LINENO`, `OLDPWD`, `OPTIND`, `PIPESTATUS`, `PPID`, `PWD`, `RANDOM`, `SECONDS`, `SHELLOPTS`, `SHLVL`, `SRANDOM` and `UID`.

Each launch, including `-e` and joining a running VM, overrides only the matching image `ENV` entries for that session. Changes don't affect existing processes or select a new disk. Programs can change values after launch; Claude Code's native `env` settings can still override them.

There is no `secrets` key. `sbx` keeps session values out of command arguments, diagnostics, status and saved sandbox state. Variable names can appear in arguments and errors. Values travel in process environments, including the Mac's Container client. Other processes with sufficient access, including those sharing the guest user, may read them. Guest programs can print or save them; `sbx` doesn't redact their stdout or stderr.

### Choose a Git identity

By default, including with `git: {}`, each launch reads only the Mac's global `user.name` and `user.email`, without following Git includes. Unset fields stay unspecified. If Git is unavailable or the lookup fails, `sbx` warns on stderr and continues without these defaults. To skip the lookup and supply both fields, use nonblank strings:

```yaml
git:
  user:
    name: Example Developer
    email: dev@example.invalid
```

These are commit defaults, not credentials. `sbx` doesn't copy your Git config or write to the guest home. It supplies system-scope defaults after `/etc/gitconfig`. Guest global settings take precedence, then repository settings. Git environment overrides such as `GIT_AUTHOR_NAME` still apply. An explicit `GIT_CONFIG_SYSTEM` in `env` or the image takes the place of the supplied defaults.

The guest needs writable `/tmp` for a private per-session Git config. Processes sharing the guest user can read it. The launcher removes it on normal command exit, but a forced shutdown or `SIGKILL` can leave it on the guest disk. `--no-config` skips both host and YAML defaults; it doesn't erase settings already in the guest or repository.

### Restrict outbound traffic

Add `network` to `~/.sandbox/config.yaml` to filter outbound IPv4 TCP and UDP in persistent and disposable VMs. **This doesn't restrict builds, including first-use builds.** `--no-config` skips the policy. Published ports are separate.

To deny all destinations except gateway DNS and one server, replace the example server address with yours:

```yaml
network:
  default: deny
  rules:
    - allow: '192.168.127.1'
    - allow: '10.20.30.40'
```

The gateway DNS address (`192.168.127.1`, port 53 only) is subject to the same rules. Omit its rule here to block those queries. Allowing DNS doesn't allow connections to the addresses it returns.

Rules are checked in order. The first match wins; repeated destinations are invalid. Unmatched addresses use `default` (`allow` unless set to `deny`). Rules default to an empty list. To block just one server instead:

```yaml
network:
  rules:
    - deny: '10.20.30.40'
```

Use exact IPv4 addresses only. Domains, wildcards, ranges, ports, HTTP methods and paths are rejected before startup. The encoded policy must also fit in 64 KiB. Don't list destinations the [gateway](#test-the-standalone-network-helper) always blocks: `0.0.0.0/8`, loopback, link-local, multicast, `255.255.255.255` or `192.168.127.0/24` except gateway DNS.

Changing the policy doesn't interrupt running sessions. Close all sessions on a persistent VM before reopening it with different rules. The disk stays the same.

## Control host CA trust

By default, `sbx-builder` reads the macOS user and administrator trust settings. It exports only public root CA certificates eligible for unrestricted TLS server trust, not private keys, leaf certificates or the whole keychain. A restriction in either domain can exclude a root. This adds trust to the image's existing roots; it doesn't reproduce macOS trust policy or remove roots already in the image.

**Only enable this for guests you trust.** The certificates are visible to the guest and may identify your organization. A trusted CA can authorize a TLS inspection proxy. To skip import while keeping other defaults, set `trust_host_cas: false`. For a single build or launch, use `--no-config` instead. Neither option erases certificates from existing disks, images or builder caches.

With no eligible roots, `sbx` uses the ordinary image. If the helper is missing, fails or returns invalid data, `sbx` stops instead of silently dropping trust. It rechecks the roots before running your command. For each persistent sandbox, the metadata on your Mac records the trust setting and, when enabled, a fingerprint of the eligible roots. That metadata doesn't include the PEM certificates, but the guest disk can retain them after the VM stops. Changing the setting, adding a first root or removing the last one can all require [replacing the disk](#inspect-recover-or-discard-a-disk).

## Inspect image definitions and build records

Run `sbx images` to check which ordinary images are present locally. For example, in an 80-column terminal:

```text
NAME    SOURCE    STATUS         SIZE  CREATED
ubuntu  packaged  built      146.5 MB  2 hours ago
claude  packaged  built        1.5 GB  45 minutes ago
codex   packaged  not built         -  -
```

`SIZE` is the size Container reports for the local `:latest` tag's Linux ARM64 variant, in decimal units. `CREATED` shows the age of the image from its configuration, not when you pulled or tagged it. `-` means the tag is absent and `?` means the value is unavailable or ambiguous. Narrow terminals and redirected output show only `NAME`, `SOURCE` and `STATUS`.

`SOURCE` is `packaged` for built-in definitions, `user` for `~/.sandbox/images/<name>/Containerfile` or `recorded` when only a build record remains. `sbx` checks local tags with `container image list --format json` without starting Container, pulling images, reading defaults or changing state.

- `built`: the local `sbx/<name>:latest` tag exists, even without a build record. This doesn't verify ownership, recipe freshness or whether the image can launch. Generation tags and CA variants don't count.
- `not built`: neither the tag nor a build record exists.
- `missing`: a build was recorded but the `:latest` tag is gone. When building or creating a new sandbox, `sbx` fails verification instead of rebuilding the image. The same applies if the recorded generation tag is gone, even when the status is `built`.
- `pending`: publication or use as a parent hasn't been confirmed, regardless of the tag.
- `unknown`: the check failed. If Container is unavailable or returns an unreadable list, `sbx` warns and still lists definitions. Errors in definitions or build records cause a nonzero exit without hiding other valid entries.

To open a directory named `images`, use `sbx ./images` or `sbx -- images`.

Use only recipes you trust. Keep credentials and keys out of the image directory. You must own the input files and each directory from `~/.sandbox` down to them. Don't allow group or other write access, links or special files. Names use 1–63 lowercase ASCII letters, digits and internal hyphens. Built-in names, `images`, `profiles`, `build`, `ls`, `shell`, `stop`, `rm` and the `sbx-` prefix are reserved.

For example, save this as `~/.sandbox/images/codex-java/Containerfile` and check that `sbx images` lists `codex-java` with source `user`:

```dockerfile
FROM sbx/codex:latest
USER root
RUN apt-get update && apt-get install -y --no-install-recommends openjdk-21-jdk \
    && rm -rf /var/lib/apt/lists/*
USER sandbox
```

Use plain ASCII and uppercase instructions. Start with a single literal `FROM` such as `ubuntu:24.04` or `sbx/<name>:latest`. The supported subset is shell `RUN` (continue as shown with an indented `&&`), `USER root` or `USER sandbox`, simple `ENV NAME=value`, `CMD ["/bin/bash"]`-style argument lists and `COPY relative/file /absolute/destination`. Each `COPY` selects one regular file inside the same image directory. No hidden paths, globs, options, external sources, parser directives, extra stages or build mounts.

## Build a local image

Builds require `sbx-builder`, `sbx-network` with its guest binary, and Apple Container **1.8.0**. `sbx` uses Apple's pinned 0.13.3 builder shim in a separate `sbx-b-…` VM, not the shared `container build` VM. The shim has full capabilities inside its VM, with no host mounts or SSH forwarding. `RUN` uses the [sandbox gateway](#test-the-standalone-network-helper), with DNS at `192.168.127.1` and no fallback to the default network. Packaged builds need HTTP access to Ubuntu repositories and HTTPS for agent downloads. Apple's host services may contact registries to resolve and fetch images. `sbx` never pushes images.

Builds take turns using one private cache per `~/.sandbox`. The builder normally stops after each build; its disk retains cache data, potentially including copied files and certificates. A killed build can leave it running. If `sbx` reports a busy or mismatched builder, don't edit `~/.sandbox/state/builder.json` or remove containers by prefix. Check the exact ID and ownership and confirm no builds are active before stopping a leftover builder.

`sbx build IMAGE` builds or refreshes the ordinary Linux ARM64 image from a packaged or trusted user recipe, then builds the [host CA variant](#how-builds-use-host-cas) when needed. The builder receives a private snapshot of the checked `Containerfile` and only the files named by `COPY`. These files become readable data files (`0644`), not executables. Use `sbx ./build` to open a directory named `build`.

For a user image, finish as `USER sandbox` with `HOME=/home/sandbox` and an absolute `PATH`. Inherit the parent's command or set an argument list such as `CMD ["/bin/bash", "--noprofile"]`. Use a program name or absolute path and no `ENTRYPOINT`. Keep the executable and search path outside `/workspace`. `sbx` checks the image metadata, not the contents of the image or whether the program works.

```sh
sbx build ubuntu
sbx build claude
sbx build codex
```

Build progress goes to standard error. In a terminal, `sbx` shows elapsed time and counts completed steps out of those started so far. `REUSED` means `sbx` used a verified parent or base image, or kept the current generation after verifying identical output. Redirect standard error from `sbx build` for a numbered plain-text log. Automatic builds during launch show progress only in a terminal.

An agent build prepares `sbx/ubuntu:latest` if its status is `not built`. For the example above, `sbx build codex-java` applies the same rule to packaged parents (`ubuntu`, then `codex`) before building the extension. If a recipe starts with `FROM sbx/dev:latest` and `dev` is a user image, run `sbx build dev --no-config` first. `sbx` never builds a user parent automatically. To update a parent, rebuild it first and then rebuild the images that use it.

After verification, the local tag is `sbx/<name>:latest`. Leave the unique generation tags and `~/.sandbox/state` in place. `sbx` retains previous generations and refuses to replace unknown or changed tags.

If an interruption leaves a `:latest` update or use of a parent image recorded as pending, `sbx` blocks builds that need that image until it can verify completion. Staging an image without a managed parent leaves no such record. Don't delete state or retag images to bypass the check.

### How builds use host CAs

When [host CA trust](#control-host-ca-trust) is enabled, only the packaged Claude Code and Codex HTTPS download steps receive the roots as a temporary BuildKit secret. This includes a missing packaged parent and explicit rebuilds. The download still verifies TLS and the pinned SHA-256. User recipes and the Ubuntu build never receive that secret. A user recipe's own downloads must work with the ordinary base image's trust store.

The ordinary `:latest` image doesn't gain these roots. `sbx` installs them in a separate local variant of the requested image, not its parents. Compatible user images need Ubuntu's `update-ca-certificates` and OpenSSL for installation and verification. Clients that ignore the system trust store may need their own setup.

## Install the helpers

If you [installed with Homebrew](#install-with-homebrew), skip these steps only when its helpers match the `sbx` release or checkout you're using. With Swift 6.2 or later and Go 1.26, run these commands from a trusted checkout. Choose a trusted binary directory outside any shared workspace and keep the two network binaries together. On `PATH`, put the helper directory (`$HOME/.local/bin` below) ahead of older installations of `sbx-builder` and `sbx-network`. Keep `container` on `PATH` too.

```sh
mkdir -p "$HOME/.local/bin"
swift build --package-path src/builder --scratch-path dist/builder --force-resolved-versions -c release --product sbx-builder
install -m 755 dist/builder/release/sbx-builder "$HOME/.local/bin/sbx-builder"
cd src/network
go test ./...
go build -o "$HOME/.local/bin/sbx-network" .
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -o "$HOME/.local/bin/sbx-network-guest" ./guest
cd ../..
```

## Test the standalone network helper

`sbx` starts the network helper for builds and launches. To test one VM separately with a trusted Linux ARM64 image such as Ubuntu 24.04, create it with `--network none --dns 192.168.127.1 --cap-add NET_ADMIN`. Use a non-root workload: the capability lets guest root change networking. The helper needs root for TAP setup, then relays as UID/GID 65534 with no new privileges.

The two-argument form of `sbx-network` doesn't read `~/.sandbox/config.yaml` or apply its `network` rules. For a running VM, run `sbx-network /absolute/path/to/container ID` using the exact container ID. Wait for `READY` before using the network. Leave the helper running until the VM stops. It carries Ethernet over a private `container exec -i` stream, without a host listener. Before forwarding TCP connection attempts and UDP datagrams, the host checks direct IPv4 destinations against the Mac's current interface addresses. It rejects matches, loopback, link-local and the private `192.168.127.0/24` link except gateway DNS at `192.168.127.1:53`. The check happens before forwarding, not when the gateway opens a socket. It doesn't guarantee the Mac is unreachable. Other reachable networks, including private networks, are not isolated. IPv6 and fragmented packets are unsupported.

## Design background

The [original design proposal](docs/design.md) is a snapshot, not the current CLI reference. The choices in this README supersede it: persistence is the default, Python 3.11+ is required, Apple Container may contact registries, and `shell` and `--read-only` are not available.
