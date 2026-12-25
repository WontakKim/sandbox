# Local configuration

Use `~/.sandbox/config.yaml` on the Mac to set defaults for **all projects**. There is no per-project configuration. The file is optional, but omitting it still enables some host access. Check [what the guest can access](../explanations/host-access.md) and [when changes take effect](setting-lifetimes.md) before changing a running project.

**Homebrew v0.1.2 ignores this file, including its network restrictions.** Use the [current checkout or a local Homebrew build](../how-tos/install.md) for these settings.

| Key | Default if omitted |
| --- | --- |
| [`default_image`](#defaults-and-precedence) | `ubuntu` |
| [`ssh`](#ssh-and-tool-sharing) | Share `known_hosts` when present. Don't forward the SSH agent. |
| [`claude`](#ssh-and-tool-sharing) | Share available instructions, rules, agents, and skills. Don't share settings or [project history](#claude-project-history). |
| [`codex`](#ssh-and-tool-sharing) | Share available instructions and skills. |
| [`env`](#session-variables) | Pass no additional session variables. |
| [`git.user`](#git-identity) | Read the Mac's global Git name and email when available. |
| [`network`](#outbound-network-rules) | Allow outbound IPv4 TCP and UDP subject to [built-in exclusions](#built-in-exclusions). |
| [`trust_host_cas`](#host-ca-trust) | `true`: use eligible macOS root certificates. |

## Configuration file

You must own `~/.sandbox` and its configuration file. Don't allow group or other write access to the directory. Save `config.yaml` as a private regular file without symbolic or hard links. Set its permissions with `chmod 600 ~/.sandbox/config.yaml`. Keep credentials out of the file.

Use UTF-8, at most 64 KiB, and one mapping with unique string keys. Use `true` and `false` for booleans. Quote ambiguous strings. Unknown keys, tags, anchors, and aliases are rejected. An empty file uses the defaults. Combine the examples below into one mapping without repeating a top-level key.

Keep `~/.sandbox/state` private (`0700`) and its files (`0600`), including `startup.lock`, in place between runs. Don't edit state to change a setting.

### Migrate from TOML

If `~/.sandbox/config.toml` exists, even alongside YAML, the checkout refuses to launch or build unless you use [`--no-config`](#defaults-and-precedence). That option also skips configured network restrictions.

Translate `default_image` into YAML and move the TOML file aside. Renaming it isn't enough. Remove `default_profile`, `-p`, `--profile`, and `--no-profile` from your setup. There is no `sbx profiles` command. Old profile directories aren't imported or deleted.

Review [host CA trust](#host-ca-trust) before launching. It uses eligible roots from the Mac, not the certificates from a named profile. [Check any legacy disks](../how-tos/manage-disks.md#replace-a-disk-safely) before upgrading.

## Defaults and precedence

```yaml
default_image: codex
trust_host_cas: true
```

With these settings, `sbx .` opens Codex on a persistent disk and `sbx -e .` opens Codex in a fresh VM. An explicit image wins: `sbx ubuntu .` opens Bash. For a [custom image](../how-tos/build-an-image.md), use its local name and build it before first use.

- Launch and build validate the file even when you name an image. `sbx build IMAGE` always builds the named image. It doesn't import session variables, Git identity, or home shares.
- **`--no-config` skips configured network restrictions too.** It bypasses both configuration files, home shares, Git defaults, and host CA import for one launch or build. A persistent launch uses a separate disk. The workspace remains writable and built-in network exclusions still apply.
- Help, inventory, and disk management don't require valid launch defaults. `sbx ls` can report `stale-trust` if it can't verify current trust settings.

## SSH and tool sharing

**Review the entire source before sharing it.** A read-only mount prevents writes through that mount, not copying, execution, or disclosure. These are live mounts, so in-place edits can reach an existing session.

SSH settings apply to all images. Tool settings follow the executable name in the verified command, not the image name. For example, a custom image that runs `/opt/tools/claude` uses Claude settings. The following sources mount read-only at the corresponding paths under `/home/sandbox` when present:

| Key | Source on the Mac |
| --- | --- |
| `ssh.known_hosts` | `~/.ssh/known_hosts` |
| `claude.instructions` | `~/.claude/CLAUDE.md` |
| `claude.rules`, `claude.agents` | `~/.claude/rules/`, `~/.claude/agents/` |
| `claude.skills` | Individual skills in `~/.claude/skills/` |
| `codex.instructions` | `~/.codex/AGENTS.md` |
| `codex.skills` | Individual skills in `~/.agents/skills/` |

For a file or directory switch, omitting it skips a missing default source. Explicit `true` requires the source. `false` disables it. For skills, `[]` disables sharing, `[review, write-tests]` requires both named skills, and `["*"]` requires at least one match. Each skill must be a direct child containing `SKILL.md`. Specify unique names ignoring case. Start with an ASCII letter, digit, or `_`, then use those characters, `.` or `-`.

Keep sources outside the workspace, readable, owned by you, and not writable by group or others. Links, special files, and unsafe parent directories can block launch. Replacing a source at the same path can [block reuse of a disk](../how-tos/manage-disks.md#replace-a-disk-safely).

To disable the default mounts while keeping Git and host trust defaults:

```yaml
ssh: {known_hosts: false}
claude: {instructions: false, rules: false, agents: false, skills: []}
codex: {instructions: false, skills: []}
```

The following permissions are **off by default**:

- **SSH agent:** The guest can request signatures from any key the agent makes available. `ssh: {forward_agent: true}` requires `SSH_AUTH_SOCK` to name a live Unix socket you own outside the workspace. `sbx` doesn't mount your private keys or the host `.ssh` directory. Disable `known_hosts` sharing to let the guest manage its own file.
- **Claude settings:** The guest can read credentials in the file, and hooks can run commands. `claude: {settings: true}` mounts the entire `~/.claude/settings.json` read-only. `sbx` doesn't separately import tool login files or Codex configuration.

## Claude project history

**Off by default.** The guest gets read-write access to the project's entire history directory, not one conversation. This can include tool results and memory. Guest edits and deletions affect the Mac and survive `-e` and `sbx rm`. Back up the directory and avoid concurrent writers before enabling `claude: {sessions: true}`.

The resolved workspace path must be printable ASCII and at most 200 characters. Replace each non-alphanumeric character with `-` to find the directory name under `~/.claude/projects/`. The launcher creates that directory if needed and mounts it at `/home/sandbox/.claude/projects/-workspace`.

Different paths can produce the same name. Conflicting workspace bindings or `cwd` values in the first 64 KiB of top-level `.jsonl` files block sharing. Missing metadata or `/workspace` can't establish ownership. Don't rely on this check for isolation.

Opening a session doesn't resume a conversation automatically. An offline check with Claude Code 2.1.352 reopened synthetic history by UUID with `--resume`. It didn't verify interactive selection or authenticated chat.

## Session variables

Only pass values the guest may read and use. There is no separate `secrets` key. The guest doesn't inherit your entire shell environment. Check [variable names and reserved words](#variable-names-and-reserved-words) before adding entries.

```yaml
env:
  - 'MODE=debug=verbose'
  - LANG
  - PROMPT_PREFIX=
```

| Entry | Effect |
| --- | --- |
| `MODE=debug=verbose` | Set `MODE` to `debug=verbose`. Only the first `=` separates the name and value. No shell expansion or trimming follows YAML decoding. |
| `LANG` | Import the exported Mac value, even if empty. If unset, launch fails before Container setup, even if the image defines it. |
| `PROMPT_PREFIX=` | Set an empty string rather than unsetting the variable. |

These values override matching image `ENV` entries for the new process, including when joining a running VM. Existing processes keep their values. Tools can override them again, including through Claude's own `env` settings.

Values travel in process environments, not `sbx` command arguments, diagnostics, inventory, or saved state. Processes with sufficient access can read them. Names can appear in arguments and errors. Guest programs can print or save values; their output isn't redacted.

### Variable names and reserved words

Use unique, case-sensitive names matching `[A-Za-z_][A-Za-z0-9_]*` and UTF-8 values without NUL. Don't use `HOME`, `PATH`, `SSH_AUTH_SOCK`, or names beginning with `SBX_` or `BASH_`.

Reserved shell names: `_`, `BASH`, `BASHOPTS`, `BASHPID`, `DIRSTACK`, `ENV`, `EPOCHREALTIME`, `EPOCHSECONDS`, `EUID`, `FUNCNAME`, `GROUPS`, `HISTCMD`, `HISTFILESIZE`, `HISTSIZE`, `IFS`, `LINENO`, `OLDPWD`, `OPTIND`, `PIPESTATUS`, `PPID`, `PWD`, `RANDOM`, `SECONDS`, `SHELLOPTS`, `SHLVL`, `SRANDOM`, `UID`.

## Git identity

By default, `sbx` reads only `user.name` and `user.email` from your Mac's global Git configuration, without following includes. These are commit defaults, not credentials. Missing fields stay unspecified. If Git is unavailable or the lookup fails, launch continues with a warning and no Git defaults.

To skip the lookup, supply both nonblank values:

```yaml
git:
  user:
    name: Example Developer
    email: dev@example.invalid
```

The guest reads these defaults after `/etc/gitconfig`. Guest global and repository settings take precedence, as do Git environment overrides. If the image or `env` sets `GIT_CONFIG_SYSTEM`, `sbx` doesn't inject Git defaults.

The per-session configuration uses writable guest `/tmp`, not the guest home. Processes sharing the guest user can read it. Normal exit removes it; forced shutdown can leave it on disk. `--no-config` skips these defaults without clearing existing Git settings.

## Outbound network rules

**These rules apply to sessions, not image builds or [published ports](../../README.md#reach-a-development-server-from-your-mac).** First-use builds also bypass them. `--no-config` skips the configured rules. A gateway failure doesn't switch the VM to Apple's default network.

`network.default` applies to unmatched destinations. It defaults to `allow`. `network.rules` defaults to an empty list. Each entry must specify `allow` or `deny` and one exact IPv4 address. Each address can appear only once. Domains, wildcards, ranges, ports, HTTP methods, and paths aren't supported. The JSON-encoded policy must fit in 64 KiB.

To allow only gateway DNS and one server, replace `10.20.30.40` with the server's address:

```yaml
network:
  default: deny
  rules:
    - allow: '192.168.127.1'
    - allow: '10.20.30.40'
```

The gateway's DNS resolver listens on `192.168.127.1:53`. With `default: deny`, allow `192.168.127.1` to use it. External DNS servers follow the same rules as other destinations. Allowing a lookup doesn't allow connections to the addresses it returns.

To block one server instead, use this alternative `network` mapping:

```yaml
network:
  rules:
    - deny: '10.20.30.40'
```

Changing the policy blocks new joins without interrupting active sessions. [Restart the VM](setting-lifetimes.md#running-vm) to apply the change.

### Built-in exclusions

The gateway forwards IPv4 TCP and UDP. It doesn't forward IPv6 or fragmented packets. Rules can't override the exclusions below, even with `default: allow`.

- The gateway blocks loopback, link-local, multicast, `0.0.0.0/8`, `255.255.255.255`, and its private `192.168.127.0/24` link except gateway DNS.
- Before forwarding a TCP packet with the SYN flag or a UDP datagram, the gateway checks the destination against the Mac's interface addresses. For directly connected IPv4 subnets with a prefix length below 31, it also checks the network and broadcast addresses. That extra check doesn't apply to `/31` or `/32`.

These checks happen before forwarding, not when opening a socket. The gateway doesn't repeat the interface check for TCP packets without SYN. This doesn't guarantee the Mac is unreachable. Other private networks can be reachable.

## Host CA trust

**Trust only certificates you intend the guest to use.** A certificate authority (CA) can authorize a TLS inspection proxy. Certificates are visible in the guest and may identify your organization.

By default, `sbx-builder` reads macOS user and administrator trust settings, even for a cached image. It exports only public roots eligible for unrestricted TLS server trust. A restriction in either domain can exclude a root. It doesn't export private keys, leaf certificates, or the entire keychain.

- Set `trust_host_cas: false` to skip import while keeping other defaults. `--no-config` skips the configuration files and automatic host imports for one launch or build.
- With no eligible roots, a new guest uses the ordinary image. When import is enabled, a missing helper or unreadable trust settings stop launch rather than silently disabling trust.
- The launcher records a fingerprint of eligible roots, not certificate contents, in disk metadata. It rechecks trust before running your command. A changed root set or trust setting can require [replacing the disk](../how-tos/manage-disks.md#replace-a-disk-safely).
- Import adds to the image's existing trust store. It doesn't reproduce macOS policy or remove other roots. Disabling import doesn't erase certificates from existing disks, images, or build caches. See [how builds use host CAs](../how-tos/build-an-image.md#how-builds-use-host-cas).
