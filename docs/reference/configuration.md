# Local configuration

Set Mac defaults in `~/.sbx/config.yaml` and override them in the selected workspace's `.sbx/config.yaml`. Both files are optional and accept the **same keys and values**. The built-in defaults below allow some [host access](../explanations/host-access.md) even without either file.

**Trust the workspace and review its YAML, `.sbx/Containerfile` and copied inputs before each launch, including joins and `-i`.** Without separate approval, contributors can select an image, import exported Mac variables, forward your SSH agent, share Claude settings and writable project history, change host CA trust, or loosen [outbound restrictions](#outbound-network-rules). Mac defaults aren't limits. Check [when changes take effect](setting-lifetimes.md) for a running Workspace.

In your Mac terminal, `sbx` asks you to approve additional project [shares](#additional-host-paths) and [ports](#project-port-requests) for one Workspace run. On restart or the next run, the same prompt can cover [replacement sources](../how-tos/manage-disks.md#reapprove-a-replaced-file), even with a Mac grant.

| Key | Default if omitted |
| --- | --- |
| [`default_image`](#defaults-and-precedence) | `ubuntu` if no Image name or project recipe selects another Image. |
| [`share`](#additional-host-paths) | No additional Mac files or directories. |
| [`ssh`](#ssh-and-tool-sharing) | Share `~/.ssh/known_hosts` when present; don't forward the SSH agent. |
| [`claude`](#ssh-and-tool-sharing) | Share available instructions, rules, agents, and skills; don't share settings or [project history](#claude-project-history). |
| [`codex`](#ssh-and-tool-sharing) | Share available instructions and skills. |
| [`env`](#process-variables) | Import no Mac variables. Interactive launches can set `TERM=xterm-256color`. |
| [`git.user`](#git-identity) | Read your Mac's global Git name and email when available. |
| [`network`](#outbound-network-rules) | Allow outbound IPv4 TCP and UDP subject to [built-in exclusions](#built-in-exclusions). No [forward or reverse ports](#tcp-ports). |
| [`trust_host_cas`](#host-ca-trust) | `true`: import eligible macOS root certificates. |

## Configuration file

Keep credentials out of both files. Use regular files without symbolic or hard links. Write each as UTF-8, at most 64 KiB, containing a single YAML mapping with unique string keys. Use `true` and `false` for booleans, and quote ambiguous strings. `sbx` rejects unknown keys, tags, anchors, aliases, and explicit `null`. An empty file supplies no overrides. Combine examples into one mapping without repeating top-level keys.

**Mac defaults.** Use an absolute `HOME` path without `..`. You must own `~/.sbx` and its configuration file. `~/.sbx` must be a real directory with no group or other write access. `sbx` creates it with mode `0700` when it first needs to write state. Restrict the Mac file's permissions:

```sh
chmod 600 ~/.sbx/config.yaml
```

`sbx` stores private image, Workspace, operation and lock records under `~/.sbx/state`. Keep those directories private (`0700`) and leave the records and locks in place. Don’t edit state to change a setting. [Prepared caches](../how-tos/manage-disks.md#inspect-and-prune-prepared-caches) and temporary runtime disks live separately under `~/.sbx/cache` and `~/.sbx/runtime`.

**Workspace settings.** `sbx` looks only in the directory selected with `-w` or, by default, the current directory. It doesn't search parent directories or locate the Git root. At launch it creates the top-level `.sbx` directory if missing, not the file. The directory must be a real directory, not a symbolic link.

Edit the file on your Mac. The guest can read `/workspace/.sbx` but can't write through this mount, even with `-i` or `--no-config`. If `sbx` can't verify the read-only mount, it refuses to start the command. Keep the directory in place while the Workspace runs. Only this path is protected: `.git` and nested directories such as `/workspace/child/.sbx` remain writable. [Review the limits of read-only mounts](../explanations/host-access.md#files-and-credentials).

## Defaults and precedence

For `sbx` and `sbx shell`, the first applicable **Image** wins: **explicit Image → `.sbx/Containerfile` → workspace `default_image` → Mac `default_image` → builtin Ubuntu**. Use a builtin or global name for `default_image`. A workspace recipe builds automatically as needed. [Build global Images explicitly](../how-tos/build-an-image.md#share-an-image-between-projects). Choosing an Image explicitly doesn’t disable YAML settings.

Configured launches validate both files before applying overrides. Invalid settings block launch even when a flag or another file would replace them. If settings change during setup or confirmation, review both files and retry.
- `ssh`, `claude`, `codex`, `git`, and `network` inherit each omitted field. An empty mapping (`{}`) inherits everything. Explicit `false` overrides `true`, including for `trust_host_cas`. Keep [Git name and email](#git-identity) together.
- Each list of shares, skills, outbound rules, or ports replaces its inherited list. Use `[]` to clear it. At Workspace start, [port flags](#tcp-ports) override only their direction. [Process variables](#process-variables) merge by name instead.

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

If there’s no project recipe, `sbx` and `sbx -i` open Bash with `MODE=test` and `REGION=local`, without sharing `known_hosts`. `sbx codex` selects Codex without sharing instructions or skills.

- `sbx build` builds the workspace recipe. `sbx build IMAGE` builds the named builtin or global Image. Of the two YAML files, both commands validate only the Mac file. They ignore `default_image` and don’t mount share sources or import Process variables or Git identity. With `--no-config`, the explicit build skips Mac defaults too.
- **`--no-config` on launch skips configured network restrictions too.** It skips both YAML files, automatic workspace Image selection, additional and built-in host shares, SSH forwarding, Git defaults and host CA import. Explicit Image and port flags still apply. Without a name, `sbx` selects Ubuntu. Switching modes on a running Workspace requires a [confirmed restart](setting-lifetimes.md#review-changes-to-a-running-workspace). `/workspace` remains writable and [built-in network exclusions](#built-in-exclusions) still apply.
- Help, inventory and stopping don’t require valid launch defaults. `sbx ls ID` checks trust for configured Environments without importing Process variables. If trust changes or can’t be verified, look for [`stale-trust`](../how-tos/manage-disks.md#identify-the-workspace).

## Additional host paths

**Mac `share` entries grant access by default to every configured launch, including `-i` and `sbx shell`.** Share only data the guest may copy. With `writable: true`, guest edits and deletions affect your Mac directly. Back up the data and avoid concurrent writers.

Use a top-level list in either file. Every image uses it, regardless of the tool you run. The workspace list replaces the entire Mac list. Omit `share` to inherit it, or set `share: []` to clear only these extra mounts, not [SSH or tool shares](#ssh-and-tool-sharing).

```yaml
share:
  - ~/.claude/statusline.sh
  - source: ~/Research/papers
    target: /references
  - source: ~/Exports
    target: /mnt/output
    writable: true
```

- A string means `source` with read-only access. A mapping requires `source`; `writable` defaults to `false`. `target` defaults to the original `source` spelling, **not** a symbolic link's destination.
- `~/` starts at your Mac home for `source` and `/home/sandbox` for `target`. Absolute paths stay absolute, so a Mac path under `/Users` needs an explicit guest target. The first example mounts the script at `/home/sandbox/.claude/statusline.sh`. It doesn't enable Claude's `statusLine` setting or install dependencies. Sharing Claude settings alone doesn't mount the script.
- Use literal paths. Don't use relative paths, empty components, `.` or `..` components, trailing spaces or slashes, control characters, variables, globs, or the characters `: , = \ $ * ? [ ]`.

### Source and target checks

Each selected Mac source must exist and be a regular file or directory. Follow the [ownership, permission, and link rules](#ssh-and-tool-sharing) below. Writable sources must also be writable by you, use their canonical paths, and contain no symbolic links anywhere in the path or directory tree.

Keep sources and targets distinct. Don't repeat or nest them, including through aliases or across built-in shares. Keep sources separate from the workspace, `~/.sbx`, and shared project history. Files from the same Mac directory must use the same access mode. If a path overlaps a writable mount in another Workspace, wait for the conflicting Workspace to stop and retry. Two Workspaces can share the same additional directory.

Use a new path below `/mnt` or `/home/sandbox`, or exactly `/datasets` or `/references`. Avoid protected locations such as `~/.ssh`, tool credentials and managed settings, shell startup files, the image command, and runtime search paths. `sbx` checks for redirects and refuses to hide guest data. Even an entry removed in a later image layer can block the target. Allow time and temporary space for image archives.

### Project share approval

At each Workspace start, including restarts, review the requested files and directories alongside [project ports](#project-port-requests) in your Mac terminal. Check the resolved Mac source, file type, guest path, and access before answering `y`. Pressing Enter cancels. If approval is required, both standard input and standard error must be terminals.

A Mac entry covers a project request for the same verified file or directory at the same guest path with equal or greater access. A read-only Mac entry never authorizes writes. A different target requires approval even for the same file. Project approval lasts only until this Workspace stops. Joining requires a current Mac grant or approval for that same share from the start of this run. Choosing to continue with current settings doesn’t grant a new mount.

Even with a Mac grant, replacing a file, directory, or link in a share path requires [explicit approval](../how-tos/manage-disks.md#reapprove-a-replaced-file) on restart or the next run. For a running Workspace, [review share and network changes together](setting-lifetimes.md#review-changes-to-a-running-workspace).

## SSH and tool sharing

**Check where symbolic links point before launching, even without a config file.** For read-only shares, `sbx` follows links in the selected Mac path and mounts the target at the original guest path. For example, if `~/.ssh/known_hosts` links to a private file, every image can read that file by default. Review the entire target: read-only access doesn't prevent copying, execution, or disclosure.

SSH settings apply to all Images. Tool settings follow the executable name in the verified **Image command** rather than the Image name. A custom Image running `/opt/tools/claude` uses Claude settings. So does `sbx shell` in that Image, even though it starts Bash. Pi has no `pi` configuration key or automatic Pi-specific mounts. When present, `sbx` mounts the following sources read-only at matching paths under `/home/sandbox`:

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
- In-place edits on your Mac can reach running Processes. Changing the resolved source path or replacing a mounted file or directory can [require review between runs](../how-tos/manage-disks.md#reapprove-a-replaced-file).

**Symbolic links inside a read-only directory stay links.** When scanning the directory, `sbx` doesn't follow or rewrite links, copy their targets, or mount additional Mac paths. Apart from the `SKILL.md` check above, broken and looping links inside the directory don't block launch. Linux resolves links in the guest, where a target such as `/workspace` remains writable.

To disable the default mounts while keeping Git and host trust defaults:

```yaml
ssh: {known_hosts: false}
claude: {instructions: false, rules: false, agents: false, skills: []}
codex: {instructions: false, skills: []}
```

The following permissions are **off by default**:

- **SSH agent:** The guest can request signatures from any key the agent makes available. A Workspace has one forwarded socket when enabled. Images that use it must have the same numeric UID and GID for `sandbox`, or launch can fail. If the IDs differ, leave forwarding off at Workspace start or wait for the current Workspace to stop before launching the other Image. Changing the setting [doesn’t revoke access in a running Workspace](setting-lifetimes.md#review-changes-to-a-running-workspace).

  Setting `ssh: {forward_agent: true}` requires `SSH_AUTH_SOCK` to point to a live Unix socket you own outside the workspace, with no symbolic links in its path. Forwarding itself doesn't mount your private keys or your host `~/.ssh` directory. Disable `known_hosts` sharing if you want the guest to manage its own file.
- **Claude settings:** The guest can read credentials stored in the file, and hooks can run commands. Setting `claude: {settings: true}` mounts the entire `~/.claude/settings.json` file read-only. `sbx` doesn't separately import tool login files or Codex configuration.

## Claude project history

**Off by default.** Project history sharing gives the guest read-write access to the project’s entire history directory, not just one conversation. It can include tool results and memory. Edits and deletions immediately affect your Mac and survive shutdown. A Claude shell or isolated Claude Environment can use the same mounted history. Back up the directory and avoid concurrent writers before enabling `claude: {sessions: true}`.

For writable project history, `sbx` blocks launch if it finds symbolic links in the directory path (including `~/.claude`) or anywhere inside the shared directory. To use project history sharing, the resolved workspace path must be printable ASCII and at most 200 characters long. `sbx` replaces each non-alphanumeric character in that path with `-` to form the directory name under `~/.claude/projects/`, creates the directory if needed, and mounts it at `/home/sandbox/.claude/projects/-workspace`.

Because different paths can map to the same directory name, `sbx` blocks sharing if it finds conflicting workspace bindings or conflicting `cwd` values within the first 64 KiB of top-level `.jsonl` files. Missing metadata or a `cwd` of `/workspace` can't establish ownership, so don't rely on this check for isolation.

`claude.sessions` controls Claude Code transcript sharing only. It doesn’t keep a Process alive, reconnect a terminal, or resume a conversation automatically.

## Process variables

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

These values override matching image `ENV` entries for the new process, including when you join a running Workspace, while existing processes keep their values. Tools inside the guest can override them again, including through Claude's own `env` settings.

`sbx` sends the values in a private guest request and sets them in the new Process’s environment. It doesn’t put the values in command arguments or `sbx ls`. Processes with sufficient access can still read them, and variable names can appear in arguments and error messages. Guest programs can also print or save values, and `sbx` doesn't redact their output.

### Terminal colors

For a colored Ubuntu prompt and `ls` output, `sbx` defaults the guest’s `TERM` to `xterm-256color` when both standard input and output are terminals. This applies even with `--no-config`. When configuration is enabled, an explicit `TERM` in `env` takes precedence.

`sbx` skips this default if your Mac’s `TERM` is unset, empty, or `dumb`, or if you set `NO_COLOR` on your Mac or in `env`. Skipping the default doesn’t disable colors that guest programs already use.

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

When `sbx` injects Git defaults, it writes them to a temporary file in the guest’s writable `/tmp`. Other processes running as the same guest user can read it. Normal exit removes it. Passing `--no-config` skips these defaults without overriding Git settings from the Image or repository.

## TCP ports

**Ports in `~/.sbx/config.yaml` are authorized for every project that uses your config.** Prefer launch flags for one-off access. Each direction is independent of [outbound rules](#outbound-network-rules), even with `network.default: deny`.

- [`network.forward`](../../README.md#reach-a-development-server-from-your-mac) lets any local Mac client reach a listening guest service on the same port through Mac `127.0.0.1`. Any process in the Workspace can serve it.
- [`network.reverse`](../../README.md#reach-a-mac-service-from-the-guest) lets any guest process reach the same port on Mac `127.0.0.1` through `host.sbx`. Don't expose services that trust all local clients unless you intend to extend that trust to the guest.

Both lists default to `[]`. Use unquoted decimal integers from `1024` to `65535` without leading zeros. Duplicates count once. Address bindings, port remapping, and UDP aren't supported.

```yaml
network:
  forward: [3000, 5173]
  reverse: [8080]
```

At Workspace start, `sbx` chooses **one complete list per direction**: `--forward` (`-f`) or `--reverse` (`-r`) flags first, then the project list if present, then the Mac list. With the Mac settings above and no project file, `sbx -f 4000 -f 4001` forwards only `4000` and `4001` and retains reverse access to `8080`. When joining a running Workspace, [omitted directions inherit its settings](setting-lifetimes.md#running-workspace).

### Project port requests

**Review requests even if you track `.sbx/config.yaml` in Git.** Other contributors can change the file. Check the workspace, direction, ports, and any [additional shares](#project-share-approval) in the Mac terminal before granting access. At each Workspace start, including a restart, `sbx` asks you to approve any additional ports requested by the project. Ports you specify with flags or authorize in the same direction in your Mac config don't require this approval.

Answer `y` at `[y/N]` to grant the displayed access until the Workspace stops. Pressing Enter cancels. If approval is required, both standard input and standard error must be terminals. `sbx` doesn't remember approvals for future starts. For a running Workspace, [review the change](setting-lifetimes.md#review-a-network-change) instead.

For example, set these ports in the [workspace file](#configuration-file) on your Mac:

```yaml
network:
  forward: [5173]
  reverse: []
```

With the Mac defaults above, this project forwards only `5173` and disables reverse access without asking for additional access. Omitting `reverse` would keep `8080`. **`--no-config` ignores both files, including their outbound restrictions**, but still applies explicit flags.

## Outbound network rules

**These rules apply to the entire running Workspace, not image builds or [forward or reverse ports](#tcp-ports).** Automatic first-use builds also bypass them, and `--no-config` skips configured rules. If the gateway fails to start, `sbx` stops the launch rather than falling back to Apple Container's default network.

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

Changing the policy doesn't restrict a running Workspace. On your next launch, [review the change in a terminal](setting-lifetimes.md#review-a-network-change). Only a restart applies the new policy. Continuing keeps the old rules for every Environment.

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
- `sbx` records a fingerprint of eligible roots for a configured Environment with import enabled. A changed root set or trust setting can block another launch of that Image, even with `-i`. Check `sbx ls ID`, the Mac trust settings and both files. Let existing work finish and retry after shutdown.
- Imported roots supplement the Image’s trust store. `sbx` doesn’t reproduce macOS trust policy or remove other roots. Disabling import doesn’t erase certificates from running Environments, Images or build caches. See [how builds use host CAs](../how-tos/build-an-image.md#how-builds-use-host-cas).
