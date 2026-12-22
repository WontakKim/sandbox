# sbx design: project sandboxes for coding agents

**Status: design proposal, not a description of the released CLI.** [The README](../README.md) documents the current program: `sbx DIRECTORY` always opens a disposable Ubuntu 24.04 Bash VM. The commands below describe the proposed interface. The change in persistence must be announced before rollout, not introduced silently.

## What should happen when I open the same folder twice?

**Decision A: automatically stop a persistent sandbox after its last confirmed interactive exit.** Keep its guest disk for the next visit. Do not leave a VM running just to preserve packages or a login. Do not stop a sibling's work when one terminal closes. A session is a terminal and a new guest process, not an agent conversation or a reattachment to another terminal. If the supervisor disappears or completion is uncertain, block reuse and enter explicit recovery instead of assuming the session ended.

```sh
# Three terminals, one checkout
sbx codex .       # A: start a Codex sandbox
sbx codex .       # B: another Codex process in that same sandbox
sbx claude .      # C: Claude Code in a separate sandbox
```

A and B share a guest home, credentials stored there, ports, processes, installed packages and temporary files. They have independent terminal I/O, process environments, working directories and exit codes. Exiting A leaves B running. Exiting B stops the Codex sandbox, not C. Reopening Codex starts a new process on the retained disk; it does not restore RAM, background jobs or the previous conversation automatically.

**All three still see the same host files, including `.git`.** A VM boundary does not prevent concurrent writes, branch changes, conflicting lockfiles or damage to the checkout. Use separate directories for independent edits. A read-only workspace prevents writes through that mount, not observation of other writers, network access or changes to the guest disk.

## Scope and proposed defaults

The target is a local terminal on Apple Silicon, macOS 26+, Apple Container, Linux ARM64, Python and uv. Keep the host wrapper small: argument arrays, inherited terminal, no shell evaluation, no resident host service, no database, no Docker runtime. Apple Container owns images, layers, kernels, VMs and filesystem snapshots. Use its default network, CPU, memory and progress UI.

The requested concepts are built-in **Ubuntu**, **Claude Code** and **Codex** images, user images, independent CA profiles, workspace reuse and multiple sessions. The following product choices are **proposals**: persistent by default for all three images, Ubuntu when no image is selected, first-use builds for missing built-ins only, explicit builds for user images, workspace read-only mode and a shell command. They are not prerequisites for agreeing on automatic stop. A compatibility alternative is to keep unconfigured `sbx .` disposable and opt into persistence explicitly.

### Interface

```text
sbx [IMAGE] [-p PROFILE | --profile PROFILE | --no-profile] [--ephemeral] [--read-only] DIRECTORY
sbx images
sbx profiles
sbx build IMAGE [-p PROFILE | --profile PROFILE | --no-profile]
sbx ls
sbx shell ID
sbx stop [--recover] ID
sbx rm ID
```

- One positional argument denotes a directory; two denote a logical image name and a directory. Accept options on either side of the image. Management verbs are reserved. Use `sbx ./ls` or `sbx -- ls` for a directory named `ls`. Reject invalid arity before invoking the runtime.
- Resolve CLI choices before `default_image` and `default_profile`, then fall back to `ubuntu` and no profile. `--no-profile` explicitly clears the configured default even for builds. A missing optional configuration file is not an error. Malformed settings or unknown selections never trigger a fallback run. Recovery and inventory by ID must not require valid launch defaults.
- `images` distinguishes packaged/user definitions from existing builds; `profiles` lists names without certificate contents. `ls` shows only managed IDs, image, profile, access mode, workspace, runtime state and tracked session count or `unknown`. Distinguish stopped, stale trust, available image updates and uncertain state.
- `shell`, `stop`, `stop --recover` and `rm` apply **only to managed persistent instances**. Resolve an exact generation-specific ID, not a prefix, current defaults or a display name. `shell ID` opens another tracked `/bin/bash` process, even for an agent image, with the recorded user, home, workspace, bind mode and profile. It uses the same admission checks as a launch.
- `stop ID` only stops a confirmed idle instance and keeps its disk. `stop --recover ID` handles uncertain sessions under the stricter recovery rules below. `rm ID` requires confirmed stopped state, no active or uncertain sessions or transitions, and interactive confirmation naming the exact disk to discard. Reject noninteractive confirmation. Never remove the workspace, other containers or shared images. No bulk operations.

### Local files

```text
src/sbx/images/{ubuntu,claude,codex}/Containerfile   # Packaged with the CLI
~/.sandbox/config.toml                              # Optional user defaults
~/.sandbox/images/<name>/Containerfile               # One build context per directory
~/.sandbox/profiles/<name>/certs/*.crt              # Explicit public trust anchors
~/.sandbox/state/                                   # Private coordination and ownership records
```

```toml
# Optional example; not the factory defaults
default_image = "codex"
default_profile = "company"
```

Use short lowercase ASCII names made of letters, digits and internal hyphens. Reserve management verbs, built-in image names and internal tag namespaces. Reject collisions rather than shadow a packaged image. Reject path traversal, symlink escapes and non-regular definitions. Never discover runnable configuration in the mounted project. Proposed compatibility policy: keep Python 3.10 support with conditional `tomli` below 3.11; use standard-library `tomllib` on 3.11+.

## Images and profiles

| Image | Base | New session command | Contract |
| --- | --- | --- | --- |
| `ubuntu` | `ubuntu:24.04` | `/bin/bash` | Non-root `sandbox` user, writable home, Bash, Git, curl, CA tools and a verified idle command |
| `claude` | `sbx/ubuntu:latest` | `claude` | Claude Code installed for Linux ARM64 |
| `codex` | `sbx/ubuntu:latest` | `codex` | Codex CLI installed for Linux ARM64 |

Pin agent releases and verify artifacts. Preserve the agents' normal approval behavior. Neither the image nor the launcher imports host tokens, Keychain entries, SSH agent sockets, dotfiles or login directories. Log in inside the guest. Guest-local authentication may survive a stop; it is shared by sessions in that sandbox and lost on deletion. Authentication, concurrent agent state and API access need end-to-end tests.

### Extend an image without copying the built-in definition

```dockerfile
# ~/.sandbox/images/codex-java/Containerfile
FROM sbx/codex:latest
USER root
RUN apt-get update && apt-get install -y --no-install-recommends openjdk-21-jdk \
    && rm -rf /var/lib/apt/lists/*
USER sandbox
```

`sbx build codex-java` builds the trusted local definition; `sbx codex-java .` selects the result. Standard `FROM` is the extension mechanism. No template engine, startup script framework or automatic general dependency graph. Use only the image directory as build context, never its parent, the entire configuration tree or the workspace. Keep private keys, credentials and tokens out of contexts and layers.

### Build and publication rules

- `build IMAGE --no-profile` builds or refreshes the ordinary image. With a selected profile, an explicit `build` prepares the ordinary image if missing, then builds a distinct derived image from the current ordinary build. Use `--no-profile` to refresh the base first after edits. Apply a default profile only to the final selection, never recursively to parents.
- For new instances, prepare missing built-ins and their built-in parents in order, then the selected built-in profile variant if needed. A user image or its exact profiled variant must have been built explicitly. Otherwise, show the exact build command; never build a user definition on launch. Other user-defined parents must already exist. An existing persistent disk restarts without rebuilding, subject to the admission checks below.
- Support a narrow v1 contract: one literal, single-stage `FROM` using a public base or `sbx/<name>:latest`. Reject indirect base selection, extra stages, external `COPY --from`, external build mounts, alternate frontends and unsupported source forms. Accept only known-safe forms for this contract, not a substring search. Use separate, private snapshots of allowed inputs; validate and build the same bytes. Definitions are trusted local software, not a format in which to run untrusted project code.
- A managed reference is not a public fallback. Require the owned local generation, its recorded digest and the ARM64 content, not just a matching tag. Refuse unrelated tag collisions. Use a proven local-only binding for managed parents through consumption, including profile derivation and launch. Never request `--pull` for them. A tag precheck or a post-build digest comparison alone does **not** prevent an unintended lookup. If a local-only binding cannot be demonstrated, disable the affected operation with a diagnostic; do not silently fetch, reinterpret the name or drop the profile. Public base downloads are a separate, intentional operation.
- Serialize managed builds and publication with one image-store lock in v1. Bind the resolved generation until consumption is complete, including creation of an ephemeral instance. Use a unique staging tag and verify the output, platform and startup metadata. Publish only after success. Record the previous binding, candidate and transition before mutation; recover interrupted publication before further use. Preserve the previous usable generation and existing disks. Never overwrite an unowned reference or prune global caches.
- `latest` is a convenient name, not a version. Record the actual platform image identity and effective session command on creation. Rebuild explicitly after editing inputs or updating a parent. New sandboxes use the selected build. Existing disks retain their original command and image; report available updates without automatic replacement. Before applying a new build to a persistent key, the user must intentionally retire the old instance.

Apple Container 1.8.0 resolved independently built local `FROM namespace/name:latest` and a host-only alias with `--no-cache` in two isolated scratch-based trials. Exported OCI layers contained the exact parent file bytes. This was not a networked package build. [Default resolution is local-first](https://github.com/apple/container/blob/762220b3d13518565d5388996175ecc41b05d2f7/Sources/ContainerBuild/BuildImageResolver.swift#L75-L93), [not local-only](https://github.com/apple/container/blob/762220b3d13518565d5388996175ecc41b05d2f7/Sources/Services/ContainerAPIService/Client/ClientImage.swift#L401-L425). `--no-cache` does not disable registry fallback. A missing managed parent must fail safely; verify this boundary before advertising a local-only guarantee.

### Profile means trust, not credentials

A named profile adds explicitly selected public CA certificates to a compatible image. It is independent of the agent and contains no shell hooks, API keys, generic environment forwarding, proxy policy or SSH settings. No profile means no added trust. Treat a new trust anchor as a security decision.

- Take a nonempty private snapshot of regular, nonsymlinked `.crt` files, one explicitly trusted public PEM CA certificate per file. Reject private keys, mixed input, malformed certificates and ambiguous names. Validate, fingerprint and build from the **same bytes**. Reject input churn during capture; recheck before admission. A later change affects future admissions, not a session already admitted.
- Derive from the bound ordinary base in a minimal context. Apply CA files as root, update the Ubuntu trust store, and restore the effective user and command. Require compatible tools. Never mount the profile directory into the guest. Separate derived references from the ordinary tag namespace: `build codex -p company` must never turn `sbx/codex:latest` into a profiled parent. No ordinary build or `--no-profile` selection may resolve through a profile-derived binding. No automatic registry publication.
- Use two comparisons. **Trust fingerprint:** profile identity plus ordered certificate names and contents, independent of the mutable base tag. **Derived image key:** bound base digest, platform, trust fingerprint and recipe version. An ordinary image update alone is not a profile change. An unprofiled selection means no added profile trust, not a guarantee that a user-built image contains no other CAs.
- Compare the current trust fingerprint with the recorded one on every admission, including `shell`. Reject changed, removed, empty or unreadable profiles. Identify the affected instance and require explicit recreation. Stop does not erase old trust: existing sessions, retained disks and cached images may still contain old CA material. Never silently disable a profile, mutate a running guest or delete its disk.
- This final layer does not establish trust during earlier build steps, nor guarantee that agent-specific TLS clients use the system trust store. A CA is not a fix for a failed DNS query or refused TCP connection.

## Workspace identity and isolation

A persistent key is **logical image name + profile name (or none) + canonical absolute workspace path + workspace access mode**. A matching key selects one sandbox, not necessarily a new image version. A different key selects a separate disk. Ephemeral calls always get unique IDs and never attach to or change the persistent instance. All writable mounts of the same directory still share changes.

Strictly resolve a single accessible directory. Bind only that directory at `/workspace`, also the working directory. Preserve delimiter-safe path handling. Never substitute a read-only guest root for a read-only bind. Files already inside the chosen directory, including secrets and writable build scripts, are exposed. A read-only guest must never join a writable instance.

Before creating or joining, reject **any overlap in either direction** between the workspace and the entire private `~/.sandbox` tree. This includes the root itself, ancestors such as the user's home, descendants (images, profiles and state), symlinks and filesystem-equivalent aliases. Check actual directory identity and ancestor relationships, not string prefixes. Protect the private root even before first use; reject unsafe root links. An unrelated sibling such as `~/.sandbox-examples` remains valid. Repeat the checks at admission including `shell`, not only during argument parsing.

A display name or shortened hash is not proof of ownership. Under a private state directory (directories `0700`, files `0600`), bind the full logical key, directory identity (including device and inode), runtime ID, image identity, mount, access mode and random instance token to a **never-reused generation-specific ID**. Cross-check actual runtime configuration and ownership labels against this record under the key lock. Use opaque labels rather than embedding raw paths or credentials. Refuse collisions, replacement directories and inconsistent metadata. A verified old instance may still be stopped or removed by exact ID using recorded metadata without the original workspace, profile or tag. Never claim or delete an unknown container based on its name. Trust the local account and Apple Container service; concurrent out-of-band changes by the same host user are outside the guarantee.

## Session lifecycle and concurrency

A persistent container has a primary process independent of the first terminal. Candidate Apple CLI mapping: `create` with an explicitly overridden idle entrypoint, `start`, then `exec -it` for **every** interactive process. Reconstruct the supported image command from its recorded argument vectors; do not assume `exec` applies image defaults. Validate the effective user, `HOME`, `PATH`, working directory, init behavior and terminal restoration. Use argument arrays throughout. Reject incompatible image contracts before leaving an idle VM behind.

| Event | Persistent behavior |
| --- | --- |
| First visit | Prepare runtime and image, create once, start, admit one session. |
| Revisit a stopped sandbox | Verify ownership and trust, restart the same disk, launch a new process. |
| Visit while running | Register another session and execute a new command, never attach to a sibling's TTY. |
| One session finishes | Release only its own record; keep the sandbox running if a sibling is active. |
| Last session finishes | Stop before releasing the lifecycle lock. Keep the guest disk and images. |
| State cannot be verified | Report recovery required. Do not guess that a sibling is gone or force-delete a persistent VM. |

### Admission and last exit

The host wrapper, the guest process and a requested runtime operation can all end at different times. No decision relies on a PID, a session count or a single runtime status observation alone.

1. **Lock order:** prepare the shared service and kernel under a separate startup lock and release it. When both locks are needed, take the managed image-store lock **before** the persistent key lock. A lookup under the key lock alone may discover a missing instance; release it before preparing an image, then reacquire in order and recheck. Build outside the key lock. Release the image lock once consumption is complete, not after the interactive session. Image requests resolve to a fixed generation; do not hold a build lock while waiting on terminal input.
2. **One admission boundary:** every command, including an ID-based command, resolves the stable key, locks it, then revalidates the exact instance token, ownership and allowed state. Keep lock files stable across generation changes. A stale request never follows a replacement. A competing creator must re-read and validate the winner. Recheck directory identity, access mode and profile fingerprint before admitting each process.
3. **Durable transitions:** before `create`, `start`, `stop` or `delete`, record the operation, key, generation, runtime ID and unique operation ID in private crash-safe state. Fail before issuing a mutation if the intent cannot be committed. Hold the key lock through a definitive result and persist the outcome. A crash, timeout or ambiguous result leaves an unresolved intent that **blocks new admissions and conflicting mutations** even after the lock is gone. Apply the same rule to publishing an image or releasing a binding with an outstanding consumer. Do not retry blindly.
4. **Session ownership:** under the key lock, durably reserve a generation-bound session before creation or startup, then start or verify the independent main process. Mark the pending `exec` before releasing the lock. One host caller holds a unique file-lock lease throughout its session. A pending launch counts as active. Probe other leases nonblockingly; never wait on another session while holding the key lock. Reconcile an interrupted admission before reuse. Roll back a confirmed failed launch only for its owner.
5. **Exit:** reap only the caller's client, restore its TTY even on error and reacquire the key lock. Retire a session only when the guest command is confirmed finished or confirmed never started. Another live or pending session prevents auto-stop. An uncertain session requires recovery. Otherwise record and complete `stop` before a new arrival can proceed. A concurrent arrival either registers first or restarts after stop. Keep a recoverable finalization record until the last-stop decision is committed; a crash between removing a record and issuing stop must not strand an apparently healthy idle instance.
6. **Failure reporting:** preserve each guest failure or signal exit code. Report cleanup errors separately and return nonzero if successful work is followed by failed cleanup. Never shut down the shared Apple service. The last-session rule counts managed interactive sessions, not background jobs or direct out-of-band `container exec` clients. Background jobs can die with auto-stop.

### Recovery, not forced reuse

- A lost lease, host `SIGKILL`, broken transport or unknown guest exit is not proof that the guest is idle. The next relevant operation reconciles state. `ls` exposes unresolved records, including incomplete creations, by ID. Preserve evidence on errors. No immediate orphan cleanup is promised after loss of the supervisor.
- `sbx stop --recover ID` is the explicit escape for an **owned persistent** sandbox with uncertain sessions. Under the same lock, verify the exact generation, refuse live leases or unreadable state, and require interactive confirmation that unobserved guest jobs may terminate. Resolve outstanding runtime operations first. If safe, stop the instance, verify completed stop, retire affected records and keep the disk. Do not attach, delete or silently rebuild. If a confirmation is collected outside the lock, repeat all checks under the lock before acting.
- A pending operation needs authoritative completion evidence or a verified barrier that prevents late effects. For example, a host client can die after requesting stop while the runtime still reports `running`. Do not admit a new session until that stop can no longer land on it. If the runtime cannot provide such a guarantee, keep the instance quarantined, display the unresolved operation and require supported operator intervention. Confirmation is not a fence. Never discard the record just to unblock execution.
- A fresh ephemeral run owns only its unique container. Bind the image through confirmed container creation, then release build coordination before interactive use. Verify a split `create --rm` and `start --attach --interactive` flow or an equivalent safe binding. Preserve targeted abnormal-exit cleanup. It never accepts a second session. Never reuse this force-delete path for a persistent session.

## Release checks and unresolved decisions

The current disposable implementation has been exercised with real TTYs, concurrent isolated guests, shared file changes, exits, signals and hangups. It does **not** establish that the persistent design works. Verify these cases before release:

| Area | Required observation |
| --- | --- |
| Installation | From the checkout, run `uv run sbx .` and perform a clean `uv tool install .`. Run the installed `sbx` from a separate test directory and verify the same packaged image definitions. Missing runtime gives installation guidance; stopped service and missing kernel are handled without replacing a usable kernel. |
| Build and upgrade | Race promotion against consumption: a build bound to X must not use Y. Test missing parents without unintended registry fallback, unowned tag collisions, interrupted publication, cache hits, child rebuilds and preserved old disks. |
| Sessions | Race concurrent first starts, two joins, failed admission and last exit versus new entry across independent host processes. One VM per key; independent TTY, Ctrl+C, Ctrl+D, signal and exit status; last exit stops, next start retains guest files. |
| Recovery | Kill a launcher or exec client, disconnect a TTY, reuse a PID and delay each create/start/stop/delete past wrapper death. No late mutation may reach a new session. Recover an orphan without losing its disk; refuse recovery with a live sibling, unresolved mutation or stale ID. |
| Management | With broken defaults and a missing profile, verified stop/removal still work. Reject ephemeral targets and active deletion. `shell` starts Bash, counts as a session and cannot bypass a profile check. |
| Isolation | Test private-root ancestors, exact match, descendants, aliases, valid siblings, metacharacters and path replacement. Verify distinct disks by image, profile and bind mode; read-only write/delete failures; no ambient credentials. `rm` never changes workspace files. |
| Trust | Build profiled and ordinary images in both orders. Verify issuer trust inside both clients, invalid input rejection, changed or removed CAs blocking admission and update-only notices on ordinary image changes. |
| Agent journeys | Build, authenticate independently, complete an API-backed task, persist guest-local login if supported, and confirm simultaneous use of each CLI's state is safe. |
| Networking | Test registry pulls, package downloads in build steps, guest DNS/TCP/TLS and each agent API separately. No network or security policy changes by the CLI. |

**Known blocker:** on one tested Mac, host DNS and TCP succeeded while plain Apple Container and the wrapper both failed guest DNS and direct TCP/443 before TLS. The rejecting component is unknown. Local image inheritance does not prove that package downloads or agent access work. A host proxy is a separate architecture and policy decision, not an implicit fallback.

**Go/no-go:** do not enable persistent mode without reliable ordinary guest-exit detection, independent TTYs, retained disks and a safe way to fence delayed mutations. Do not enable managed inheritance or derived profiles without stable, fail-closed local resolution. The disposable Bash path remains available as an explicit choice, never an implicit downgrade. Separate feasibility tests from product decisions: confirm the default persistence transition, optional `shell` and read-only scope, and Python dependency policy before freezing the interface.

**Reference:** [agent images](https://github.com/echthesia/container-sandbox/blob/f64f895367c9b91c9e9052d6897c3f78e022bc34/Sources/ContainerSandbox/Agent/AgentTemplate.swift#L29-L48) and [last-session stop](https://github.com/echthesia/container-sandbox/blob/f64f895367c9b91c9e9052d6897c3f78e022bc34/Sources/ContainerSandbox/Sandbox/SandboxManager.swift#L350-L384) in `container-sandbox` illustrate separate image and session lifetimes. They do not establish atomic admission or safe cleanup after client loss for this design.
