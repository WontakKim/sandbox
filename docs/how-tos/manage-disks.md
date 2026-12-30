# Inspect and manage sandbox disks

Use `sbx ls` on your Mac before stopping a VM, discarding guest files, or moving to a new image build. **One ID covers the entire Workspace.** Stopping its VM keeps every writable Snapshot. Removing its data disk permanently deletes them all, including installed tools and saved logins. Neither action rolls back changes to writable Mac mounts.

Use the [current CLI](install.md) on your Mac. From a source checkout, replace `sbx` with `uv run --locked sbx` and run commands from the trusted `sbx` checkout root.

## Identify the disk

```sh
sbx ls
```

Find your `WORKSPACE`. Each persistent Workspace has one row. `PROCESSES` counts foreground Processes across the VM, not background jobs. For example:

```text
ID            STATE    VERSION  CPUS MEMORY   DISK PROCESSES UPTIME WORKSPACE
0123456789ab  running  0.8.0       4   8GiB 1.5GiB         3    12m ~/Projects/example
```

`VERSION` shows the `sbx` version that started the recorded run, not the Image version. Joining the VM doesn’t change it. `-` means there’s no recorded run. `?` means the run’s version is unknown.

Compare `VERSION` with `sbx --version` on your Mac. For a different or unknown version, `sbx ls` and `sbx ps` warn on stderr for each affected Workspace in the results, even with `-q` or JSON output. The warning alone doesn’t change `STATE` or the exit status.

`CPUS` and `MEMORY` show the running VM’s allocation, not current usage. `DISK` shows space allocated on the Mac for the persistent disk file, not its virtual capacity or free space inside the guest. `UPTIME` measures time since the VM started. `-` means not applicable and `?` means unknown. Narrow terminals hide resource columns before switching to stacked labels.

Use `sbx ls --running` or `sbx ls --stopped` to select one state. Neither includes uncertain or interrupted states. Add `-q` or `--quiet` to print only IDs, one per Workspace. Check the exit status even if you see no rows.

Substitute the displayed `ID` for `ID` below. `sbx` shows the first 12 lowercase hexadecimal digits after `sbx-p-` when unique. If another disk shares those digits, even a removed disk, `sbx` displays and requires the full ID. Apple Container uses a different `sbx-r-…` VM ID on each boot. Manage persistent runs and disks only through `sbx`.

```sh
sbx ls ID
```

This checks only the selected Workspace. Unlike the summary list, it checks slot trust and image updates. If update metadata is invalid, `sbx` reports the error and exits nonzero but still displays the slots it can verify. Below the labeled summary, each row describes a retained [Image and configuration mode](../explanations/workspace-lifecycle.md#disk-selection), also called a slot:

```text
IMAGE  TRUST PROCESSES NOTES
ubuntu host          2 -
codex  host          1 update
ubuntu bare          0 -
```

The `bare` slot has no active Process. An ordinary stop would refuse because the other slots have three Processes. A confirmed forced stop would end all three. See [replacement guidance](#replace-a-disk-safely) for `NOTES`.

| `TRUST` | Meaning for that slot |
| --- | --- |
| `host` | Configured, with host CA import enabled, even if no Mac roots qualify. |
| `off` | Configured, with `trust_host_cas: false`. |
| `bare` | Created with `--no-config`. |

### Find the terminals using a Workspace

On your Mac, run `sbx ps` for all persistent Workspaces or use the `ID` from `sbx ls` to check just one:

```sh
sbx ps ID
sbx ps ID --image ubuntu
```

Each row represents one recorded foreground Process, not its background jobs. `--image IMAGE` matches the exact Image name. Omit the filter before stopping a VM: a stop affects every Image.

```text
ID            IMAGE   TRUST  STATE    PROCESS ID    TTY      WORKSPACE
0123456789ab  ubuntu  host   running  21b47215a30e  ttys003  ~/Projects/example
0123456789ab  ubuntu  host   running  a049034935bc  ttys005  ~/Projects/example
0123456789ab  codex   host   running  9d219478c225  ttys006  ~/Projects/example
```

- `ID` selects the Workspace. `PROCESS ID` identifies the `sbx` launch, not a Mac PID. Tables and `-q` (`--quiet`) use the first 12 hexadecimal digits when unique in the listing and the full Process ID otherwise. Quiet output prints only Process IDs, one per line.
- `TTY` is the Mac terminal name, such as `ttys003` for `/dev/ttys003`. `-` means no terminal and `?` means the name is unknown. Terminal names can be reused.
- `running` means the guest reported a running Process and `sbx` verified a live launcher. `lost` means the launcher is gone, **not** that guest work has ended. `unknown` means `sbx` can’t confirm activity. [Check recovery](recover-a-workspace.md) before interrupting work.

Exit a command in its own terminal to end it normally. `sbx stop` takes a Workspace ID, not a Process ID.

### Read inventory in scripts

`--format table` is the default even when redirected. `NO_COLOR=1` disables color styling without turning off terminal tables or live progress. For structured data, use `--format json` instead of `--quiet`:

- `sbx ls --format json` prints an array of Workspace summaries. Each includes `id` (full disk ID), `workspace` (absolute path), `access` (`rw`), `state`, `runtime_version`, `cpus`, `memory_bytes`, `disk_bytes`, `processes` and `uptime_seconds`. `runtime_version` is a string or `null` if there’s no recorded run or its version is unknown. Unavailable measurements and counts are `null`.
- `sbx ls ID --format json` prints a single summary with a `slots` array. Each slot has `image`, `trust`, `processes` and `notes` (an array of `update` or `stale-trust` notices). If a filter excludes the selected Workspace, the result is `null`.
- `sbx ps --format json` and `sbx ps ID --format json` both print an array. Each row contains `id` (full disk ID), `image`, `trust`, `state`, `process_id` (full Process ID), `tty` (`null` for no terminal, `?` if unknown) and `workspace` (absolute path).

Check the exit status before using results. A failed check can leave partial output. A busy Workspace can be missing even when other rows appear. Diagnostics go to stderr.

## Decide what to do

Check diagnostics and `STATE` before counting Processes. `sbx stop` and `sbx rm` may start Apple Container services or install a missing kernel. They don’t require valid launch defaults, the original project directory, or an available image tag.

| What you see | Next action |
| --- | --- |
| `stale` | The recorded VM is stopped or absent. [Check recovery](recover-a-workspace.md) before using `sbx stop -f ID`. |
| `unknown` or `missing` | `sbx` couldn’t verify the state or couldn’t find the disk file, respectively. Read the diagnostic. Never substitute a disk or guess a VM ID. |
| `unresolved-provision` | Disk creation is uncertain. Preserve `~/.sbx/state` and seek operator assistance. |
| `unresolved-remove` | Disk removal was interrupted. Only if you still intend to delete **all slots**, repeat `sbx rm ID` and confirm the ID shown in the prompt. |
| Other `unresolved-…` states | A VM or guest operation is unconfirmed. [Check whether recovery is possible](recover-a-workspace.md#1-identify-the-disk). |
| `?` under `PROCESSES` | Don’t assume the VM is idle. [Check Process ownership and recovery](recover-a-workspace.md). |
| `running` with at least one Process | Exit the commands normally, or [stop the active VM](#stop-an-active-vm) to end all of them. |
| `running` with `0` | [Stop the idle VM](#stop-an-idle-vm) if any remaining work can safely end. |
| `stopped` with `0` and no diagnostics | [Reopen a retained slot](#reopen-a-retained-disk) or [remove the entire disk](#remove-a-stopped-disk). |

If `sbx ls` reports **monitor cleanup incomplete**, the VM is stopped but the last run’s monitor may still be shutting down. `sbx ls` exits nonzero without waiting or changing the run. Check that the Workspace hasn’t reopened, then retry `sbx stop ID`. If the warning persists, preserve the state and seek operator assistance.

If `sbx ls` reports a busy lock or invalid state, it can skip a record and exit nonzero even if it lists other disks. Missing output doesn’t mean a disk is gone. If a check stalls, ownership is uncertain, or you can’t account for a disk, preserve `~/.sbx/state` in place and seek operator assistance. Don’t edit records, delete locks, or force removal.

## Stop an idle VM

**Stopping the VM ends any remaining jobs inside it.** A normal stop requires no active or uncertain Processes across all Images. If a Process blocks `sbx stop`, exit live commands normally or follow the [recovery procedure](recover-a-workspace.md).

1. On your Mac, run `sbx stop ID`. If the VM is already stopped, the command rechecks cleanup without starting the VM.
2. Run `sbx ls`. Expect the row for that ID to show `stopped` and `0` unless someone already reopened it.

Both normal and forced stops verify that the VM is gone, the disk is detached and the network is released. They then wait up to five seconds for that run’s monitor locks and socket to clear. This limit applies only to the monitor check. If it times out, the command exits nonzero and keeps the disk. [Check the diagnostic](#decide-what-to-do) before retrying.

## Stop an active VM

**A forced stop ends every Process and its descendants across all Containers. You can lose unsaved work.** `sbx` keeps the disk. Changes already written to your Mac remain in place.

Use `-f` or `--force` before or after the ID. If the run was interrupted or the Process count is uncertain, [check recovery](recover-a-workspace.md) first.

1. **On your Mac**, run the following command with both stdin and stderr attached to a terminal:

   ```sh
   sbx stop ID --force
   ```

2. Check the Workspace, all Images and trust modes, and the **total** active Process count. Answer `y` to stop the whole VM or press Enter to cancel.
3. Run `sbx ls` again. Expect `stopped` and `0` for that ID unless another launcher has already restarted the VM.

If the VM or Process list changes during confirmation, check `sbx ls` before retrying. If `sbx` can’t verify every Process, let live commands finish normally. Don’t delete state files to bypass the check.

## Resolve a runtime version mismatch

Before starting or joining a persistent VM, `sbx` checks recorded runs across **all** your persistent Workspaces. The version must match `sbx --version` exactly, even after a patch update or downgrade. Disposable launches (`-e`) skip this check.

1. **Save everyone’s work first.** Review the installed version and each listed Workspace. Stopping a running VM ends all Processes and background jobs. Clearing a stale run can’t recover lost work. Both actions keep the disks.

   If the list includes the VM you’re trying to join, review your [current launch settings](../reference/setting-lifetimes.md) before confirming. After stopping that VM, `sbx` starts a new one with those settings. This can change guest access to Mac files and the network **without a separate restart prompt**. You still need to approve any required grants.

2. Press Enter to cancel. Or, with stdin and stderr attached to a terminal, answer `y` to stop or clear only the listed mismatched runs and continue your original launch.
3. If the launch fails, run `sbx ls` and `sbx ps` again. Some VMs may already have stopped. A changed selection, incomplete cleanup, unknown version (`?`) or unverifiable state can block launch. Without a terminal, `sbx` won’t confirm shutdown for you.
4. Exit commands normally where possible. Use `sbx stop ID` for an idle VM or to recheck cleanup. If a run is stale or uncertain, [check recovery](recover-a-workspace.md) before forcing a stop. Don’t edit the records to supply a version.

## Stop all persistent Workspaces

`sbx` first checks every persistent Workspace, including cleanup for stopped VMs. If any initial check fails, it stops none. **Once shutdown starts, a failure can leave some VMs stopped and others running, with or without `--force`.** Both modes keep the guest disks and exclude disposable VMs.

Use `sbx stop -a` or `sbx stop --all` instead of specifying an ID. Without `--force`, any active or uncertain Process blocks the initial checks. If there’s nothing to stop, the command succeeds without a prompt.

1. Run `sbx ls` and `sbx ps` on your Mac. Exit live commands normally and retry `sbx stop -a` if you can. If a launcher is lost or a run is stale, [check recovery](recover-a-workspace.md) first. Some interrupted operations require recovery by ID.
2. **Only if everyone has saved their work**, run `sbx stop -af` (`sbx stop --all --force`) with stdin and stderr attached to a terminal. Stopping a VM ends all Processes and their descendants, including unseen jobs. Clearing a stale run can’t recover unsaved work.
3. Review every ID, runtime version, state, recorded Process count and Workspace. Answer `y` once for the entire list or press Enter to cancel. A changed selection or Process can invalidate confirmation.
4. Check the exit status and run `sbx ls` again. `sbx` reports failures and exits nonzero without restarting VMs it already stopped. Check `sbx ps` before retrying.

## Reopen a retained disk

To reopen a slot, keep the original Workspace, [image generation](../explanations/image-generations.md), configuration mode and host trust. Review the next VM’s [shares and network settings](../reference/setting-lifetimes.md). You can change them without replacing the disk.

Before reopening or confirming a restart, [check the VM init image](install.md#check-the-vm-init-image). Apple Container needs the configured `vminit` image cached locally for `linux/arm64`, even when the disk already exists.

Run `sbx ls ID`. Use the `IMAGE` from the desired row and the full original project path for `DIRECTORY`, quoting paths with spaces. Don’t copy a truncated or escaped `WORKSPACE` display directly. Naming the Image explicitly avoids selecting a different slot if `default_image` has changed.

- For a `host` or `off` row, review [both configuration files](../reference/configuration.md#defaults-and-precedence) before launching on your Mac. The workspace can override host access without separate approval:

  ```sh
  sbx IMAGE -w DIRECTORY
  ```

- For a `bare` row, **`--no-config` also skips configured network restrictions**. If that’s appropriate, launch on your Mac:

  ```sh
  sbx --no-config IMAGE -w DIRECTORY
  ```

While the command stays open, run `sbx ls ID` in a **different Mac terminal**. Confirm the original `ID` shows `running` and the selected row has a positive Process count.

## Reapprove a replaced file

An editor may replace a file rather than edit it in place. The same review applies to changed directories, links, built-in share sources, and the forwarded SSH agent.

1. Check the replacement on your Mac. The guest can copy shared data, change writable sources, and request signatures from a forwarded agent. If you don’t trust the replacement, decline or disable that grant.
2. To avoid interrupting others, wait for all Processes to end and [reopen the stopped disk](#reopen-a-retained-disk). To apply the replacement while the VM is running, save everyone’s work first. **Restarting ends all Processes and their descendants, even if the new launch fails.** Repeat any port flags you still need and [review the changes](../reference/setting-lifetimes.md#review-changes-to-a-running-vm). Choose **Restart sandbox and apply changes** to see the confirmation prompt.
3. In your Mac terminal, check the disk ID, replacement sources, resolved paths, guest targets, and access modes. The same prompt covers any extra project shares and ports. Press Enter to cancel or answer `y` to accept the replacements for this disk and grant project access for this VM run. If verification fails, check `sbx ls` and [resolve any uncertainty](recover-a-workspace.md) before retrying.

## Remove a stopped disk

**Back up every Snapshot you need, across all Images and both modes.** If a missing share blocks launch, [recover the files first](#export-a-stopped-guest-filesystem). `sbx rm` permanently deletes the entire disk, not your Mac project directory or local images. There’s no single-slot removal command.

Removal requires a verified, detached disk without active or uncertain Processes. `sbx rm` checks monitor cleanup before and after confirmation. Use a Mac terminal for stdin and stderr so you can inspect the preview.

1. Run `sbx rm ID`.
2. Check the Workspace, all Images and trust modes, and the state in the preview. To delete this disk and all its Snapshots, type the **exact ID shown in the prompt**. A unique short ID requires that short ID; a full ID requires the full ID.
3. Run `sbx ls`. Check that it succeeds and the removed ID is gone.

## Replace a disk safely

Rebuilding an Image doesn’t upgrade an existing Snapshot. Stopping a VM releases its grants, but doesn’t change certificates or remove data the guest already copied.

| Notice or launch error | What to check first |
| --- | --- |
| `update` | Keep the [recorded build](../explanations/image-generations.md) or test the newer build in a disposable VM with `-e`. |
| `stale-trust` | Check that the Workspace still exists and hasn’t been replaced. Review both config files, `sbx-builder`, and [host CA trust](../reference/configuration.md#host-ca-trust). The effective trust setting or roots changed, or `sbx ls` couldn’t verify them. |
| `stale shares` | Check [additional paths and access modes](../reference/configuration.md#additional-host-paths), [built-in shares](../reference/configuration.md#ssh-and-tool-sharing), symbolic links, permissions, and the SSH agent. [Review changes in a terminal](../reference/setting-lifetimes.md#review-changes-to-a-running-vm) or wait for the VM to stop. |
| Cannot verify share approval | Check your current Mac grants. A project can’t join on the strength of a removed grant. Review the request before restarting or reopening. |
| Cannot verify the VM or mounts | Check Apple Container 1.8.0 and the sandbox settings. Unexpected mounts, occupied guest targets or missing read-only protection can block launch. Preserve the disk if ownership cannot be verified. |
| Network policy changed | Keep the disk. [Review the change in a terminal](../reference/setting-lifetimes.md#review-a-network-change) or wait for all Processes to finish. Restarting ends them all. |

`update` and `stale-trust` appear per slot under `NOTES` in `sbx ls ID`. Share and network policy errors appear at launch.

1. **Resolve configuration or permission issues first.** If your original settings and share sources are still appropriate, restore them. [Check the disk state](#decide-what-to-do) before retrying.

2. **Test the replacement before deleting the old disk.** A disposable VM still mounts your Workspace read-write. Use a separate project copy as `TEST_DIRECTORY` for independent edits, and quote paths with spaces. For a custom Image, [build it](build-an-image.md) first; pass `--no-config` to `sbx build` for a `bare` slot.

   - For a configured (`host` or `off`) slot, test on your Mac:

     ```sh
     sbx -e IMAGE -w TEST_DIRECTORY
     ```

   - For a `bare` slot, **`--no-config` also skips configured network restrictions**. If that’s appropriate, test on your Mac:

     ```sh
     sbx --no-config -e IMAGE -w TEST_DIRECTORY
     ```

3. **Confirm the replacement works and back up guest files from every slot.** If the test fails or you can’t retrieve important data, keep the disk. Otherwise, stop the old VM if still running and [remove the stopped disk](#remove-a-stopped-disk) by ID.

4. **Create the new persistent disk.** On your Mac, launch the intended Image and original project path without `-e`, adding `--no-config` only for a `bare` slot. While that command stays open, run `sbx ls` in a **different Mac terminal** to confirm the new disk ID.

## Export a stopped guest filesystem

The private ext4 file at `~/.sbx/state/FULL_ID.ext4` holds the Workspace’s Snapshots. It isn’t one guest root filesystem. `container export` cannot retrieve a Snapshot by disk ID. Never attach the disk to another VM or expose `~/.sbx` to a guest.

1. Check `sbx ls` on your Mac. If the Workspace is `stopped` with `0` Processes, remove missing or conflicting shares from the effective configuration. Keep the original Image, Workspace, trust, and mode.
2. [Reopen each needed slot](#reopen-a-retained-disk) and copy only the files you need to a trusted writable mount. Keep credentials and untrusted guest files private. Verify the copies before considering removal.
3. If you cannot reopen safely, preserve the entire private state directory. Seek operator assistance for offline recovery from a protected copy of the detached disk. Do not edit records, move the original disk, or delete it.

## Check a disposable guest

`sbx ls` tracks persistent disks only. If an ephemeral (`-e`) launch exits without confirmed cleanup, list all containers on your Mac:

```sh
container list --all
```

Verify ownership and the exact disposable container ID before removing anything. Never use `container` commands directly to manage persistent runs or disks.
