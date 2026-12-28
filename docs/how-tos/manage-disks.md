# Inspect and manage sandbox disks

Use `sbx ls` on your Mac to inspect persistent sandboxes before stopping a VM, discarding guest files, or moving to a new image build. Stopping a VM keeps its guest disk intact, whereas **removing a disk permanently deletes its guest filesystem**, including installed tools and saved logins. Neither operation rolls back edits already made to your Mac workspace or other writable host mounts.

Use the [current CLI](install.md) on your Mac. If you're running from a source checkout, replace `sbx` with `uv run --locked sbx` and run commands from the trusted `sbx` checkout root.

## Identify the disk

On your Mac, list your persistent disks:

```sh
sbx ls
```

Match the `IMAGE`, `WORKSPACE`, and `TRUST` columns rather than the project name alone, because different [launch settings select different disks](../explanations/session-lifecycle.md#disk-selection) for the same directory.

| `TRUST` | Meaning |
| --- | --- |
| `host` | Host CA import is enabled, even if no Mac roots qualify. |
| `off` | Configuration is enabled with `trust_host_cas: false`. |
| `bare` | The disk was created with `--no-config`. |

Substitute the `ID` from `sbx ls` for `ID` in the commands below. In a terminal, `sbx ls` shows a short ID—the first 12 lowercase hexadecimal digits after `sbx-p-`—whenever it is unique. If another disk shares those 12 digits, even a removed disk, `sbx` displays and requires the full ID instead.

For scripts, redirect or pipe `sbx ls`. Each line prints the full ID, image, trust mode, workspace access (`rw`), state, session count (or `unknown`), JSON-quoted workspace path, and any notices. In redirected output, `missing` appears as `unknown`. `sbx` checks stdout and stderr separately. `NO_COLOR=1` disables color styling without turning off terminal tables or live progress.

The `sbx-p-…` ID names the sandbox and its private guest disk. Apple Container sees a different `sbx-r-…` ID on each boot. A normal stop removes that VM, not the disk. Manage the disk only through `sbx`, even when a Mac share is missing.

## Decide what to do

Read `STATE` before `SESSIONS`. The session count tracks only recorded `sbx` sessions, not background jobs running inside the VM. Note that `sbx stop` and `sbx rm` may start Apple Container services or install a missing kernel before inspecting the disk, though neither command requires valid launch defaults, the original project directory, or an available image tag.

| What you see | Next action |
| --- | --- |
| `unknown` or `missing` under `STATE` | Check Apple Container and the diagnostic. If a run stopped unexpectedly, check [recovery](recover-a-session.md); never substitute a disk or guess a VM ID. |
| `unresolved-create`, `unresolved-start`, `unresolved-admit`, `unresolved-stop`, or `unresolved-delete` | `sbx` couldn't confirm a VM operation. A pending request may still take effect. [Check whether recovery is possible](recover-a-session.md#1-identify-the-disk). |
| `unresolved-provision` | Disk creation is uncertain. Preserve `~/.sbx/state` and seek operator assistance. |
| `unresolved-remove` | Disk removal was interrupted. If you still intend permanent deletion, repeat `sbx rm ID` and confirm the same full ID. |
| `running` with one or more sessions | Exit the guest shells normally. The last confirmed exit stops the VM, including background jobs. If you need to end all sessions at once, [stop the active VM](#stop-an-active-vm). |
| `running` with `0` sessions | [Stop the VM](#stop-an-idle-vm) if any background jobs can safely end. |
| `?` under `SESSIONS` (`unknown` in redirected output) | Don't assume the VM is idle. [Check whether session recovery is safe](recover-a-session.md). |
| `stopped` with `0` sessions | [Check whether you can reopen the disk](#reopen-a-retained-disk), or [remove it](#remove-a-stopped-disk) if you no longer need its guest files. |

If `sbx ls` reports unsupported or invalid sandbox state, it skips that record and exits with a nonzero status even if it lists other disks. Preserve `~/.sbx/state` in place and seek operator assistance.

If VM ownership or request delivery is uncertain, don't edit state records, delete lock files, or force removal. See [why an exit can be uncertain](../explanations/session-lifecycle.md#why-an-exit-can-be-uncertain).

## Stop an idle VM

**Stopping a VM ends any background jobs running inside it.** Wait for any work you need to finish before continuing.

A normal stop works only when the VM has no active or uncertain sessions. If an active or uncertain session blocks `sbx stop`, close live shells normally or follow the [session recovery procedure](recover-a-session.md)—don't remove the disk.

1. **On your Mac**, stop the idle VM:

   ```sh
   sbx stop ID
   ```

2. **On your Mac**, confirm the VM stopped:

   ```sh
   sbx ls
   ```

   Expect the same `ID` with `STATE` `stopped` and `SESSIONS` `0`.

## Stop an active VM

**A forced stop ends all sessions and background processes in the VM. You can lose unsaved work.** `sbx` keeps the guest disk. Changes already written to your Mac remain in place.

Use `--force` only when `sbx ls` shows a verified `running` VM with a known session count. If any session is uncertain, don't force a stop. Close live shells normally and [check whether recovery is safe](recover-a-session.md). You can't combine `--force` with `--recover`.

1. **On your Mac**, run the following command with both stdin and stderr attached to a terminal:

   ```sh
   sbx stop ID --force
   ```

2. Check the image, workspace, trust mode, and active session count. Type the **full ID** from the preview only if you intend to stop that VM. A short ID can select the disk but can't confirm the stop.
3. Run `sbx ls` again. Expect the same disk with `STATE` `stopped` and `SESSIONS` `0` unless another launcher has already restarted it.

If the VM or session list changes during confirmation, check `sbx ls` again before retrying. If `sbx` can't verify that every guest command started, let the sessions finish normally. Don't delete state files to bypass the check.

## Reopen a retained disk

A `stopped` sandbox with `0` sessions has a detached disk. To reopen it, keep its original workspace, [image generation](../explanations/image-generations.md), and host trust. Review your next VM’s [shares and network settings](../reference/setting-lifetimes.md); they can change without replacing the disk.

Before reopening a disk or confirming a restart, [check the VM init image](install.md#check-the-vm-init-image). Apple Container needs the configured `vminit` image cached locally for `linux/arm64`, even when the guest disk already exists.

Use the `IMAGE` from `sbx ls` and the full original project path in place of `IMAGE` and `DIRECTORY` below, quoting any path that contains spaces (don't copy a truncated or escaped `WORKSPACE` display directly). Naming the image explicitly avoids selecting a different disk if `default_image` has changed, and omitting `-e` avoids creating a separate disposable VM.

- For a `host` or `off` disk, review [both configuration files](../reference/configuration.md#defaults-and-precedence) before launching on your Mac. The workspace can override host access without separate approval:

  ```sh
  sbx IMAGE -w DIRECTORY
  ```

- For a `bare` disk, **`--no-config` also skips configured network restrictions**. If that's appropriate for this project, launch on your Mac:

  ```sh
  sbx --no-config IMAGE -w DIRECTORY
  ```

While the guest shell stays open, run `sbx ls` in a **different Mac terminal** and confirm that the original `ID` now shows `STATE` `running`.

## Reapprove a replaced file

An editor may replace a file rather than edit it in place. The same review applies to changed directories, links, built-in share sources, and the forwarded SSH agent.

1. Check the replacement on your Mac. The guest can copy shared data, change writable sources, and request signatures from a forwarded agent. If you don’t trust the replacement, decline or disable that grant.
2. To avoid interrupting others, wait for all sessions to end and [reopen the stopped disk](#reopen-a-retained-disk). To apply the replacement while the VM is running, save everyone’s work first. **Restarting ends all sessions and background jobs, even if the new VM fails to start.** Run the same launch command, repeat any port flags you still need, and [review the changes](../reference/setting-lifetimes.md#review-changes-to-a-running-vm). Choose **Restart sandbox and apply changes** to see the confirmation prompt.
3. In your Mac terminal, check the disk ID, replacement sources, resolved paths, guest targets, and access modes. The same prompt covers any extra project shares and ports. Press Enter to cancel or answer `y` to accept the replacements for this disk and grant project access for this VM run. If verification fails, check `sbx ls` and [resolve any uncertain session](recover-a-session.md) before retrying.

## Remove a stopped disk

**Copy any guest files you need while the disk is still accessible.** If a missing share blocks launch, [recover the files first](#export-a-stopped-guest-filesystem). Removal permanently deletes the guest disk, not your Mac project directory or local images.

Removal requires a verified, detached disk without active or uncertain sessions. Run the command with stdin attached to a terminal (TTY) and stderr visible so you can inspect the preview and confirmation prompt.

1. **On your Mac**, start disk removal:

   ```sh
   sbx rm ID
   ```

2. Check the image, workspace, trust mode, and state in the preview. Type the **full ID** only if it matches the disk you intend to delete; a short ID can't confirm removal.

3. **On your Mac**, verify that the disk is gone:

   ```sh
   sbx ls
   ```

   The removed disk should no longer appear.

## Replace a disk safely

Rebuilding an image doesn’t upgrade an existing disk. Stopping a VM releases its grants, but doesn’t change certificates or remove data the guest already copied.

| Notice or launch error | What to check first |
| --- | --- |
| `update` | Keep the [recorded build](../explanations/image-generations.md) or test the newer build in a disposable VM with `-e`. |
| `stale-trust` | Check that the recorded workspace still exists and hasn't been replaced. Review both config files, `sbx-builder`, and [host CA trust](../reference/configuration.md#host-ca-trust). The effective trust setting or host roots changed, or `sbx ls` couldn't verify them. |
| `stale shares` | Check [additional paths and access modes](../reference/configuration.md#additional-host-paths), [built-in shares](../reference/configuration.md#ssh-and-tool-sharing), symbolic links, permissions, and the SSH agent. [Review the changes in a terminal](../reference/setting-lifetimes.md#review-changes-to-a-running-vm) or wait for the VM to stop. |
| Cannot verify share approval | Check your current Mac grants. A project can’t join on the strength of a removed grant. Review the request before confirming a restart or reopening the stopped disk. |
| Cannot verify container | Check Apple Container 1.8.0 and the sandbox settings. Unexpected mounts, missing read-only protection, or incompatible networking can prevent launch. Preserve the disk if ownership cannot be verified. |
| Network policy changed | Keep the disk. [Review the change in a terminal](../reference/setting-lifetimes.md#review-a-network-change) or wait for all sessions and background jobs to finish before reopening it. Restarting ends all sessions and background jobs. |

`update` and `stale-trust` appear as notices in `sbx ls` (under `NOTES` on a terminal); `stale shares` and network policy errors appear when you launch.

1. **Resolve configuration or permission issues first.** If your original settings and share sources are still appropriate, restore them. [Check the disk state](#decide-what-to-do) before retrying.

2. **Test the replacement before deleting the old disk.** A disposable test VM (`-e`) still mounts your workspace read-write and can modify your original project files. Use a separate project copy as `TEST_DIRECTORY` if you need independent edits, and quote the path if it contains spaces. If you're replacing a custom image, [build it](build-an-image.md) first; pass `--no-config` to `sbx build` when replacing a `bare` disk.

   - For a configured (`host` or `off`) disk, test on your Mac:

     ```sh
     sbx -e IMAGE -w TEST_DIRECTORY
     ```

   - For a `bare` disk, **`--no-config` also skips configured network restrictions**. If that's appropriate for the test copy, test on your Mac:

     ```sh
     sbx --no-config -e IMAGE -w TEST_DIRECTORY
     ```

3. **Back up guest files and remove the old disk.** Confirm that the replacement VM works and copy any guest files you need while the old disk is still accessible. If you can't retrieve important data, keep the old disk. Otherwise, stop the old VM if it is still running and [remove the stopped disk](#remove-a-stopped-disk) by ID.

4. **Create the new persistent disk.** On your Mac, launch the intended image and full original project path without `-e` (with `--no-config` only if you want a `bare` disk). While that shell stays open, run `sbx ls` in a **different Mac terminal** to confirm the new disk ID.

## Export a stopped guest filesystem

The guest root is a private ext4 file at `~/.sbx/state/FULL_ID.ext4`, not an Apple Container bundle. `container export` cannot read it by sandbox ID. Never attach it to another VM or expose `~/.sbx` to a guest.

1. Check `sbx ls` on your Mac. If the disk is `stopped` with `0` sessions, remove missing or conflicting shares from the effective configuration. Keep the original image, workspace, trust, and configuration mode.

2. [Reopen the disk](#reopen-a-retained-disk) and copy only the files you need to a trusted writable mount. Keep credentials and untrusted guest files private. Verify the copies before considering removal.
3. If you cannot reopen the disk safely, preserve the entire private state directory. Seek operator assistance for offline recovery from a protected copy of the detached filesystem. Do not edit records, move the original disk, or delete it.

## Check a disposable guest

`sbx ls` tracks persistent disks only. If an ephemeral (`-e`) launch exits without confirmed cleanup, list all containers on your Mac:

```sh
container list --all
```

Verify ownership and the exact disposable container ID before removing anything. Never use `container` commands directly to manage persistent runs or disks.
