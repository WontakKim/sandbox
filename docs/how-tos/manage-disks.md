# Inspect and manage sandbox disks

Use `sbx ls` on your Mac before stopping a VM, discarding guest files, or moving to a new image build. **One ID covers the entire Workspace.** Stopping its VM keeps every writable Snapshot. Removing its data disk permanently deletes them all, including installed tools and saved logins. Neither action rolls back changes to writable Mac mounts.

Use the [current CLI](install.md) on your Mac. From a source checkout, replace `sbx` with `uv run --locked sbx` and run commands from the trusted `sbx` checkout root.

## Identify the disk

```sh
sbx ls
```

Find your `WORKSPACE` and check **every row with the same `ID`**. Each row represents a recorded [Image and configuration mode](../explanations/workspace-lifecycle.md#disk-selection), also called a slot. `STATE` describes the whole VM or disk operation. `PROCESSES` counts foreground Processes for **that slot only**, not background jobs. For example:

```text
ID            IMAGE   TRUST  STATE    PROCESSES  WORKSPACE
0123456789ab  ubuntu  host   running          2  ~/Projects/example
0123456789ab  codex   host   running          1  ~/Projects/example
0123456789ab  ubuntu  bare   running          0  ~/Projects/example
```

This VM has three Processes. The `bare` row still says `running` because the VM is running, not because that slot is active. An ordinary stop would refuse; a confirmed forced stop would end all three Processes.

| `TRUST` | Meaning for that slot |
| --- | --- |
| `host` | Configured, with host CA import enabled, even if no Mac roots qualify. |
| `off` | Configured, with `trust_host_cas: false`. |
| `bare` | Created with `--no-config`. |

Substitute the displayed `ID` for `ID` below. A terminal shows the first 12 lowercase hexadecimal digits after `sbx-p-` when unique. If another disk shares those digits, even a removed disk, `sbx` displays and requires the full ID. **Confirmations for `stop --force`, `stop --recover`, and `rm` always require the full ID.** Apple Container uses a different `sbx-r-…` VM ID on each boot. Manage persistent runs and disks only through `sbx`.

For scripts, redirect or pipe `sbx ls`. Each line prints the full ID, image, trust mode, workspace access (`rw`), state, Process count (or `unknown`), JSON-quoted workspace path, and any notices. In redirected output, `missing` appears as `unknown`. `sbx` checks stdout and stderr separately. `NO_COLOR=1` disables color styling without turning off terminal tables or live progress.

## Decide what to do

Check diagnostics and `STATE` before counting Processes. `sbx stop` and `sbx rm` may start Apple Container services or install a missing kernel. They don’t require valid launch defaults, the original project directory, or an available image tag.

| What you see | Next action |
| --- | --- |
| `unknown` or `missing` under `STATE` | Check the diagnostic. For an unexpected VM stop, [check recovery](recover-a-workspace.md). Never substitute a disk or guess a VM ID. |
| `unresolved-provision` | Disk creation is uncertain. Preserve `~/.sbx/state` and seek operator assistance. |
| `unresolved-remove` | Disk removal was interrupted. Only if you still intend to delete **all slots**, repeat `sbx rm ID` and confirm the same full ID. |
| Other `unresolved-…` states | A VM or guest operation is unconfirmed. [Check whether recovery is possible](recover-a-workspace.md#1-identify-the-disk). |
| `?` under `PROCESSES` (`unknown` in redirected output) | Don’t assume the VM is idle. [Check Process ownership and recovery](recover-a-workspace.md). |
| `running` with known counts and at least one Process | Exit the commands normally, or [stop the active VM](#stop-an-active-vm) to end all of them. |
| `running` with `0` on every row | [Stop the idle VM](#stop-an-idle-vm) if any remaining work can safely end. |
| `stopped` with `0` on every row | [Reopen a retained slot](#reopen-a-retained-disk) or [remove the entire disk](#remove-a-stopped-disk). |

If `sbx ls` reports unsupported or invalid state, it can skip a record and exit nonzero even if it lists other disks. Missing output doesn’t mean a disk is gone. If a check stalls, ownership is uncertain, or you can’t account for a disk, preserve `~/.sbx/state` in place and seek operator assistance. Don’t edit records, delete locks, or force removal.

## Stop an idle VM

**Stopping the VM ends any remaining jobs inside it.** A normal stop requires no active or uncertain Processes across all Images. If a Process blocks `sbx stop`, exit live commands normally or follow the [recovery procedure](recover-a-workspace.md).

1. On your Mac, run `sbx stop ID`.
2. Run `sbx ls`. Expect every row for that ID to show `stopped` and `0` unless someone already reopened it.

## Stop an active VM

**A forced stop ends every Process and its descendants across all Containers. You can lose unsaved work.** `sbx` keeps the disk. Changes already written to your Mac remain in place.

Use `--force` only for a verified `running` VM with known counts. If ownership is uncertain, [check recovery](recover-a-workspace.md) instead. You can’t combine `--force` with `--recover`.

1. **On your Mac**, run the following command with both stdin and stderr attached to a terminal:

   ```sh
   sbx stop ID --force
   ```

2. Check the Workspace, all Images and trust modes, and the **total** active Process count. Type the **full ID** shown in the preview only if you intend to stop the whole VM.
3. Run `sbx ls` again. Expect `stopped` and `0` for all rows unless another launcher has already restarted the VM.

If the VM or Process list changes during confirmation, check `sbx ls` before retrying. If `sbx` can’t verify every Process, let live commands finish normally. Don’t delete state files to bypass the check.

## Reopen a retained disk

To reopen a slot, keep the original Workspace, [image generation](../explanations/image-generations.md), configuration mode and host trust. Review the next VM’s [shares and network settings](../reference/setting-lifetimes.md). You can change them without replacing the disk.

Before reopening or confirming a restart, [check the VM init image](install.md#check-the-vm-init-image). Apple Container needs the configured `vminit` image cached locally for `linux/arm64`, even when the disk already exists.

Use the `IMAGE` from the desired row and the full original project path for `DIRECTORY`, quoting paths with spaces. Don’t copy a truncated or escaped `WORKSPACE` display directly. Naming the Image explicitly avoids selecting a different slot if `default_image` has changed.

- For a `host` or `off` row, review [both configuration files](../reference/configuration.md#defaults-and-precedence) before launching on your Mac. The workspace can override host access without separate approval:

  ```sh
  sbx IMAGE -w DIRECTORY
  ```

- For a `bare` row, **`--no-config` also skips configured network restrictions**. If that’s appropriate, launch on your Mac:

  ```sh
  sbx --no-config IMAGE -w DIRECTORY
  ```

While the command stays open, run `sbx ls` in a **different Mac terminal**. Confirm the original `ID` shows `running` and the selected row has a positive Process count.

## Reapprove a replaced file

An editor may replace a file rather than edit it in place. The same review applies to changed directories, links, built-in share sources, and the forwarded SSH agent.

1. Check the replacement on your Mac. The guest can copy shared data, change writable sources, and request signatures from a forwarded agent. If you don’t trust the replacement, decline or disable that grant.
2. To avoid interrupting others, wait for all Processes to end and [reopen the stopped disk](#reopen-a-retained-disk). To apply the replacement while the VM is running, save everyone’s work first. **Restarting ends all Processes and their descendants, even if the new launch fails.** Repeat any port flags you still need and [review the changes](../reference/setting-lifetimes.md#review-changes-to-a-running-vm). Choose **Restart sandbox and apply changes** to see the confirmation prompt.
3. In your Mac terminal, check the disk ID, replacement sources, resolved paths, guest targets, and access modes. The same prompt covers any extra project shares and ports. Press Enter to cancel or answer `y` to accept the replacements for this disk and grant project access for this VM run. If verification fails, check `sbx ls` and [resolve any uncertainty](recover-a-workspace.md) before retrying.

## Remove a stopped disk

**Back up every Snapshot you need, across all Images and both modes.** If a missing share blocks launch, [recover the files first](#export-a-stopped-guest-filesystem). `sbx rm` permanently deletes the entire disk, not your Mac project directory or local images. There’s no single-slot removal command.

Removal requires a verified, detached disk without active or uncertain Processes. Use a Mac terminal for stdin and stderr so you can inspect the preview.

1. Run `sbx rm ID`.
2. Check the Workspace, all Images and trust modes, and the state in the preview. Type the **full ID** only if you intend to delete this disk and all its Snapshots.
3. Run `sbx ls`. Check that it succeeds and no rows for the removed ID remain.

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

`update` and `stale-trust` appear per slot in `sbx ls` (under `NOTES` on a terminal). Share and network policy errors appear at launch.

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

1. Check `sbx ls` on your Mac. If all rows are `stopped` with `0` Processes, remove missing or conflicting shares from the effective configuration. Keep the original Image, Workspace, trust, and mode.
2. [Reopen each needed slot](#reopen-a-retained-disk) and copy only the files you need to a trusted writable mount. Keep credentials and untrusted guest files private. Verify the copies before considering removal.
3. If you cannot reopen safely, preserve the entire private state directory. Seek operator assistance for offline recovery from a protected copy of the detached disk. Do not edit records, move the original disk, or delete it.

## Check a disposable guest

`sbx ls` tracks persistent disks only. If an ephemeral (`-e`) launch exits without confirmed cleanup, list all containers on your Mac:

```sh
container list --all
```

Verify ownership and the exact disposable container ID before removing anything. Never use `container` commands directly to manage persistent runs or disks.
