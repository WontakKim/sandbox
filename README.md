# sbx

Run Bash, Claude Code, or Codex in a Linux ARM64 virtual machine (VM) while you edit the same project on your Mac. Open a second terminal to run tests alongside a server. When the last session exits normally, the VM stops. Your next session starts on the same guest disk.

**The guest can change your files.** Your Mac's project directory is mounted read-write at `/workspace`. There's no read-only mode. A guest can read, edit, or delete files there, including `.git`, `.env`, and project settings. Discarding the VM doesn't undo those changes.

[Open a shell](#open-your-first-shell) · [Manage disks](#keep-a-project-sandbox) · [Share a port](#reach-a-development-server-from-the-mac) · [Configure access](#set-local-defaults) · [Build an image](#build-a-local-image) · [Run tests](#test-the-checkout) · [Documentation](#documentation)

## Choose an installation

Use an Apple Silicon Mac with macOS 26 or later. Image builds, including automatic first-use builds, require [Apple Container](https://github.com/apple/container/releases) **1.8.0**.

**This guide describes the source checkout.** Homebrew stable v0.1.2 reads `~/.sandbox/config.toml` and ignores `config.yaml`, including its network restrictions. It has no `--no-config` or automatic host CA import. With no configured defaults, `sbx -e .` on that release opens a **root shell** in stock Ubuntu.

| Goal | Installation |
| --- | --- |
| Run local edits | [Run from a checkout](#run-from-a-checkout) with `uv` and Python 3.11+ |
| Install the CLI and helpers from committed local `main` | [Build from a local checkout](#build-from-a-local-checkout) with Homebrew |
| Use the published version | [Install a release](#install-a-release) with Homebrew |

## Run

In this checkout, both persistent and disposable sessions run as `sandbox` without new privileges. [Homebrew v0.1.2 has different defaults](#choose-an-installation). If you're upgrading, [migrate any TOML defaults](#set-local-defaults) and [check your retained disks](#replace-a-disk-safely) before launching.

### Run from a checkout

Use a trusted checkout with [uv](https://docs.astral.sh/uv/) and Python 3.11 or later. [Install the matching helpers](#install-the-helpers) first. Older helpers from v0.1.2 don't understand `host-cas` or `--policy`.

From the root of the `sbx` checkout, check the installation without launching a VM:

```sh
container --version
command -v sbx-network
command -v sbx-builder
uv run --locked sbx images
```

Check for Container `1.8.0` and the expected helper paths. Look for `ubuntu`, `claude`, and `codex` with `SOURCE` set to `packaged`. The [image status](#inspect-image-definitions-and-build-records) can be `not built` or `unknown` before the first launch.

For the rest of this guide, replace `sbx` with `uv run --locked sbx` when running from source. If you prefer a standalone Python command, `uv tool install .` installs only the CLI. Refresh it after edits with `uv tool install --reinstall .`.

### Open your first shell

Use the CLI and helpers from [this checkout](#choose-an-installation). The first launch may start Container services, install the recommended kernel, and download and build images. Downloads need internet access. [Session network rules](#restrict-outbound-traffic) don't restrict builds. Container keeps its services and caches after you exit.

1. **Choose a workspace.** Replace `~/Projects/example` with an existing project directory without secrets. Don't share `~/.sandbox`, its contents, or any directory containing it, including your home.

   Keep the `sbx` checkout, `.venv`, and helper binaries outside the workspace. Otherwise the guest could modify code your Mac runs on the next launch.

2. **Check [what the guest can access](docs/explanations/host-access.md).** Even without a configuration file, the guest can read [selected home files](#control-ssh-and-tool-sharing) and may see your [Git name and email](#choose-a-git-identity). Eligible [Mac root certificates](#control-host-ca-trust) can authorize TLS connections.

   `--no-config` skips these defaults **and any configured network restrictions**. It doesn't protect the workspace.

3. **Start Ubuntu on your Mac.**

   ```sh
   sbx ubuntu ~/Projects/example
   ```

   From a source checkout, the equivalent command is `uv run --locked sbx ubuntu ~/Projects/example`.

4. **Check the guest.** In the new shell, run:

   ```sh
   pwd
   id -un
   exit
   ```

   Expect `/workspace`, then `sandbox`. After `exit`, you're back on the Mac.

5. **Check the disk.** Run `sbx ls` on the Mac. If this was the only session, the row for your project should show `stopped` and `0` sessions. Run the same launch command to open a new shell on that disk.

Next, [open two shells on the same project](docs/tutorials/two-terminals.md) and watch what happens when one exits.

### Choose a command

```text
sbx [IMAGE] [-e | --ephemeral] [--no-config] [--publish PORT] DIRECTORY
```

An explicit image overrides `default_image`. If neither is set, you get managed Ubuntu. The examples below use `.` for the **project directory**, not the launcher checkout. When using `uv run` from the launcher checkout, pass the project's path instead of `.`.

| Goal | Command | Result |
| --- | --- | --- |
| Use your default image | `sbx .` | Open a persistent session. |
| Start a coding agent | `sbx claude .` or `sbx codex .` | Run the selected agent on its own project disk. |
| Try a fresh guest | `sbx -e ubuntu .` | Start a separate VM with the configured shares and network rules. `sbx` tries to remove the VM on exit. |
| Skip host defaults | `sbx --no-config .` | Use a separate persistent Ubuntu disk, even if the config file is empty. |
| Skip defaults and discard the guest | `sbx --no-config -e .` | Start a disposable Ubuntu VM. Workspace writes still persist. |

Use `sbx ./ls` or `sbx -- ls` for a directory named like a command. Use `sbx -- -e` for a directory named `-e`. Run `sbx --help` or `sbx build --help` for usage.

A missing packaged build can start automatically. A failed build or verification stops the launch, with no fallback to stock Bash. [Build custom images](#build-a-local-image) explicitly. Agent sign-in and authenticated API calls have not been verified end to end.

## Keep a project sandbox

Run the same image in the same directory from two terminals to start two processes in one VM. They share the guest home, saved credentials, running services, and temporary files. Each has its own terminal and exit status. A new session doesn't resume an agent conversation.

- `Reused` means you joined the running VM. `Detached` means another session still uses it.
- `Stopped` means the last confirmed exit stopped the VM, including background jobs. Guest files remain on disk.
- `Removed` means the disposable guest was removed. If cleanup is uncertain, check `container list --all`. Verify ownership and the exact disposable ID before removing anything. Never use this path to delete a persistent `sbx-p-` disk.

Changing the image or adding `--no-config` [selects another disk](docs/explanations/session-lifecycle.md#disk-selection). All VMs mounting the same project can edit the same files. Use separate checkouts for independent edits.

### Inspect, recover or discard a disk

Run `sbx ls` on the Mac. Match the image, workspace, and `TRUST` column before acting. `host` means host trust is enabled, even with no eligible roots. `off` means `trust_host_cas: false`. `bare` means `--no-config`. `legacy` or `legacy=NAME` identifies a disk from the old profile system.

| What you see | What to do |
| --- | --- |
| `update` | Keep using the recorded build or try its replacement with `-e`. Rebuilding doesn't upgrade an existing disk. |
| `stale-trust` | Check the configuration, `sbx-builder`, and [host trust](#control-host-ca-trust). The trust setting or roots changed, or verification failed. |
| `stale shares` at launch | Check the [selected sources](#control-ssh-and-tool-sharing), permissions, and SSH agent socket. A file replaced at the same path can count as a new source. |
| Network policy changed | Close all sessions on this VM. Reopen the same disk to start a gateway with the new policy. |
| `unknown` or `missing` under `STATE` | Don't attempt recovery. `sbx` must verify that the VM is running first. |
| `?` under `SESSIONS` | Don't assume the VM is idle. [Check whether recovery is safe](docs/how-tos/recover-a-session.md). |
| `unresolved-create`, `unresolved-start`, `unresolved-stop`, or `unresolved-delete` | A request may still take effect. Preserve `~/.sandbox/state` and seek operator assistance. Confirmation can't cancel a pending request. |

Use the `ID` from `sbx ls`. A terminal shows the first 12 lowercase hexadecimal digits after `sbx-p-` unless they also identify another disk, even a deleted one. In that case, use the full ID.

Recovery and removal require terminal input on stdin. Keep stderr attached to the terminal to see the preview and prompt. Check the target before typing the **full ID** to confirm.

For scripts, pipe or redirect `sbx ls`. Each row contains the full ID, image, trust mode, `rw`, state, session count or `unknown`, JSON-quoted workspace, and any notices. The CLI checks stdout and stderr separately. Set `NO_COLOR=1` to disable styling without losing the terminal layout or live progress.

`stop` and `rm` may start Container services or install a missing kernel before checking the disk. They don't require working launch defaults, the original directory, or an available image tag.

| Goal | Command | Conditions and consequences |
| --- | --- | --- |
| Stop a VM with no recorded sessions | `sbx stop ID` | Keeps the disk but stops background jobs. Active or uncertain sessions block the stop. |
| Recover after losing a launcher | `sbx stop --recover ID` | **May kill unseen jobs.** Requires a running VM, no live launchers, and a matching guest start marker for each uncertain session. Stops the VM and keeps the disk. |
| Permanently discard a disk | `sbx rm ID` | **Deletes guest files and saved logins.** Requires a stopped disk with no active or uncertain sessions. Leaves the workspace and images intact. |

If ownership or delivery can't be verified, don't edit records, delete locks, or force removal. See [why an exit can be uncertain](docs/explanations/session-lifecycle.md#why-an-exit-can-be-uncertain).

### Replace a disk safely

Changing trust or shares can block both joining and restarting. Existing sessions keep their access. Stopping alone doesn't change the disk's certificates or mounts.

1. Correct any configuration or permission errors. If the original settings and sources are still appropriate, restore them and retry before replacing anything.
2. For a custom image, run `sbx build IMAGE` with the intended settings. Test the new guest with `sbx -e IMAGE DIRECTORY`. For a `bare` disk, add `--no-config` to both commands. The test guest can still write to the project.
3. Save important guest files elsewhere. If you can't retrieve them, keep the old disk. Once the new guest works and you have a backup, stop and remove the old disk by ID. Launch again without `-e`.

Disks from the old profile system stay manageable by ID but new launches never resume them. Disks using Apple's old default network can't start or accept new sessions. Save guest data before upgrading.

## Reach a development server from the Mac

No host ports open by default. `--publish` exposes a guest TCP service on the same port at `127.0.0.1` on the Mac. **Any local client can connect, and any process in that VM can serve the port.**

`Monitoring` doesn't mean forwarding is active. If the Mac port is busy, `sbx` warns and retries without replacing the existing service. **Don't open the URL yet.** Your browser could send cookies to the wrong service.

1. On the Mac, run `sbx ubuntu --publish 3000 ~/Projects/example`.
2. In the guest, start your project's HTTP server on port `3000`, bound to localhost or a wildcard address.
3. In another Mac terminal, run `lsof -nP -iTCP:3000 -sTCP:LISTEN`. For the `127.0.0.1:3000` listener, run `ps -p PID -o tty,command` with the listed PID. Check that it belongs to your `sbx` launch, which may appear as a Python process. If you can't confirm that, wait and check again or choose another port for both the server and `--publish`.
4. Check the response without browser cookies: `curl -q --noproxy '*' --max-time 5 http://127.0.0.1:3000/`. Only open `http://127.0.0.1:3000/` in your browser if you recognize your application's response.

If forwarding stops or restarts, another process may take the port. Repeat the listener and `curl` checks in steps 3 and 4 before opening or reloading the URL.

Use ports `1024`–`65535`. Repeat the option for more ports, for example `--publish 3000 --publish 5173`. You can add forwarding by joining a running sandbox. Closing the requesting terminal ends its forwarding, even if another session keeps the VM running.

The guest needs `/usr/bin/perl` with `Socket`, `IO::Handle`, and `IO::Select`. A startup failure can prevent launch. If monitoring fails later, the shell continues without forwarding. Blocked writes can time out. A client that closes its sending side has up to 10 seconds to receive the remaining response.

## Set local defaults

The optional `~/.sandbox/config.yaml` applies across projects. There is no per-project configuration. For an existing sandbox, [check when your change takes effect](docs/reference/setting-lifetimes.md).

[SSH and tool files](#control-ssh-and-tool-sharing) · [Claude history](#share-claude-project-history) · [Environment](#set-session-variables) · [Git](#choose-a-git-identity) · [Network](#restrict-outbound-traffic) · [Host CAs](#control-host-ca-trust)

**Migrate TOML first.** Launch and build stop if `~/.sandbox/config.toml` exists, even alongside YAML. Translate `default_image` into YAML and move the TOML file aside. Don't just rename it. Remove `default_profile`, `-p`, `--profile`, and `--no-profile` from your setup. Review [host trust](#control-host-ca-trust) instead. There is no `sbx profiles` command. Old profile directories aren't imported or deleted.

**Protect the configuration.** You must own `~/.sandbox` and be the only user who can write to it. Don't use symlinks. Save the YAML as a regular file you own, without hard links. Restrict access with `chmod 600 ~/.sandbox/config.yaml`. Leave `~/.sandbox/state` (`0700`) and its files (`0600`), including `startup.lock`, in place between runs.

Use UTF-8, at most 64 KiB, and one mapping with unique keys. Tags, anchors, aliases, and unknown keys are rejected. Quote ambiguous strings. Keep secrets out of the file. For example, to select Codex by default:

```yaml
default_image: codex
trust_host_cas: true
```

With these settings, `sbx .` keeps a Codex disk, `sbx -e .` starts a fresh Codex VM, and `sbx ubuntu .` opens Bash. `sbx build IMAGE` always builds the named image. Merge the examples below into one mapping rather than repeating a top-level key.

Launch and build validate the configuration even with an explicit image. Builds don't import session variables, Git identity, or home shares. `--no-config` bypasses both configuration files for a launch or build. Help, inventory, and disk management don't require valid defaults.

### Control SSH and tool sharing

**Review the whole source before sharing it.** A read-only mount prevents writes through that mount, not copying, execution, or disclosure. The mounts are live. Changes made in place can reach a running guest.

By default, these sources are mounted read-only when present, at the corresponding paths under `/home/sandbox`. SSH settings apply to all images. Tool settings follow the executable in the verified image command, not the image name. A custom image running `/opt/tools/claude` uses the Claude settings.

| Setting | Source on the Mac |
| --- | --- |
| `ssh.known_hosts` | `~/.ssh/known_hosts` |
| `claude.instructions` | `~/.claude/CLAUDE.md` |
| `claude.rules`, `claude.agents` | `~/.claude/rules/`, `~/.claude/agents/` |
| `claude.skills` | Individual skills under `~/.claude/skills/` |
| `codex.instructions` | `~/.codex/AGENTS.md` |
| `codex.skills` | Individual skills under `~/.agents/skills/` |

To disable these mounts while keeping Git and host trust defaults:

```yaml
ssh: {known_hosts: false}
claude: {instructions: false, rules: false, agents: false, skills: []}
codex: {instructions: false, skills: []}
```

An omitted setting skips a missing source. Explicit `true` requires it. For skills, `[]` disables sharing, `[review, write-tests]` requires both named skills, and `["*"]` requires at least one match. Each skill must be a direct child containing `SKILL.md`. Names must be unique ignoring case. Start with an ASCII letter, digit, or `_`, then use those characters, `.` or `-`.

Keep sources outside the workspace, readable, owned by you, and not writable by group or others. Links, special files, and unsafe parent directories can block launch. The launcher rechecks source identities when admitting a session, not continuously.

SSH agent forwarding, Claude settings, and [Claude project history](#share-claude-project-history) are **off by default**. Review the access each option grants before enabling it:

- **SSH agent:** `ssh: {forward_agent: true}` lets the guest request signatures from the entire agent. It requires a live Unix socket you own outside the workspace, named by `SSH_AUTH_SOCK`. Private keys and the host `.ssh` directory aren't mounted. Disable `known_hosts` sharing if you want the guest to manage its own file.
- **Claude settings:** `claude: {settings: true}` shares the entire `~/.claude/settings.json` read-only, including credentials and hooks it contains. Hooks can run commands. Tool login files and Codex configuration aren't imported separately.

### Share Claude project history

**Off by default.** Enabling `claude: {sessions: true}` shares one whole project directory **read-write**, including any tool results and memory. Back it up first and avoid concurrent writers. Guest changes and deletions affect the Mac and survive `-e` and `sbx rm`.

The resolved workspace path must be printable ASCII, at most 200 characters. Replace each non-alphanumeric character with `-` to get its directory name under `~/.claude/projects/`. The launcher creates that directory if needed and mounts it at `/home/sandbox/.claude/projects/-workspace`.

Different paths can produce the same name. Conflicting workspace bindings or `cwd` values found in the first 64 KiB of top-level `.jsonl` files block sharing. Missing metadata or `/workspace` can't establish ownership. Don't rely on this check for isolation.

Opening a session doesn't resume a conversation automatically. An offline check with Claude Code 2.1.352 reopened synthetic history by UUID with `--resume`. It didn't verify interactive selection or authenticated chat.

### Set session variables

Only pass values the guest may read and use. There is no separate `secrets` key. The guest doesn't inherit your whole shell environment.

```yaml
env:
  - 'MODE=debug=verbose'
  - LANG
  - PROMPT_PREFIX=
```

| Entry | Effect |
| --- | --- |
| `MODE=debug=verbose` | Sets `MODE` to `debug=verbose`. Only the first `=` separates the name and value. No shell expansion or trimming follows YAML decoding. |
| `LANG` | Imports the exported Mac value, including an empty string. If unset, launch fails before Container setup, even if the image defines it. |
| `PROMPT_PREFIX=` | Sets an empty string rather than unsetting the variable. |

These values override matching image `ENV` entries for the new process, including when joining a VM. They don't change existing processes. Tools can override them again, including through Claude's own `env` settings.

Values travel in process environments, not `sbx` command arguments, diagnostics, inventory, or saved state. Other processes with sufficient access can read them. Names can appear in arguments and errors. Guest programs can print or save values; their output isn't redacted.

<details>
<summary>Variable names and reserved words</summary>

Use unique, case-sensitive names matching `[A-Za-z_][A-Za-z0-9_]*` and UTF-8 values without NUL. Don't use `HOME`, `PATH`, `SSH_AUTH_SOCK`, or names beginning with `SBX_` or `BASH_`.

Reserved shell names: `_`, `BASH`, `BASHOPTS`, `BASHPID`, `DIRSTACK`, `ENV`, `EPOCHREALTIME`, `EPOCHSECONDS`, `EUID`, `FUNCNAME`, `GROUPS`, `HISTCMD`, `HISTFILESIZE`, `HISTSIZE`, `IFS`, `LINENO`, `OLDPWD`, `OPTIND`, `PIPESTATUS`, `PPID`, `PWD`, `RANDOM`, `SECONDS`, `SHELLOPTS`, `SHLVL`, `SRANDOM`, `UID`.

</details>

### Choose a Git identity

By default, the launcher reads only `user.name` and `user.email` from your Mac's global Git configuration, without following includes. These are commit defaults, not credentials. Missing fields stay unspecified. If Git is unavailable or the lookup fails, launch continues with a warning and no Git defaults.

To skip the lookup, supply both nonblank values:

```yaml
git:
  user:
    name: Example Developer
    email: dev@example.invalid
```

The guest reads these defaults after `/etc/gitconfig`. Guest global and repository settings take precedence, as do Git environment overrides. An explicit `GIT_CONFIG_SYSTEM` in the image or `env` replaces the supplied defaults.

The per-session Git configuration uses writable guest `/tmp`, not the guest home. Processes sharing the guest user can read it. Normal exit removes it; forced shutdown can leave it on disk. `--no-config` skips the defaults without clearing existing Git settings.

### Restrict outbound traffic

By default, the gateway allows outbound IPv4 TCP and UDP to reachable destinations, including other private networks, subject to its [built-in exclusions](#test-the-standalone-network-helper). It checks direct destinations against the Mac's interface addresses before forwarding, not when opening a socket. This doesn't guarantee the Mac is unreachable.

**The policy applies to sessions, not builds or published ports.** First-use builds also bypass it. `--no-config` skips the policy entirely. There is no fallback to Apple's default network if the gateway fails.

To allow only gateway DNS and one server, replace `10.20.30.40` with the server's address:

```yaml
network:
  default: deny
  rules:
    - allow: '192.168.127.1'
    - allow: '10.20.30.40'
```

The gateway's own DNS resolver listens on `192.168.127.1:53`. With `default: deny`, allow `192.168.127.1` to use it. Connections to external DNS servers follow the same IPv4 rules as other traffic. Allowing a lookup doesn't allow connections to the addresses it returns.

To block only one server instead:

```yaml
network:
  rules:
    - deny: '10.20.30.40'
```

Each address can appear only once. Unmatched addresses use `default` (`allow` if omitted). `rules` defaults to an empty list. Use exact IPv4 addresses, not domains, wildcards, ranges, ports, HTTP methods, or paths. The encoded policy must fit in 64 KiB. Rules can't override built-in exclusions.

Changing the policy blocks new joins without interrupting active sessions. Exit all sessions and reopen the disk to apply the change.

## Control host CA trust

By default, `sbx-builder` reads macOS user and administrator trust settings, even for a cached image. It exports only public root certificates eligible for unrestricted TLS server trust. A restriction in either domain can exclude a root. It doesn't export private keys, leaf certificates, or your whole keychain.

**Trust only certificates you intend the guest to use.** A certificate authority (CA) can authorize a TLS inspection proxy. Certificates are visible in the guest and may identify your organization.

- Set `trust_host_cas: false` to skip import while keeping other defaults. Use `--no-config` to skip all defaults for one launch or build.
- With no eligible roots, a new guest uses the ordinary image. When import is enabled, a missing helper or unreadable trust settings stop launch rather than silently disabling trust.
- The launcher records a fingerprint of the eligible roots, not their certificate contents, in the disk's metadata. It rechecks trust before running your command. A changed root set or trust setting can require [replacing the disk](#replace-a-disk-safely).
- Import adds to the image's existing trust store. It doesn't reproduce macOS policy or remove other roots. Disabling it doesn't erase certificates from existing disks, images, or build caches.

## Inspect image definitions and build records

Run `sbx images` to see available definitions and ordinary image tags. It doesn't start Container, download images, or change state. For example:

```text
NAME    SOURCE    STATUS
ubuntu  packaged  built
claude  packaged  not built
codex   packaged  not built
```

`packaged` means a built-in recipe, `user` means a local recipe, and `recorded` means only a build record remains. A wide terminal also shows the Linux ARM64 image size in decimal units and the age from its configuration, not the download date. `-` means no tag; `?` means unavailable or ambiguous metadata.

| `STATUS` | Meaning |
| --- | --- |
| `built` | `sbx/<name>:latest` exists. This doesn't verify ownership, freshness, or launchability. |
| `not built` | No ordinary tag or record exists. Packaged images can build on first use. |
| `missing` | The recorded tag is gone. Verification stops rather than rebuilding it silently. |
| `pending` | Publication or use as a parent hasn't been confirmed. Don't retag images or delete state to bypass the check. |
| `unknown` | The lookup failed. Check the warning and Container availability. Invalid recipes or records cause a nonzero exit without hiding other valid entries. |

Generation tags and CA variants don't count toward `built`. A missing generation can prevent launch even when `:latest` exists. See [why rebuilding doesn't upgrade your disk](docs/explanations/image-generations.md).

## Build a local image

To add Java to Codex, extend its packaged image. Use only trusted recipes. Keep credentials out of the image directory. Builds run in a separate VM with a privileged builder, no host mounts, and no SSH forwarding. The private cache can retain copied files and certificates.

1. Create `~/.sandbox/images/codex-java/` and save this as `Containerfile` inside it. You must own the inputs and each directory from `~/.sandbox` down. Don't allow links, special files, or group or other write access.

   ```dockerfile
   FROM sbx/codex:latest
   USER root
   RUN apt-get update && apt-get install -y --no-install-recommends openjdk-21-jdk \
       && rm -rf /var/lib/apt/lists/*
   USER sandbox
   RUN javac -version 2>&1 | grep -E '^javac 21([.]|$)'
   ```

2. Run `sbx images`. Expect `codex-java` with source `user`. Then run `sbx build codex-java`. The final `RUN` checks the compiler as `sandbox`. The build fails unless `javac -version` reports Java 21.
3. After a successful build, try `sbx -e codex-java ~/Projects/example` with a writable test project. Expect Codex, not a Bash prompt. The image inherits the Codex command and its tool sharing defaults.
4. To keep a disk, run `sbx codex-java ~/Projects/example` without `-e`.

Only packaged parents build automatically. For a user parent such as `sbx/dev:latest`, run `sbx build dev --no-config` first. After changes, rebuild parents before children. To refresh older packaged images for OpenSSH or writable tool directories, run `sbx build ubuntu` first, then `sbx build claude` or `sbx build codex` as needed. Rebuilding doesn't change retained disks.

### Recipe requirements

- Use 1–63 lowercase ASCII letters, digits, and internal hyphens for the image name. Built-in names, `images`, `profiles`, `build`, `ls`, `shell`, `stop`, `rm`, and the `sbx-` prefix are reserved.
- Use plain ASCII and uppercase instructions. Start with one literal `FROM`, such as `ubuntu:24.04` or `sbx/<name>:latest`. Supported instructions are shell `RUN` (continue with an indented `&&`), `USER root` or `USER sandbox`, simple `ENV NAME=value`, `CMD ["/bin/bash"]`-style argument lists, and `COPY relative/file /absolute/destination`.
- Only the validated recipe and selected regular files enter the build context. `COPY` installs files with mode `0644`. Hidden paths, globs, external sources, parser directives, extra stages, and build mounts aren't supported.
- Finish as `sandbox` with `HOME=/home/sandbox`, writable `/tmp`, an absolute `PATH`, and no `ENTRYPOINT`. Inherit the command or supply an argument list. Keep the executable and search path outside `/workspace`. Supply Ubuntu-compatible Bash, coreutils (including `/usr/bin/sleep`), and `/usr/bin/setpriv`. Metadata checks don't prove the program works.

### How builds use host CAs

With [host trust](#control-host-ca-trust) enabled, only the pinned Claude Code and Codex download steps receive eligible roots as a temporary build secret. They still verify TLS and SHA-256. This also applies when building a missing packaged parent. Ubuntu and user recipes don't receive this secret.

The ordinary `:latest` tag stays unchanged by CA installation. A separate variant adds the certificates to the selected image, not its parents. Custom images need `update-ca-certificates` and OpenSSL. Clients that ignore the system trust store may need separate configuration.

### Build progress and interruptions

Builds share one private cache per `~/.sandbox` and run one at a time. The builder uses Apple's pinned 0.13.3 shim, not the shared `container build` VM. Build steps use the gateway. Apple Container may contact registries. Allow HTTP for Ubuntu packages and HTTPS for agent downloads. `sbx` doesn't push images.

Build progress goes to stderr. `REUSED` means a verified image or identical output was reused. Redirect stderr from `sbx build` for a numbered log. Automatic builds show progress only in a terminal.

A killed build may leave its builder running. Check the exact ID, ownership, and active builds before stopping one. Never remove containers by prefix, edit `~/.sandbox/state/builder.json`, or prune generation tags to clear an error.

## Install with Homebrew

Use Homebrew 7. Both installation methods share the same `sbx` keg. Close sessions and remove the previous installation before switching. Check that another `sbx`, `sbx-network`, or `sbx-builder` doesn't shadow the installed commands on `PATH`.

Homebrew supplies Python 3.14 and `container`, but **doesn't pin Container to 1.8.0**. Review the dependency plan before installing or upgrading. If it would replace 1.8.0 with a different version, stop and [run from a checkout](#run-from-a-checkout) with compatible helpers instead.

### Install a release

The published v0.1.2 release uses TOML, ignores YAML network policies, and opens an unconfigured `sbx -e .` as guest root. For this guide's YAML settings and launch defaults, use the [local build](#build-from-a-local-checkout) instead.

The source repository doubles as the tap. Add it with the explicit URL:

```sh
brew tap wontakkim/sandbox https://github.com/WontakKim/sandbox.git
```

Review `Formula/sbx.rb` before trusting it, including future updates. Preview the installation:

```sh
brew trust --formula wontakkim/sandbox/sbx
brew install --dry-run wontakkim/sandbox/sbx
```

The bottle targets Apple Silicon on macOS 26 (`arm64_tahoe`). For a source build, select Xcode 26 or later. Homebrew supplies Go. If the plan is compatible, install and verify:

```sh
brew install wontakkim/sandbox/sbx
container --version
sbx images
```

Expect Container 1.8.0 and three packaged image definitions. To update, run `brew update` and `brew upgrade --dry-run wontakkim/sandbox/sbx`. Review the formula and dependency plan before running `brew upgrade wontakkim/sandbox/sbx`. Check the Container version again.

### Build from a local checkout

This installs **committed files from your local `main`**, not working tree edits. Select Xcode 26 or later. Review the commit and formula, check that the `local/sbx` tap name is unused, and run from the trusted checkout root. Naming the remote `source` prevents automatic updates from the checkout.

```sh
git clone --origin source --branch main --single-branch "file://$PWD" "$(brew --repository)/Library/Taps/local/homebrew-sbx" &&
  brew trust --formula local/sbx/sbx &&
  brew install --dry-run --HEAD local/sbx/sbx
```

If the plan keeps Container 1.8.0, install and verify:

```sh
brew install --HEAD local/sbx/sbx
container --version
sbx images
```

Expect the three packaged definitions. Homebrew links the CLI and host helpers. The guest binary stays beside the network executable. Continue with [Open your first shell](#open-your-first-shell).

<details>
<summary>Update, test, or uninstall the local build</summary>

Review the new `main` commit first. Reinstall in an interactive terminal with `HOMEBREW_NO_ASK` unset and without `--no-ask`. Decline dependency changes that would replace Container 1.8.0.

```sh
git -C "$(brew --repository local/sbx)" pull --ff-only source main &&
  brew reinstall local/sbx/sbx &&
  container --version &&
  sbx images
```

`brew test --HEAD local/sbx/sbx` can persistently enable Homebrew developer mode, so future updates may track Homebrew's `main` instead of stable releases. Homebrew can reject mismatched dependency versions before running the test.

To uninstall, close active sessions first. These commands keep dependencies, `~/.sandbox`, images, and guest disks:

```sh
HOMEBREW_NO_AUTOREMOVE=1 brew uninstall local/sbx/sbx
brew untrust --formula local/sbx/sbx
brew untap local/sbx
```

</details>

## Install the helpers

Skip this step if matching Homebrew helpers are already first on `PATH`. All launches need `sbx-network` and its Linux guest binary. Builds and default host trust checks also need `sbx-builder`.

From the trusted checkout root, use Swift 6.2+ and Go 1.26. The commands below install or replace binaries in `~/.local/bin`. Keep that directory outside shared workspaces. Keep the two network binaries together.

```sh
mkdir -p "$HOME/.local/bin"
swift build --package-path src/builder --scratch-path dist/builder --force-resolved-versions -c release --product sbx-builder
install -m 755 dist/builder/release/sbx-builder "$HOME/.local/bin/sbx-builder"
go -C src/network build -mod=readonly -o "$HOME/.local/bin/sbx-network" .
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go -C src/network build -mod=readonly -o "$HOME/.local/bin/sbx-network-guest" ./guest
export PATH="$HOME/.local/bin:$PATH"
```

The `export` applies to the current shell. Keep `container` on `PATH` too. Return to [Run from a checkout](#run-from-a-checkout) to check the installation.

## Test the checkout

Run the [pull request checks](.github/workflows/test.yml) from the repository root without launching VMs:

```sh
uv run --locked --python 3.14 python -m unittest discover -s tests -v
go -C src/network test -mod=readonly ./...
go -C src/network vet -mod=readonly ./...
swift test --package-path src/builder --force-resolved-versions -c release
```

### Test with disposable VMs

These optional tests create and remove real VMs. First run the Python checks to prepare the environment. Have Container 1.8.0 running with its default kernel installed and both `ubuntu:24.04` and `ghcr.io/apple/containerization/vminit:0.60.1` cached.

```sh
uv run --offline --frozen python -I -m unittest discover -s tests -p integration_publish.py -v
uv run --offline --frozen python -I -m unittest discover -s tests -p integration_download.py -v
```

The first suite checks guest exit reporting and a binary round trip through a Mac loopback port. The second uses local HTTPS response fixtures in a VM without networking or host mounts. It checks trust selection, checksum failures, and installation without running an agent.

## Test the standalone network helper

Normal launches start the gateway automatically. For an isolated diagnostic, use a separate trusted Linux ARM64 test VM, not a managed project disk. Create it with `--network none --dns 192.168.127.1 --cap-add NET_ADMIN`. Use a non-root workload: guest root can change networking.

For the running VM, replace `ID` with its exact container ID and run `sbx-network /absolute/path/to/container ID`. Wait for `READY` and leave the helper running until the VM stops. This two-argument form **doesn't apply `config.yaml` rules**.

The guest helper configures TAP as root, then relays frames as UID/GID 65534 over a private `container exec -i` stream. The gateway blocks loopback, link-local, multicast, `0.0.0.0/8`, `255.255.255.255`, and the private `192.168.127.0/24` link except DNS at `192.168.127.1:53`. IPv6 and fragmented packets aren't supported.

## Publish a release

The [release workflow](.github/workflows/release.yml) publishes from a public GitHub.com repository with `main` as the default branch. Protect `main`, restrict creation of `v*` tags to the workflow, and prevent tag moves and deletions. Allow the publish job's `GITHUB_TOKEN` to create tags, publish assets, and push a formula-only fast-forward to `main`.

**Review and test before releasing.** The PR test suite doesn't run on direct pushes or manual releases. Keep `main` unchanged during the run. Check that GitHub's `macos-latest` runner still produces an `arm64_tahoe` bottle and that Homebrew supplies Container 1.8.0. CI doesn't launch VMs or build guest images.

### Select a version

Every release needs an unused `vX.Y.Z` tag. If the formula has a stable release, the project version must also be higher. For example, if both versions are `0.1.2`, even a manual run with no existing tag fails.

- **Push:** increase `[project].version` in `pyproject.toml`, run `uv lock`, and merge both `pyproject.toml` and `uv.lock` into `main`. Leave `Formula/sbx.rb` alone. An unchanged version across the entire push skips packaging and publication.
- **Manual:** if the current version already qualifies, choose **Actions → Release → Run workflow** on `main`. This also works for a first release with an empty stable section.

### Verify publication

After the Linux version check, the macOS job builds a bottle from the source archive, reinstalls it locally, runs `brew test`, checks Container, and runs `sbx images`. Verify that the tag points to the tested source commit, the GitHub Release contains all three assets, and the formula update reached `main`. Download the bottle, JSON metadata, and `SHA256SUMS` together. In that directory, run `shasum -a 256 -c SHA256SUMS` and expect both files to pass.

### Recover a failed release

Check the tag, drafts, and published releases before retrying.

- **No tag or release:** Fix the failure, review the current `main` tip, and retry manually only if the version still qualifies.
- **Tag exists but publication is incomplete:** Investigate the partial release. Don't move or reuse the tag or overwrite assets. Use a higher version for a new run.
- **Release published but formula push failed:** Recover the formula without publishing again. Never overwrite a newer release.

For formula recovery, use Python 3.11+ in a clean, trusted checkout of the source commit. Replace `OWNER/REPO` with the GitHub repository and `COMMIT` with the full source SHA.

1. Run `python3 -I scripts/bottle.py OWNER/REPO COMMIT source-url`. Download the archive at the printed URL.
2. Run `python3 -I scripts/bottle.py OWNER/REPO COMMIT verify ARCHIVE ASSETS`. Use the downloaded file for `ARCHIVE` and a directory containing only the three release assets for `ASSETS`. Save stdout **outside** the checkout.
3. Compare the generated formula with current `main`. Submit only the stable section of `Formula/sbx.rb` through normal review.

## Documentation

- [Use one sandbox from two terminals](docs/tutorials/two-terminals.md)
- [Recover after losing a terminal](docs/how-tos/recover-a-session.md)
- [How sessions share a VM](docs/explanations/session-lifecycle.md)
- [Why a rebuild leaves your disk unchanged](docs/explanations/image-generations.md)
- [What the guest can access](docs/explanations/host-access.md)
- [When settings take effect](docs/reference/setting-lifetimes.md)
