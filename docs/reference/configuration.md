# Local configuration

Set Mac defaults in `~/.sbx/config.yaml` and override them in the selected workspace's `.sbx/config.yaml`. Both files are optional and accept the **same keys and values**. The built-in defaults below allow some [host access](../explanations/host-access.md) even without either file.

**Trust the workspace and review its file before each launch, including joins and `-e`.** Without separate approval, contributors can select an image, import exported Mac variables, forward your SSH agent, share Claude settings and writable project history, change host CA trust, or loosen [outbound restrictions](#outbound-network-rules). Mac defaults aren't limits. The [project port prompt](#project-port-requests) covers only additional TCP ports. Check [when changes take effect](setting-lifetimes.md) for a running VM.

**Upgrading?** [Migrate the old paths](#migrate-the-old-paths) before creating `~/.sbx` or running the current [checkout or local Homebrew build](../how-tos/install.md). Older versions ignore the new paths, including network restrictions.

| Key | Default if omitted |
| --- | --- |
| [`default_image`](#defaults-and-precedence) | `ubuntu` |
| [`ssh`](#ssh-and-tool-sharing) | Share `~/.ssh/known_hosts` when present; don't forward the SSH agent. |
| [`claude`](#ssh-and-tool-sharing) | Share available instructions, rules, agents, and skills; don't share settings or [project history](#claude-project-history). |
| [`codex`](#ssh-and-tool-sharing) | Share available instructions and skills. |
| [`env`](#session-variables) | Pass no additional session variables. |
| [`git.user`](#git-identity) | Read your Mac's global Git name and email when available. |
| [`network`](#outbound-network-rules) | Allow outbound IPv4 TCP and UDP subject to [built-in exclusions](#built-in-exclusions). No [forward or reverse ports](#tcp-ports). |
| [`trust_host_cas`](#host-ca-trust) | `true`: import eligible macOS root certificates. |

## Configuration file

Keep credentials out of both files. Use regular files without symbolic or hard links. Write each as UTF-8, at most 64 KiB, containing a single YAML mapping with unique string keys. Use `true` and `false` for booleans, and quote ambiguous strings. `sbx` rejects unknown keys, tags, anchors, aliases, and explicit `null`. An empty file supplies no overrides. Combine examples into one mapping without repeating top-level keys.

**Mac defaults.** Use an absolute `HOME` path without `..`. You must own `~/.sbx` and its configuration file. `~/.sbx` must be a real directory with no group or other write access. `sbx` creates it with mode `0700` when it first needs to write state. Restrict the Mac file's permissions:

```sh
chmod 600 ~/.sbx/config.yaml
```

`sbx` stores internal state in `~/.sbx/state`. Keep that directory private (`0700`) and leave its files (`0600`), including `startup.lock`, in place between runs. Don't edit state files directly to change a setting.

**Workspace settings.** `sbx` looks only in the directory selected with `-w` or, by default, the current directory. It doesn't search parent directories or locate the Git root. At launch it creates the top-level `.sbx` directory if missing, not the file. The directory must be a real directory, not a symbolic link.

Edit the file on your Mac. The guest can read `/workspace/.sbx` but can't write through this mount, even with `-e` or `--no-config`. If `sbx` can't verify the read-only mount, it refuses the session. Keep the directory in place while the VM runs. Only this path is protected: `.git` and nested directories such as `/workspace/child/.sbx` remain writable. [Review the limits of read-only mounts](../explanations/host-access.md#files-and-credentials).

### Migrate the old paths

Version 0.3.0 reads Mac defaults from `~/.sandbox/config.yaml` and project port requests from `.sbx/config.yml`. The current checkout doesn't move or import either layout. While `~/.sandbox` exists, it refuses launches, builds, image inventory, and disk management. `--no-config` skips settings, not this check: creating a second state directory could separate existing disks from their ownership records.

**If both `~/.sandbox` and `~/.sbx` exist, stop.** Preserve both trees and seek help identifying the correct state. Don't merge, overwrite, or delete either one. If only the workspace file needs migration, go to step 4.

1. **Before switching versions**, [back up important guest files with the old CLI](../how-tos/install.md#before-you-switch). Moving state preserves ownership records, not access to the guest: the new CLI won't start or join disks created without read-only protection for `/workspace/.sbx`. Close all sessions and finish any builds. Use the old CLI to confirm the VMs are stopped and note their full IDs. Resolve uncertain sessions or operations before proceeding.
2. **Back up the entire `~/.sandbox` directory privately.** Verify that you own it, that it isn't a link, and that `~/.sbx` doesn't exist, even as a dangling link.
3. **Manually rename `~/.sandbox` to `~/.sbx`.** Keep the configuration, `images/`, and all of `state/` together, including locks, disk IDs, and ownership records. Preserve ownership and permissions. Don't edit the records, move the guest disks, or run an older CLI after the move. If you have `config.toml`, [convert it separately](#migrate-from-toml).
4. **In each workspace**, review `.sbx/config.yml` before renaming it to `.sbx/config.yaml`. Check that the old file is a regular file without links and the new name is unused. If both exist, preserve both and resolve the conflict manually without overwriting either. Launches refuse the old name even alongside the new one. Builds and `--no-config` launches skip project files.
5. **With the new CLI**, check `sbx images` and [compare the full IDs from `sbx ls`](../how-tos/manage-disks.md#identify-the-disk) with your previous inventory. If disks are missing, stop before launching and preserve the backup. Renaming the directory doesn't make an incompatible disk reusable.

### Migrate from TOML

Version 0.1.2 used `~/.sandbox/config.toml` and ignored YAML, including network restrictions. [Move the complete directory first](#migrate-the-old-paths). If `~/.sbx/config.toml` exists—even alongside `config.yaml`—the current `sbx` checkout refuses to launch or build unless you pass [`--no-config`](#defaults-and-precedence). Keep in mind that `--no-config` also skips configured network restrictions.

Translate `default_image` into `config.yaml` without overwriting existing settings, then move `config.toml` out of `~/.sbx`. Renaming `config.toml` without converting its syntax isn't enough. Remove `default_profile`, `-p`, `--profile`, and `--no-profile` from your setup. There is no `sbx profiles` command, and `sbx` neither imports nor deletes old profile directories.

Review [host CA trust](#host-ca-trust) before launching, because `sbx` now imports eligible roots from your Mac rather than certificates from a named profile. [Check any legacy disks](../how-tos/manage-disks.md#replace-a-disk-safely) before upgrading.

## Defaults and precedence

For both persistent and disposable launches, the first applicable value wins: **command-line image or port flags → workspace file → Mac file → built-in default**. Launches validate both files before applying overrides. Invalid settings block launch even when another file or a flag would replace them. If settings change during setup or confirmation, review both files and retry.

- The image name selects the persistent disk. For a [custom image](../how-tos/build-an-image.md), specify its local name and build it before first use.
- `ssh`, `claude`, `codex`, `git`, and `network` inherit each omitted field. An empty mapping (`{}`) inherits everything. Explicit `false` overrides `true`, including for `trust_host_cas`. Keep [Git name and email](#git-identity) together.
- Each list of skills, outbound rules, or ports replaces its inherited list. Use `[]` to clear it. At VM start, [port flags](#tcp-ports) override only their direction. [Session variables](#session-variables) merge by name instead.

For example, suppose `~/.sbx/config.yaml` specifies these defaults, including a [required skill](#ssh-and-tool-sharing) named `review`:

```yaml
default_image: codex
ssh: {known_hosts: false}
codex: {instructions: false, skills: [review]}
env: [MODE=debug, REGION=local]
```

In one workspace's `.sbx/config.yaml`, override just these settings:

```yaml
default_image: ubuntu
codex: {skills: []}
env: [MODE=test]
```

From this workspace, `sbx` and `sbx -e` open Bash with `MODE=test` and `REGION=local`, without sharing `known_hosts`. `sbx codex` selects Codex without sharing instructions or skills.

- `sbx build IMAGE` validates only the Mac file. It always builds the image you name and doesn't import session variables, Git identity, or shared Mac home files.
- **`--no-config` skips configured network restrictions too.** It bypasses Mac and project configuration, shared Mac home files, Git defaults, and host CA import. A persistent launch with `--no-config` selects a separate disk, while `/workspace` remains writable and [built-in network exclusions](#built-in-exclusions) still apply.
- Help, inventory, and disk management don't require valid launch defaults. `sbx ls` checks trust for each configured disk against its recorded workspace without importing session variables or creating a workspace `.sbx` directory. If verification fails, it marks that disk [`stale-trust`](../how-tos/manage-disks.md#replace-a-disk-safely).

## SSH and tool sharing

**Check where symbolic links point before launching, even without a config file.** For read-only shares, `sbx` follows links in the selected Mac path and mounts the target at the original guest path. For example, if `~/.ssh/known_hosts` links to a private file, every image can read that file by default. Review the entire target: read-only access doesn't prevent copying, execution, or disclosure.

SSH settings apply to all images. Tool settings follow the executable name in the verified command rather than the image name—for example, a custom image that runs `/opt/tools/claude` uses Claude settings. When present, `sbx` mounts the following sources read-only at the matching paths under `/home/sandbox`:

| Key | Source on the Mac |
| --- | --- |
| `ssh.known_hosts` | `~/.ssh/known_hosts` |
| `claude.instructions` | `~/.claude/CLAUDE.md` |
| `claude.rules`, `claude.agents` | `~/.claude/rules/`, `~/.claude/agents/` |
| `claude.skills` | Individual skills in `~/.claude/skills/` |
| `codex.instructions` | `~/.codex/AGENTS.md` |
| `codex.skills` | Individual skills in `~/.agents/skills/` |

For file and directory switches, omitting a key **in both files** skips a missing default source. Setting `true` requires the source to exist, and `false` disables sharing. A broken or looping link in an enabled source path blocks launch, even for a default.

For `claude.skills` and `codex.skills`, choose one of these forms:

- **Omitted:** Share any matching skills when present; skip if none exist.
- **`[]`:** Disable skill sharing.
- **`[review, write-tests]`:** Require every named skill.
- **`["*"]`:** Require at least one matching skill.

Each skill must be a direct child of the skills directory and resolve to a directory containing `SKILL.md`. The skills directory and individual skills can be links. Select a skill by its name in the skills directory, not its target's name. For example, if `~/.agents/skills/review` links to `~/dotfiles/checks`, `codex: {skills: [review]}` shares `checks` at `/home/sandbox/.agents/skills/review`, not the rest of `dotfiles` or the skills directory.

Skill names must be unique ignoring case, start with an ASCII letter, digit, or `_`, and use only those characters plus `.` or `-`.

Before sharing a skill, `sbx` checks that `SKILL.md` resolves to a readable regular file. If `SKILL.md` is a symbolic link, every link in the chain must be relative. Leaving the skill directory at any step blocks launch, even if the path leads back in.

During discovery, `sbx` warns and skips a skill if the link to the skill or its `SKILL.md` is broken or loops. Naming that skill explicitly blocks launch. Unsafe permissions or workspace overlap still block discovery.

For all read-only sources, including optional Claude settings:

- `HOME` and its ancestors must be real directories. Below `HOME`, links in the selected Mac source path can be relative, absolute, or chained. Targets can be outside your home directory.
- You must own the links, files, and directories you share. Files and directories must be readable. Neither they nor their user-owned parent directories may grant write access to the group or others. Hard-linked files and special files block launch.
- Keep sources separate from the writable workspace and any [shared project history](#claude-project-history). Even passing through one of those directories while resolving a source path blocks launch. `sbx` checks intermediate directories, including those before `..`.
- In-place edits on your Mac can reach running sessions. Changing the resolved source path or replacing a mounted file or directory can [block reuse of a disk](../how-tos/manage-disks.md#replace-a-disk-safely).

**Symbolic links inside a read-only directory stay links.** When scanning the directory, `sbx` doesn't follow or rewrite links, copy their targets, or mount additional Mac paths. Apart from the `SKILL.md` check above, broken and looping links inside the directory don't block launch. Linux resolves links in the guest, where a target such as `/workspace` remains writable.

To disable the default mounts while keeping Git and host trust defaults:

```yaml
ssh: {known_hosts: false}
claude: {instructions: false, rules: false, agents: false, skills: []}
codex: {instructions: false, skills: []}
```

The following permissions are **off by default**:

- **SSH agent:** The guest can request signatures from any key the agent makes available. Setting `ssh: {forward_agent: true}` requires `SSH_AUTH_SOCK` to point to a live Unix socket you own outside the workspace, with no symbolic links in its path. Forwarding itself doesn't mount your private keys or your host `~/.ssh` directory. Disable `known_hosts` sharing if you want the guest to manage its own file.
- **Claude settings:** The guest can read credentials stored in the file, and hooks can run commands. Setting `claude: {settings: true}` mounts the entire `~/.claude/settings.json` file read-only. `sbx` doesn't separately import tool login files or Codex configuration.

## Claude project history

**Off by default.** Project history sharing gives the guest read-write access to the project's entire history directory, not just one conversation. That directory can include tool results and memory, and guest edits or deletions affect your Mac immediately and survive both `-e` and `sbx rm`. Back up the directory and avoid concurrent writers before enabling `claude: {sessions: true}`.

For writable project history, `sbx` blocks launch if it finds symbolic links in the directory path (including `~/.claude`) or anywhere inside the shared directory. To use project history sharing, the resolved workspace path must be printable ASCII and at most 200 characters long. `sbx` replaces each non-alphanumeric character in that path with `-` to form the directory name under `~/.claude/projects/`, creates the directory if needed, and mounts it at `/home/sandbox/.claude/projects/-workspace`.

Because different paths can map to the same directory name, `sbx` blocks sharing if it finds conflicting workspace bindings or conflicting `cwd` values within the first 64 KiB of top-level `.jsonl` files. Missing metadata or a `cwd` of `/workspace` can't establish ownership, so don't rely on this check for isolation.

Opening a session doesn't resume a conversation automatically. An offline check with Claude Code 2.1.352 reopened synthetic history by UUID with `--resume`, but didn't verify interactive selection or authenticated chat.

## Session variables

Pass only values that the guest may read and use. There is no separate `secrets` key, and the guest doesn't inherit your entire Mac shell environment. Check [variable names and reserved words](#variable-names-and-reserved-words) before adding entries.

List each name only once per file. A workspace entry replaces the Mac entry for that name and leaves other names alone. `env: []` clears **all** inherited configured variables, not image defaults. `sbx` imports bare names only after merging both files. For example, if the Mac file lists `LANG` but the workspace sets `LANG=`, launch doesn't require `LANG` on your Mac.

```yaml
env:
  - 'MODE=debug=verbose'
  - LANG
  - PROMPT_PREFIX=
```

| Entry | Effect |
| --- | --- |
| `MODE=debug=verbose` | Sets `MODE` to `debug=verbose`. Only the first `=` separates the name and value; `sbx` performs no shell expansion or trimming after YAML decoding. |
| `LANG` | Imports the exported value from your Mac shell, even if empty. If the variable is unset on your Mac, launch fails before Apple Container setup—even if the image defines it. |
| `PROMPT_PREFIX=` | Sets `PROMPT_PREFIX` to an empty string rather than unsetting it. |

These values override matching image `ENV` entries for the new process, including when you join a running VM, while existing processes keep their values. Tools inside the guest can override them again, including through Claude's own `env` settings.

`sbx` passes values through process environments rather than command arguments, diagnostics, inventory, or saved state. Processes with sufficient access can still read them, and variable names can appear in arguments and error messages. Guest programs can also print or save values, and `sbx` doesn't redact their output.

### Variable names and reserved words

Use unique, case-sensitive names matching `[A-Za-z_][A-Za-z0-9_]*` and UTF-8 values without NUL bytes. Don't use `HOME`, `PATH`, `SSH_AUTH_SOCK`, or any name beginning with `SBX_` or `BASH_`.

Reserved shell names: `_`, `BASH`, `BASHOPTS`, `BASHPID`, `DIRSTACK`, `ENV`, `EPOCHREALTIME`, `EPOCHSECONDS`, `EUID`, `FUNCNAME`, `GROUPS`, `HISTCMD`, `HISTFILESIZE`, `HISTSIZE`, `IFS`, `LINENO`, `OLDPWD`, `OPTIND`, `PIPESTATUS`, `PPID`, `PWD`, `RANDOM`, `SECONDS`, `SHELLOPTS`, `SHLVL`, `SRANDOM`, `UID`.

## Git identity

By default, `sbx` reads only `user.name` and `user.email` from your Mac's global Git configuration, without following includes. These fields supply commit defaults rather than credentials, and missing fields remain unspecified. If Git is unavailable or the lookup fails, launch continues with a warning and no Git defaults.

To skip the Mac lookup, supply both nonblank values in the same file. A workspace `git.user` replaces the entire pair. `git: {}` inherits the Mac pair or, if neither file supplies one, uses the global Git lookup.

```yaml
git:
  user:
    name: Example Developer
    email: dev@example.invalid
```

The guest reads these defaults after `/etc/gitconfig`, so guest global settings, repository settings, and Git environment overrides all take precedence. If the image or `env` sets `GIT_CONFIG_SYSTEM`, `sbx` doesn't inject Git defaults.

When `sbx` injects Git defaults, it writes them to a temporary file in the guest's writable `/tmp` directory rather than the guest home directory. Other processes running as the guest user can read that file. A normal exit removes it, whereas a forced shutdown can leave it on disk. Passing `--no-config` skips these defaults without clearing existing Git settings in the guest.

## TCP ports

**Ports in `~/.sbx/config.yaml` are authorized for every project that uses your config, including disposable VMs.** Prefer launch flags for one-off access. Each direction is independent of [outbound rules](#outbound-network-rules), even with `network.default: deny`.

- [`network.forward`](../../README.md#reach-a-development-server-from-your-mac) lets any local Mac client reach a listening guest service on the same port through Mac `127.0.0.1`. Any process in the VM can serve it.
- [`network.reverse`](../../README.md#reach-a-mac-service-from-the-guest) lets any guest process reach the same port on Mac `127.0.0.1` through `host.sbx`. Don't expose services that trust all local clients unless you intend to extend that trust to the guest.

Both lists default to `[]`. Use unquoted decimal integers from `1024` to `65535` without leading zeros. Duplicates count once. Address bindings, port remapping, and UDP aren't supported.

```yaml
network:
  forward: [3000, 5173]
  reverse: [8080]
```

At VM start, `sbx` chooses **one complete list per direction**: `--forward` (`-f`) or `--reverse` (`-r`) flags first, then the project list if present, then the Mac list. With the Mac settings above and no project file, `sbx -f 4000 -f 4001` forwards only `4000` and `4001` and retains reverse access to `8080`. When joining a running VM, [omitted directions inherit its settings](setting-lifetimes.md#running-vm).

### Project port requests

**Review requests even if you track `.sbx/config.yaml` in Git.** Other contributors can change the file. Check the workspace, direction, and ports in the Mac terminal before granting access. At each VM start, including a restart or disposable launch, `sbx` asks you to approve any additional ports requested by the project. Ports you specify with flags or authorize in the same direction in your Mac config don't require this approval.

Answer `y` at `[y/N]` to grant the displayed access until the VM stops. Pressing Enter cancels. If approval is required, both standard input and standard error must be terminals. `sbx` doesn't remember approvals for future starts. For a running VM, [review the change](setting-lifetimes.md#review-a-network-change) instead.

For example, set these ports in the [workspace file](#configuration-file) on your Mac:

```yaml
network:
  forward: [5173]
  reverse: []
```

With the Mac defaults above, this project forwards only `5173` and disables reverse access without asking for additional access. Omitting `reverse` would keep `8080`. **`--no-config` ignores both files, including their outbound restrictions**, but still applies explicit flags.

## Outbound network rules

**These rules apply to sessions, not image builds or [forward or reverse ports](#tcp-ports).** Automatic first-use builds also bypass them, and `--no-config` skips configured rules. If the gateway fails to start, `sbx` stops the launch rather than falling back to Apple Container's default network.

Set the following fields in either file. **The Mac policy isn't a hard limit.** For example, if your Mac sets `default: deny` and allows a server, a workspace that sets only `rules: []` removes that exception but keeps `deny`. A workspace that sets only `default: allow` keeps the Mac rules but allows unmatched destinations without a separate prompt.

- **`network.default`:** Action for unmatched destinations (`allow` or `deny`). Defaults to `allow`.
- **`network.rules`:** List of per-address rules. Defaults to `[]`.
- **Rule format:** Each entry must specify `allow` or `deny` for one exact IPv4 address, and each address can appear only once.
- **Unsupported selectors:** Domains, wildcards, ranges, ports, HTTP methods, and paths aren't supported.
- **Size limit:** The JSON-encoded policy, including reverse ports, must fit within 64 KiB in each file and after applying overrides.

To allow only gateway DNS and one server, replace `10.20.30.40` with the server's address:

```yaml
network:
  default: deny
  rules:
    - allow: '192.168.127.1'
    - allow: '10.20.30.40'
```

The gateway's DNS resolver listens on `192.168.127.1:53`. With `default: deny`, allow `192.168.127.1` so the guest can use it. External DNS servers follow the same rules as other destinations, and allowing a DNS lookup doesn't allow connections to the IP addresses it returns.

To block one server instead, use this alternative `network` mapping:

```yaml
network:
  default: allow
  rules:
    - deny: '10.20.30.40'
```

Changing the policy doesn't restrict a running VM. On your next persistent launch, [review the change in a terminal](setting-lifetimes.md#review-a-network-change). Only a restart applies the new policy. Continuing keeps the old rules for every session.

### Built-in exclusions

The gateway forwards IPv4 TCP and UDP only; it doesn't forward IPv6 or fragmented packets. Configured rules can't override the exclusions below, even with `default: allow`:

- The gateway blocks loopback, link-local, multicast, `0.0.0.0/8`, `255.255.255.255`, and its private `192.168.127.0/24` link except gateway DNS (`192.168.127.1:53`) and explicitly granted [reverse TCP ports](#tcp-ports) at `192.168.127.1`.
- Before forwarding a TCP packet with the SYN flag or a UDP datagram, the gateway checks the destination against your Mac's interface addresses. For directly connected IPv4 subnets with a prefix length below 31, it also blocks the network and broadcast addresses. That extra check doesn't apply to `/31` or `/32` subnets.

The gateway performs these checks before forwarding rather than when opening a socket, and it doesn't repeat the interface check for TCP packets without SYN. These exclusions don't guarantee that your Mac is unreachable, and other private networks can still be reachable.

## Host CA trust

**Trust only certificates you intend the guest to use.** A certificate authority (CA) can authorize a TLS inspection proxy, and imported certificates are visible in the guest and may identify your organization.

By default, `sbx-builder` reads macOS user and administrator trust settings, even when reusing a cached image. It exports only public root certificates eligible for unrestricted TLS server trust; a restriction in either trust domain can exclude a root. It doesn't export private keys, leaf certificates, or the entire keychain.

- Set `trust_host_cas: false` to skip CA import while keeping other defaults. Passing `--no-config` skips configuration files and automatic host imports for one launch or build.
- If no roots are eligible, a new guest uses the ordinary image. When import is enabled, a missing helper or unreadable trust settings stop the launch rather than silently disabling trust.
- `sbx` records a fingerprint of eligible roots—not certificate contents—in disk metadata and rechecks trust before running your command. A changed root set or trust setting can require [replacing the disk](../how-tos/manage-disks.md#replace-a-disk-safely).
- Imported roots are added to the image's existing trust store; `sbx` doesn't reproduce macOS trust policy or remove other roots. Disabling import doesn't erase certificates from existing disks, images, or build caches. See [how builds use host CAs](../how-tos/build-an-image.md#how-builds-use-host-cas).
