# Inspect Workspaces and manage disk caches

Use `sbx ls` and `sbx ps` on your Mac to find the terminals using a project. Use `sbx cache ls` to inspect the **regenerable disk caches**, not running jobs. Stopping a Workspace discards guest changes across all its Environments. Pruning a cache leaves running Workspaces alone. Neither action rolls back changes to writable Mac mounts.

Use the [current CLI and matching helpers](install.md). From the checkout, replace `sbx` with `uv run --locked sbx`. Select the project by ID or path rather than assuming the checkout is the current Workspace.

## Identify the Workspace

```sh
sbx ls
```

Find the project under `WORKSPACE`. Each row represents an active Workspace or one needing recovery. After normal cleanup the row disappears. `ENVIRONMENTS` and `PROCESSES` count Environments and foreground commands across the Workspace, not background jobs. `?` means unknown and `-` means not applicable. Narrow terminals can hide resource columns or stack the labels.

- `VERSION` shows the `sbx` version that started the run, not the Image version. `sbx ls` and `sbx ps` can warn on stderr even with quiet or JSON output. A version warning alone doesn’t change `STATE` or the exit status.
- `CPUS` and `MEMORY` show VM allocation, not usage. `UPTIME` measures time since VM start.
- `sbx ls --running` filters out other states, including runs needing recovery. `sbx ls -q` prints just Workspace IDs. Check the **unfiltered** list and exit status before assuming a run is gone.

Substitute the displayed Workspace `ID` below. `sbx` shows the first 12 lowercase hexadecimal digits after `sbx-p-` when unique. A collision, even with a previous run, requires the full ID. Don’t substitute the `sbx-r-…` VM ID used by Apple Container.

```sh
sbx ls ID
```

Check each Environment’s Image, source, mode (`shared` or `isolated`) and Process count. The port table shows forward and reverse grants, not whether a service is listening. `TRUST` is `host` for enabled host CA import (even with no eligible roots), `off` for disabled import or `bare` for `--no-config`.

| `NOTES` | What to check |
| --- | --- |
| `update` | A different [build](../explanations/image-generations.md) is recorded. A running Environment keeps its build. Finish your work and launch again after the Workspace stops. |
| `stale-trust` | The effective trust setting or roots changed, or `sbx` couldn’t verify them. Check the project path, both YAML files, `sbx-builder` and [host CA trust](../reference/configuration.md#host-ca-trust). |

### Find the terminals using a Workspace

Run `sbx ps` for all Workspaces or use the `ID` from `sbx ls`:

```sh
sbx ps ID
sbx ps ID --image ubuntu
```

`--image` matches the exact Image label. Omit it before stopping a Workspace. Each row represents a recorded foreground Process. `ID` selects the Workspace, `ENVIRONMENT` groups commands that share guest writes, and `COMMAND` shows the executable name, not its arguments.

- `PROCESS ID` identifies the `sbx` launch, not a Mac PID. `sbx ps -q` prints just Process IDs, abbreviated to 12 digits when unique in the listing.
- `TTY` identifies the Mac terminal, such as `ttys003` for `/dev/ttys003`. `-` means no terminal and `?` means unknown. Terminal names can be reused.
- `running` means `sbx` verified both the launcher and guest status. `lost` means the launcher is gone, **not** that guest work ended. `unknown` means activity is unconfirmed. [Check recovery](recover-a-workspace.md) before interrupting work.

Exit a command in its own terminal to end it normally. `sbx stop` takes a Workspace ID, not a Process or Environment ID.

### Read inventory in scripts

Use `--format json` instead of `--quiet` or parsing tables. Check the exit status before using results. A failed check can produce partial output or skip a busy Workspace. Diagnostics go to stderr.

- `sbx ls --format json` prints an array of summaries including full `id`, absolute `workspace`, `access`, `state`, `runtime_version`, `cpus`, `memory_bytes`, `environment_count`, `processes` and `uptime_seconds`. Unavailable measurements and counts are `null`.
- `sbx ls ID --format json` prints one summary with `environments` and `ports`. A filter that excludes the selected Workspace yields `null`.
- `sbx ps --format json` and `sbx ps ID --format json` print arrays with full Workspace `id`, `environment_id`, `process_id`, `image`, `trust`, `command`, `state`, `tty`, `workspace` and `uptime_seconds`.

## Decide what to do

Check `STATE` and diagnostics first. A normal exit of the last Process usually makes a manual stop unnecessary. `sbx stop` may start Apple Container services or install a missing kernel.

| What you see | Next action |
| --- | --- |
| `running` with active Processes | Exit them normally or [stop the active Workspace](#stop-an-active-workspace) to end them all. |
| `recovery` with `0` Processes | Check for unfinished cleanup. If any remaining jobs can end, [stop the idle Workspace](#stop-an-idle-workspace). |
| `stale`, `unresolved-…`, `recovery` with uncertain activity, or `?` under `PROCESSES` | [Check ownership and recovery](recover-a-workspace.md) before forcing a stop. |
| `unknown`, `missing`, a busy lock or invalid state | Read the diagnostic. Don’t guess a VM ID, substitute a disk or delete state. |

If cleanup is incomplete, keep `~/.sbx/state` and `~/.sbx/runtime` intact. A detached disk can still have cleanup pending. If you can’t verify ownership, seek operator assistance. Cache pruning isn’t a Workspace recovery tool.

## Stop an idle Workspace

**Any remaining guest jobs and unmounted files will be lost.** Without `--force`, active or uncertain Processes can block shutdown. Choose one target:

- `sbx stop` for the current directory.
- `sbx stop -w ~/Projects/example` for the specified project.
- `sbx stop ID` for the exact Workspace shown by `sbx ls`. Use the ID if the project directory was moved or replaced.

Run `sbx ls` again. After successful cleanup, expect the original ID to be absent. A new launch gets a new ID. If the monitor hasn’t finished shutting down, allow it to finish, recheck the list and retry `sbx stop ID` if the idle row remains.

## Stop an active Workspace

**A forced stop ends every Process and its descendants in all Environments. You lose unsaved work and guest-only files.** Save everyone’s work to trusted writable mounts first. If a launcher is lost or activity is uncertain, [check recovery](recover-a-workspace.md) first.

1. Run `sbx stop ID --force` in a Mac terminal with stdin and stderr attached.
2. Check the Workspace, Images, trust modes and total Process count. Answer `y` to stop the entire Workspace or press Enter to cancel.
3. Check the exit status and run `sbx ls` again. Expect the original ID to be gone. If the target changed or shutdown failed, check `sbx ps` before retrying.

## Stop all Workspaces

`sbx stop --all` (or `sbx stop -a`) checks all Workspaces before stopping them. If any initial check fails, it stops none. **Once shutdown begins, failure can leave some Workspaces stopped and others running.**

1. Run `sbx ls` and `sbx ps`. Exit live commands normally if possible. Some interrupted operations require [recovery by ID](recover-a-workspace.md).
2. **Only if everyone has saved their work**, run `sbx stop --all --force` (or `sbx stop -af`) in a Mac terminal. This can end unseen jobs and discard all guest writes across the listed Workspaces.
3. Review every ID, version, state, Process count and path. Answer `y` once for the entire selection or press Enter to cancel. A changed selection can invalidate confirmation.
4. Check the exit status and run `sbx ls` again. `sbx` doesn’t restart Workspaces it already stopped.

A launch also checks recorded runs in **other projects** against `sbx --version`. Before confirming shutdown of any listed runs, save everyone’s work and review the [settings for a fresh start](../reference/setting-lifetimes.md). Confirming ends work in those Workspaces even if your launch later fails. Press Enter to cancel. An unknown version or unverifiable state can block launch.

## Reapprove a replaced file

An editor can replace a file rather than edit it in place. `sbx` keeps source fingerprints for the same project directory between runs. That lets it ask about a replaced file, directory, link or forwarded SSH agent socket **even with a Mac grant**. The fingerprint isn’t a grant. Extra project shares and ports still need approval at each start.

1. Check the replacement on your Mac. The guest can copy shared data, change writable sources and request signatures from a forwarded agent. Decline or disable any grant you don’t trust.
2. Let the Workspace stop normally, or [review changes to the running Workspace](../reference/setting-lifetimes.md#review-changes-to-a-running-workspace). **Restarting discards all Environments.** Save everyone’s work and repeat any port flags you still need.
3. Check the Workspace, replacement sources, resolved paths, guest targets, access modes and extra project requests. Press Enter to cancel or answer `y` to accept the replacements and grant the displayed access for this run. Reverting a source can also require review.

## Inspect and prune prepared caches

Run `sbx cache ls` on your Mac. It doesn’t start Container or prepare a new disk. Each row describes a published [prepared disk](../explanations/image-generations.md#how-a-new-workspace-gets-its-images), not a runtime disk or failed preparation. Multiple rows can share a name. The builtin bundle has `-` for `NAME`.

- `ALLOCATED` counts blocks allocated to that disk file, including shared blocks. **Don’t add the rows**: APFS clones can share physical storage.
- `EXCLUSIVE` counts unshared space reported by the filesystem. Neither column predicts exactly how much free space pruning will return.
- `LAST USED` reflects recorded successful preparation, reuse or cloning, not guest activity or file access time. `?` means unavailable, not zero or unused.

**Pruning removes regenerable disk data. The next start may need to prepare it again.** It keeps Images, recipes, configuration, project files and runtime disks. It doesn’t stop running Workspaces or clear the builder’s own cache. Have Apple Container 1.8.0 running so `sbx` can check detachment. Choose one command:

| Command | Selection |
| --- | --- |
| `sbx cache prune` | Obsolete generations and verifiable failed preparations. Examples include superseded builds, changed storage requirements, a missing global or workspace recipe, or a removed or replaced project directory. Age alone doesn’t qualify a cache. |
| `sbx cache prune --all` | Also include current prepared caches. This doesn’t override verification or lock checks. |

If there are candidates, check the counts in a Mac terminal with stdin and stderr attached. Press Enter to cancel or `y` to remove them. `sbx` checks the selection again after confirmation. Run `sbx cache ls` to inspect what remains.

`sbx` can refuse a busy, changed or unverifiable selection. Wait for builds or preparation to finish and check again. Unidentified leftovers can remain, including incomplete staging data without an ownership record. Don’t delete files by hand or assume a failed prune removed nothing. If verification still fails, preserve the files and diagnostics for operator assistance.
