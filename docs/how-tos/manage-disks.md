# Inspect Workspaces and manage disk caches

Use `sbx ls` and `sbx ps` on the Mac to find work in progress. Use `sbx cache ls` to inspect reusable prepared filesystems. **Stopping ends work; removing a cache doesn't.** Neither rolls back changes to your project or other writable Mac mounts.

## Identify the Workspace

```sh
sbx ls
sbx ps
```

Match the `PROJECT` path in `sbx ls`. In a terminal, `~` stands for your home directory. If the columns don't fit, `sbx` stacks labeled fields for each row.

Each row shows the Workspace `ID`, `STATUS`, `PROCESSES`, `FORWARD` and `REVERSE` ports. Port lists describe permissions, not listening services. `-` means no ports shown. `PROCESSES` counts reported foreground commands, not pending launches or descendants. Zero isn't proof of inactivity.

Replace `ID` below with a full Workspace ID or a unique prefix of at least 12 lowercase hexadecimal digits. Terminal tables can shorten Workspace IDs. If a prefix is ambiguous, run `sbx ls --format json` and match the full ID to the project path. A new run of the same physical project can reuse the Workspace ID; always check current activity before stopping it.

### Find the commands using a Workspace

```sh
sbx ls ID
sbx ps ID
sbx ps ID --image ubuntu
```

`sbx ps` shows each Process `ID`, `WORKSPACE`, `IMAGE`, `ISOLATED`, `STATUS`, `STARTED` and `COMMAND`. The command is an executable label, not the argument list or a terminal name. Use the start time and command to check with the people running it. A workspace Image is labeled `current`. `--image` matches the label exactly; omit it before stopping a Workspace. Don't give a Process ID to `sbx stop`.

### Read inventory in scripts

Use `-q` or `--quiet` with `ls` or `ps` for just the full Workspace or Process IDs, respectively. `ls`, `ps` and `images` accept `--format table` (default) or `--format json`. JSON and redirected tables preserve full IDs and paths. JSON returns an array even for a single Workspace. Zero values, false flags and empty fields may be omitted. Check the exit status, diagnostics and any [image inventory warning](build-an-image.md#check-the-image-inventory). Don't rely on `sbx ls --running` for recovery: it hides every other status.

## Decide what to do

| Workspace `STATUS` | Next step |
| --- | --- |
| `starting` | Allow setup and any prompts to finish. A Process may not be listed yet. |
| `running` | Exit commands in their own terminals, or [confirm a forced stop](#stop-an-active-workspace) if necessary. |
| `stopping` | Wait for shutdown and check `sbx ls` again. |
| `recovery required` | The Host couldn't verify normal status or finish recovery. [Check ownership and cleanup](recover-a-workspace.md) before retrying. |

An inspection can finish verified cleanup after Host loss. `sbx ps` can fail if it can't verify Processes. Don't interpret an error or an incomplete inventory as an empty list.

## Stop an idle Workspace

Normally the last command triggers cleanup. `sbx stop` targets the current directory. Use `sbx stop -w ~/Projects/example` with your project path or `sbx stop ID` for a listed Workspace. Without `--force`, an active Host blocks the stop. A recovery attempt can remove verified temporary files after shutdown. Check `sbx ls` again; after cleanup the row disappears unless a new run has started.

## Stop an active Workspace

**A forced stop ends all commands and descendants, cancels pending launches and discards all unshared guest files.** Save everyone's work to trusted writable mounts first. Check `sbx ls ID` and `sbx ps ID` again.

1. Run `sbx stop ID --force` in a Mac terminal with standard input and stderr attached. Here `-f` means `--force`, not port forwarding.
2. Check the listed ID and path and whether the prompt describes a stop or recovery. Answer `y` to confirm the whole selection, or press Enter to cancel. `--force` doesn't bypass confirmation or ownership checks.
3. Check the result and run `sbx ls` again. A confirmed stop request isn't proof of completed cleanup. If the selection changed or the result is uncertain, [check recovery](recover-a-workspace.md).

## Stop all Workspaces

`sbx stop --all` (`-a`) selects all Workspaces. Active owners require `--force`. Only after everyone has saved work, run `sbx stop --all --force` and review every ID and path. One confirmation applies to the whole selection. A changed selection can invalidate it. **A failure once shutdown starts can leave some Workspaces stopped and others running.** Recheck `sbx ls` and `sbx ps`.

## Reapprove a replaced file

An editor can replace a file instead of updating it in place. The next launch can request access again even if the path looks unchanged. Check the resolved Mac source, guest target, mode and any link or agent socket replacement before answering `y`. [Saved permissions](../explanations/host-access.md#separate-access-decisions) can outlive the Workspace. A changed active reservation can also block a join. Let current commands finish and check the replacement before retrying.

## Budget disk space

Keep `~/.sbx` on APFS. Logical capacities, allocated blocks and physical space available for new writes are different measurements:

| Storage | What the size means |
| --- | --- |
| `sbx images` → `PACKED` | Manifest, configuration and referenced layer sizes. Other Images can reference the same blobs in `~/.sbx/images/store`. |
| `sbx images` → `UNPACKED` | Logical capacity of a matching prepared ext4 disk, not the sum of file sizes. Sizing accounts for data, inodes, metadata, journal and a reserve of at least 64 MiB or 5% of data, whichever is larger. |
| Workspace runtime disk | Temporary sparse writable disk shared by the Containers' separate writable layers. The default follows VM memory bounded to 4–16 GiB; the current 4 GiB runtime uses a 4 GiB disk. Read-only Image clones are separate. |
| Builder work disk | A fresh 8 GiB sparse disk for intermediate data. Its capacity isn't an up-front allocation or a persistent build cache. |

Leave room for staging, downloads, prepared disks and writes as they grow. The Host checks available space, but a successful check doesn't reserve future space. A guest filesystem can fill even with free Mac space. Neither increasing free space nor pruning a cache enlarges an active runtime disk.

## Inspect and prune prepared caches

Run `sbx cache ls`. Each row represents a prepared Image root under `~/.sbx/cache/prepared`, not a running VM or an unfinished preparation. For workspace Images, `NAME` shows the Workspace ID, which may be shortened in a terminal. Don't pass that ID to `sbx cache remove`.

- `ALLOCATED` includes shared blocks. Don't add rows to estimate physical usage.
- `EXCLUSIVE` estimates unshared bytes reported by APFS. Neither size predicts exactly how much deletion frees, especially with active clones.
- `LAST USED` records cache use, not guest activity. `?` means unknown.

**Removal permanently discards regenerable data.** It keeps packed Images, recipes, configuration, project files and running clones. The next use may [unpack the Image again](../explanations/image-generations.md#how-a-new-workspace-gets-its-images). Choose one action:

| Command | Selection |
| --- | --- |
| `sbx cache remove claude` | The prepared root for a builtin or global name. |
| `sbx cache remove .` | The current project's prepared root. Run from that project on the Mac. |
| `sbx cache prune` | Roots no longer selected by the packed index and verified abandoned preparations. Age or a recipe edit alone isn't enough. Also checks for interrupted build data. |
| `sbx cache prune --all` | Also removes current prepared roots, subject to the same safety checks. |

Review the targets in a Mac terminal. Press Enter to cancel or `y` to approve. Prune can request interrupted-build cleanup even without prepared entries. Check for a busy build lock or incomplete cleanup. Run `sbx cache ls` again. If targets change or remain busy, wait for operations to finish and recheck. Don't remove unverifiable files or locks by hand.
