# Local configuration

Set Mac defaults in `~/.sbx/config.yaml` and project overrides in `.sbx/config.yaml` in the selected directory. Both files are optional and accept the same keys. The Host doesn't search parents or locate a Git root.

**Mac defaults aren't limits.** Before [trusting a project](../explanations/host-access.md#project-trust), review its settings, recipe and copied inputs. Trust covers future changes. The trust prompt can include specific defaults. The Host asks separately for other new permissions and saves approvals for the project. A setting can reuse a permission you granted earlier. See [when changes take effect](setting-lifetimes.md).

| Key | Configured launch default |
| --- | --- |
| [`default_image`](#defaults-and-precedence) | `ubuntu` if no flag or project recipe selects an Image. |
| [`share`](#additional-host-paths) | No additional Mac files or directories. |
| [`ssh`](#ssh-and-tool-sharing) | Request `~/.ssh/known_hosts` if present; no agent forwarding. |
| [`claude`](#ssh-and-tool-sharing) | Request available instructions, rules, agents and skills; no settings or [project history](#claude-project-history). |
| [`codex`](#ssh-and-tool-sharing) | Request available instructions and skills. |
| [`env`](#process-variables) | No configured Mac variable imports. Interactive commands can get a terminal default. |
| [`git.user`](#git-identity) | Use Mac global Git identity when available. |
| [`network`](#outbound-network-rules) | Allow outbound IPv4 TCP and UDP subject to [exclusions](#built-in-exclusions). No [forward or reverse ports](#tcp-ports). |
| [`trust_host_cas`](#host-ca-trust) | `true`: use eligible public Mac root certificates. |

## Configuration file

Use a regular file without symbolic or hard links. Write one UTF-8 YAML mapping, at most 64 KiB, with unique string keys. Use lowercase `true` and `false`, and quote ambiguous strings. Unknown fields, explicit nulls, tags, aliases and anchors are invalid. An empty file supplies no overrides. Combine the examples without repeating top-level keys.

- **Mac:** Use an absolute canonical `HOME`. You must own your home and `~/.sbx` without group or other write access. Keep `~/.sbx/config.yaml` private and owned by you (mode `0600`). Let `sbx` create its private directories under `~/.sbx` with mode `0700`. Don't edit state or locks to change permissions.
- **Project:** Launch creates `.sbx` if missing, not `config.yaml`. Keep it a real directory. Edit settings on your Mac. `/workspace/.sbx` is readable but mounted read-only even without configuration. **Keep credentials out.** Nested `.sbx` directories and `.git` are writable through the project mount.

## Defaults and precedence

Configured launches validate both files before applying overrides. An invalid file can block launch even if a flag would replace the setting. If inputs change during approval, review them again.

- `--image NAME` wins, then the selected project's `.sbx/Containerfile`, project `default_image`, Mac `default_image` and finally Ubuntu. Use a [builtin or published global name](../how-tos/build-an-image.md#share-an-image-between-projects). Explicit Image selection doesn't disable settings.
- Project scalars override Mac values, including explicit `false`. Nested settings inherit omitted fields. The `git.user` pair is an exception: if present, it must provide both fields.
- Lists of shares, skills, rules and ports replace the inherited list. Use `[]` to clear it. Port flags replace only their direction. `env` merges by name, except that `env: []` clears inherited configured entries.

For example, use these Mac defaults:

```yaml
default_image: codex
ssh: {known_hosts: false}
codex: {instructions: false, skills: [review]}
env: [MODE=debug, REGION=local]
```

Override them in one project:

```yaml
default_image: ubuntu
codex: {skills: []}
env: [MODE=test]
```

Without a project recipe, `sbx run` starts Bash with `MODE=test` and `REGION=local`, without sharing `known_hosts`. `sbx run --image codex` requests neither Codex instructions nor skills.

**Exceptions:** Restricted and `--no-config` launches skip both files, automatic project recipe selection, automatic Mac access and configured network limits. Both use the requested Image or Ubuntu. Unlike a restricted run, `--no-config` permits explicit port flags and does **not** bypass project trust. [Explicit builds](../how-tos/build-an-image.md#choose-a-parent) ignore project YAML, validate only Mac YAML unless bypassed, and never import launch variables, agent or shares.

## Additional host paths

**Read-only mounts still allow copying. Writable mounts can change or delete real Mac data.** Back up data and avoid sharing files that your Mac executes or uses for authentication. `share` applies across Images, including shells and isolated Containers. `share: []` doesn't disable the managed SSH and tool shares.

```yaml
share:
  - ~/notes.txt
  - source: ~/Research/papers
    target: /references
  - source: ~/Exports
    target: /mnt/output
    writable: true
```

A string means a read-only `source`. A mapping requires `source`; `writable` defaults to `false`. `target` defaults to the source spelling, not the resolved link destination. `~/` means your Mac home for a source and `/home/sandbox` for a target. Absolute paths stay absolute, so a Mac path under `/Users` needs an explicit guest target.

### Source and target checks

- Use literal, clean paths beginning with `/` or `~/`. Avoid empty components, `.` or `..`, trailing slashes or whitespace, nonprinting characters, variables, globs and `: , = \ $ * ? [ ]`.
- Use existing files or directories you own and can read. Directories must be searchable. Don't give group or others write access to sources, their contents or user-owned parent directories. No hard-linked files or special files. Directory trees are checked recursively.
- For **read-only** sources, the Host follows user-owned links in the selected path, even outside your home. Check the resolved target. Links *inside* a directory remain links and resolve in the guest. For **writable** sources, use canonical paths writable by you with no links in the path or tree.
- Keep sources distinct, including aliases and paths traversed through links. Don't repeat or nest sources or targets, including managed shares. Keep sources separate from the project, shared history and `~/.sbx`. Files with the same physical parent directory must use the same access mode.
- Use a new guest path under `/mnt` or `/home/sandbox`, or exactly `/datasets` or `/references`. Avoid existing Image files, symlink redirects, writable-by-others parents, managed settings, credentials, shell startup files, the Image command and search paths. See the [protected paths](../../cmd/host/config/share.go).

An individual file share exposes that file, **not its parent directory**. It supports reads and, if writable, in-place writes and truncation, not replacing the file by rename or changing its owner or permissions. Reads and writes use requests up to 128 KiB each, not a 128 KiB file-size limit. A move, replacement or unsafe permission change can interrupt access. In-place edits can be visible immediately.

### Project share approval

Check the resolved Mac source, guest path and access mode before approving. New routes, replacements, targets or added write access can need approval. A matching write grant covers reads, not the reverse. Approval can persist even if a later step fails. [Revoke trust](../explanations/host-access.md#revoke-trust) to clear saved permissions.

Active Workspaces reserve paths for the run. Overlap involving a writable path can block another Workspace. Two projects can explicitly share the same additional directory, even writable, so don't assume separate VMs isolate those edits. If a reservation conflicts, let the other Workspace finish and check paths before retrying.

## SSH and tool sharing

**Review the targets even if you haven't configured any shares.** SSH settings apply to all Images. Tool shares follow the basename of the verified Image command, not the Image name or the command you pass to `exec`. A custom Image starting `/opt/tools/claude` gets Claude settings even under `sbx shell`. Pi has no dedicated settings key.

These sources mount read-only at corresponding paths under `/home/sandbox`:

| Key | Mac source |
| --- | --- |
| `ssh.known_hosts` | `~/.ssh/known_hosts` |
| `claude.instructions` | `~/.claude/CLAUDE.md` |
| `claude.rules`, `claude.agents` | `~/.claude/rules/`, `~/.claude/agents/` |
| `claude.skills` | Individual skills under `~/.claude/skills/` |
| `codex.instructions` | `~/.codex/AGENTS.md` |
| `codex.skills` | Individual skills under `~/.agents/skills/` |

An omitted file or directory switch skips a missing default source. `true` requires it; `false` disables it. An unsafe source can block launch. To disable these defaults:

```yaml
ssh: {known_hosts: false}
claude: {instructions: false, rules: false, agents: false, skills: []}
codex: {instructions: false, skills: []}
```

For either `skills` list, omission discovers available skills, `[]` disables sharing, `[review, write-tests]` requires those named skills and `["*"]` requires at least one usable skill. List names once ignoring case. Use ASCII letters, digits, `_`, `.` and `-`; start with a letter, digit or `_`.

Each skill must resolve from a direct child of the skills directory to a directory with a readable `SKILL.md`. Select the child name, not its link target's name. The skill itself can link elsewhere, but links resolving `SKILL.md` must be relative and stay inside the skill at every step. Discovery skips missing markers and can skip broken or looping links; explicitly named skills must pass verification. Approval exposes the whole skill directory.

These permissions are **off by default**:

- `ssh.forward_agent`: Set to `true` only if guest commands may list identities and request signatures using keys available through your Mac agent. `SSH_AUTH_SOCK` must name your live Unix socket outside the project without symbolic links. Approval to look up the socket is separate from approval to use that socket. Forwarding doesn't copy private keys or mount `~/.ssh`.
- `claude.settings`: `true` shares the entire `~/.claude/settings.json` read-only. It can contain credentials and hooks that run commands. This doesn't automatically mount scripts referenced by those settings.

## Claude project history

**Off by default.** Enabling `claude.sessions` shares the project's whole history directory read-write, including any stored tool output. Back it up first. Changes persist on your Mac, including from isolated Claude shells. This doesn't resume a conversation or keep a Process alive.

The resolved project path must be printable ASCII, at most 200 characters. The Host replaces each non-alphanumeric character with `-` to form the directory name under `~/.claude/projects/`. After approval it can create the directory and mount it at `/home/sandbox/.claude/projects/-workspace`. The writable-source rules apply.

Different paths can map to the same name. A conflicting binding or conflicting `cwd` in a JSON record in the first 64 KiB of a top-level `.jsonl` file can block access. Missing metadata or `/workspace` doesn't prove ownership. Verify contents yourself.

## Process variables

Pass only values the guest may read, print or save. The guest doesn't inherit your entire Mac shell. Use a list of unique names per file:

```yaml
env:
  - 'MODE=debug=verbose'
  - LANG
  - PROMPT_PREFIX=
```

- `MODE=debug=verbose` sets `MODE` to `debug=verbose`. Only the first `=` separates the name and value. No shell expansion.
- `LANG` imports the exported value from this CLI invocation after merging settings and checking approval. An unset variable fails launch even if the Image defines it. An exported empty value is valid.
- `PROMPT_PREFIX=` sets an empty value. It doesn't unset the variable.

Configured values override Image defaults for the new Process. Existing Processes keep their values. Large commands, imports or mount sets can exceed the 1 MiB serialized message limit; leave room for metadata.

### Terminal colors

With terminal input and output, `sbx` can supply `TERM=xterm-256color` even without YAML. It skips that default if Mac `TERM` is absent, empty or `dumb`, `NO_COLOR` is set on the Mac or configured, or `env` specifies `TERM`. Applications may apply their own color settings.

### Variable names and reserved words

Use case-sensitive names matching `[A-Za-z_][A-Za-z0-9_]*` and UTF-8 values without NUL bytes. Don't use `HOME`, `PATH`, `SSH_AUTH_SOCK`, or any name beginning with `SBX_` or `BASH_`.

Reserved shell names: `_`, `BASH`, `BASHOPTS`, `BASHPID`, `DIRSTACK`, `ENV`, `EPOCHREALTIME`, `EPOCHSECONDS`, `EUID`, `FUNCNAME`, `GROUPS`, `HISTCMD`, `HISTFILESIZE`, `HISTSIZE`, `IFS`, `LINENO`, `OLDPWD`, `OPTIND`, `PIPESTATUS`, `PPID`, `PWD`, `RANDOM`, `SECONDS`, `SHELLOPTS`, `SHLVL`, `SRANDOM`, `UID`.

## Git identity

By default, `sbx` requests access to your Mac's global `user.name` and `user.email` without following includes. These are commit defaults, not credentials. Missing fields remain unspecified. If lookup fails, the Host logs a warning and skips Git defaults. To avoid that lookup, supply both nonblank values together:

```yaml
git:
  user:
    name: Example Developer
    email: dev@example.invalid
```

The Guest supplies a temporary system configuration for the Process that includes `/etc/gitconfig` before these defaults. Guest global and repository settings can override them. Other Processes in the Container can read the file. If the Image or `env` defines `GIT_CONFIG_SYSTEM`, `sbx` doesn't inject Git defaults.

## TCP ports

**Review every grant for the entire Workspace.** Both directions are independent of outbound policy, even under `default: deny`.

- [`network.forward`](../../README.md#reach-a-development-server-from-your-mac): Mac `127.0.0.1` to a listening guest service. Any local Mac client can connect.
- [`network.reverse`](../../README.md#reach-a-mac-service-from-the-guest): Guest `host.sbx` to Mac `127.0.0.1`. Any command in the Workspace can reach that service, including services that trust all local clients.

Use unquoted decimal integers from 1024 to 65535 without leading zeros. Duplicate ports count once. Both lists default to empty. No address selection, port remapping or UDP forwarding.

```yaml
network:
  forward: [3000, 5173]
  reverse: [8080]
```

### Project port requests

Each direction takes one complete list: matching launch flags, then project YAML, then Mac YAML. With the Mac settings above and no project file, `sbx shell -f 4000 -f 4001` requests forwarding on 4000 and 4001 plus reverse access on 8080. Even flags can require approval. A project override can clear a direction:

```yaml
network:
  forward: [5173]
  reverse: []
```

Without flags this requests only forward 5173. Omitting `reverse` would retain 8080. [Joining a running Workspace](setting-lifetimes.md#review-a-network-change) also checks existing port grants.

## Outbound network rules

These rules govern Workspace egress, **not builds**, even automatic ones. A project can override Mac policy. Review new effective allow grants: `allow` by default requests broad access subject to listed exceptions; `deny` by default requests individual allowed destinations. A changed set of exceptions can require approval even if it narrows access.

- `network.default`: `allow` or `deny` for unmatched destinations.
- `network.rules`: one `allow` or `deny` per distinct, exact IPv4 address. No domains, ranges, wildcards, ports or URL paths. `rules: []` clears exceptions without changing the inherited default.
- The JSON-encoded policy, including reverse ports but not forward listeners, must fit within 64 KiB in each file and after merging.

To allow gateway DNS and a single server, substitute its address for `10.20.30.40`:

```yaml
network:
  default: deny
  rules:
    - allow: '192.168.127.1'
    - allow: '10.20.30.40'
```

Gateway DNS uses `192.168.127.1:53` inside the virtual network, not Mac port 53. A successful lookup doesn't authorize connections to returned addresses. `host.sbx` maps to the gateway in the guest hosts file. Reverse access doesn't require gateway DNS. A gateway startup failure stops launch rather than switching to another network.

### Built-in exclusions

The gateway forwards IPv4 TCP and UDP, not IPv6 or fragmented packets. Configured rules can't override these limits:

- Loopback, link-local, multicast, `0.0.0.0/8`, `255.255.255.255` and `192.168.127.0/24` are excluded except gateway DNS and explicitly granted reverse TCP ports at `192.168.127.1`. UDP destination port 67 is reserved.
- Before forwarding external TCP SYN packets and UDP datagrams, the Host checks current Mac interface addresses. It also excludes network and broadcast addresses of directly connected IPv4 subnets with prefixes shorter than `/31`.

These checks aren't a guarantee that your Mac is unreachable. Other reachable private networks can be allowed. Don't assume a particular VPN or proxy will work.

## Host CA trust

**Only trust certificates you intend guest programs to use.** A certificate authority (CA) can authorize a TLS inspection proxy and its public certificate may identify your organization.

With `trust_host_cas: true`, the Host reads macOS user and administrator trust settings and selects public roots eligible for unrestricted TLS server trust. A restriction in either domain can exclude a root. It doesn't export private keys or the entire keychain. An unreadable trust configuration can block setup.

Eligible roots supplement the guest CA bundle at `/etc/ssl/certs/ca-certificates.crt` through a read-only mount, not a change to the packed Image. With no eligible roots there's no added bundle. Clients using their own trust stores may ignore it. [Builtin agent builds](../how-tos/build-an-image.md#how-builds-use-host-cas) have a separate download step.

Set `trust_host_cas: false` to skip import while keeping other settings. This doesn't remove Image certificates or change running Containers. A different root set can select a new Container without a new project trust decision.
