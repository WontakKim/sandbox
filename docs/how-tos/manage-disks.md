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
| `legacy` or `legacy=NAME` | You can manage it by ID, but new launches won't resume it. |

Substitute the `ID` from `sbx ls` for `ID` in the commands below. In a terminal, `sbx ls` shows a short ID—the first 12 lowercase hexadecimal digits after `sbx-p-`—whenever it is unique. If another disk shares those 12 digits, even a removed disk, `sbx` displays and requires the full ID instead.

For scripts, redirect or pipe `sbx ls`. Each line prints the full ID, image, trust mode, workspace access (`rw`), state, session count (or `unknown`), JSON-quoted workspace path, and any notices. In redirected output, a missing VM appears as `unknown` rather than `missing`. `sbx` checks stdout and stderr separately, and setting `NO_COLOR=1` disables color styling without turning off terminal table layout or live progress.

## Decide what to do

Read `STATE` before `SESSIONS`. The session count tracks only recorded `sbx` sessions, not background jobs running inside the VM. Note that `sbx stop` and `sbx rm` may start Apple Container services or install a missing kernel before inspecting the disk, though neither command requires valid launch defaults, the original project directory, or an available image tag.

| What you see | Next action |
| --- | --- |
| `unknown` or `missing` under `STATE` | Don't attempt recovery. Check Apple Container availability and the diagnostic from `sbx ls`. |
| `unresolved-create`, `unresolved-start`, `unresolved-stop`, or `unresolved-delete` | Stop here. A pending request may still take effect, and confirmation can't cancel it. Preserve `~/.sbx/state` and seek operator assistance. |
| `running` with one or more sessions | Exit the guest shells normally. The last confirmed exit stops the VM, including background jobs. If you need to end all sessions at once, [stop the active VM](#stop-an-active-vm). |
| `running` with `0` sessions | [Stop the VM](#stop-an-idle-vm) if any background jobs can safely end. |
| `?` under `SESSIONS` (`unknown` in redirected output) | Don't assume the VM is idle. [Check whether session recovery is safe](recover-a-session.md). |
| `stopped` with `0` sessions | [Check whether you can reopen the disk](#reopen-a-retained-disk), or [remove it](#remove-a-stopped-disk) if you no longer need its guest files. |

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

A `stopped` VM with `0` sessions isn't guaranteed to be reusable. The current CLI won't start or join disks marked `legacy` or `legacy=NAME`, VMs using Apple's default network, or disks created without read-only protection for `/workspace/.sbx`. The last restriction applies even to `bare` disks. For other disks, check for [trust or share changes](#replace-a-disk-safely) before launching.

Use the `IMAGE` from `sbx ls` and the full original project path in place of `IMAGE` and `DIRECTORY` below, quoting any path that contains spaces (don't copy a truncated or escaped `WORKSPACE` display directly). Naming the image explicitly avoids selecting a different disk if `default_image` has changed, and omitting `-e` avoids creating a separate disposable VM.

- For a `host` or `off` disk, review [both configuration files](../reference/configuration.md#defaults-and-precedence) before launching on your Mac. The workspace can override host access without separate approval. Use the disk's original trust and share settings:

  ```sh
  sbx IMAGE -w DIRECTORY
  ```

- For a `bare` disk, **`--no-config` also skips configured network restrictions**. If that's appropriate for this project, launch on your Mac:

  ```sh
  sbx --no-config IMAGE -w DIRECTORY
  ```

While the guest shell stays open, run `sbx ls` in a **different Mac terminal** and confirm that the original `ID` now shows `STATE` `running`.

## Reapprove a replaced file

An editor can save by replacing a file rather than changing it in place. If the file is a [regular file listed in `share`](../reference/setting-lifetimes.md#retained-disk) and only its identity changed, you can keep the guest disk. This doesn't apply to directories or built-in shares such as `ssh.known_hosts`.

1. Check the new file on your Mac. The guest can copy its contents and, with `writable: true`, change your Mac data. If you don't trust it, don't approve it.
2. Close all sessions normally. A replacement blocks joins and network restarts without ending existing sessions. Wait for `sbx ls` to show `stopped` and `0` sessions, then [reopen the same disk](#reopen-a-retained-disk).
3. In your Mac terminal, check the disk ID, replaced files, resolved paths, guest targets, and access modes. The same prompt covers any extra project shares and ports. Press Enter to cancel or answer `y` to approve everything shown. If verification fails, check `sbx ls` and [resolve any uncertain session](recover-a-session.md) before retrying.

## Remove a stopped disk

**Copy any guest files you need to another location while the disk is still accessible.** If a missing mount prevents launch, [export the stopped guest filesystem](#export-a-stopped-guest-filesystem) first. Removal permanently deletes the guest disk (your Mac project directory and local images are not deleted).

Removal requires a `stopped` VM with no active or uncertain sessions. Run the command with stdin attached to a terminal (TTY) and stderr visible in the terminal so you can inspect the preview and confirmation prompt.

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

Rebuilding an image doesn't upgrade an existing disk, and stopping a VM alone doesn't update its recorded certificates or host mounts. Changes to trust or share settings can block new sessions and restarts without revoking access for an already running session.

| Notice or launch error | What to check first |
| --- | --- |
| `update` | Keep the [recorded build](../explanations/image-generations.md) or test the newer build in a disposable VM with `-e`. |
| `stale-trust` | Check that the recorded workspace still exists and hasn't been replaced. Review both config files, `sbx-builder`, and [host CA trust](../reference/configuration.md#host-ca-trust). The effective trust setting or host roots changed, or `sbx ls` couldn't verify them. |
| `stale shares` | Check [additional paths and access modes](../reference/configuration.md#additional-host-paths), [built-in shares](../reference/configuration.md#ssh-and-tool-sharing), symbolic links, permissions, and the SSH agent socket. If only a `share` file was replaced, [review it on the stopped disk](#reapprove-a-replaced-file) before considering removal. |
| Cannot verify share approval | Check your current Mac grants. A project can't join on the strength of a removed grant. Wait for all sessions to finish before approving a new run. |
| `incompatible read-only paths` | Check the disk ID in `sbx ls`. The only read-only path under `/workspace` must be `/workspace/.sbx`. `sbx ls`, `sbx stop` (including [recovery](recover-a-session.md)), and `sbx rm` still work for verified disks. `sbx` never replaces or deletes the incompatible disk automatically. |
| Network policy changed | Keep the disk. [Review the change in a terminal](../reference/setting-lifetimes.md#review-a-network-change) or wait for all sessions and background jobs to finish before reopening it. Restarting ends all sessions and background jobs. |

`update` and `stale-trust` appear as notices in `sbx ls` (under `NOTES` on a terminal); `stale shares` and network policy errors appear when you launch.

1. **Resolve configuration or permission issues first.** If your original settings and share sources are still appropriate, restore them and retry before replacing the disk.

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

If a share source is missing, don't create a substitute or edit `sbx` state. You can still manage the disk by ID. To recover guest-only files without starting the VM, use Apple Container 1.8 on your Mac. This exports a filesystem, not a bootable disk or a backup of the workspace and other Mac mounts.

**The archive can contain credentials and untrusted guest files.** Keep it private, outside any shared directory. Don't upload it or extract it over your files. Allow disk space for both a temporary archive and the saved copy.

1. Run `sbx ls | less` and verify the full `sbx-p-…` ID, `stopped` state, and `0` sessions. Prevent other launches while exporting.
2. Replace `FULL_ID` with that full ID. This creates a new private directory and refuses to overwrite an existing archive:

   ```sh
   (
     umask 077
     set -C
     backup=$(mktemp -d "$HOME/.sbx/recovery.XXXXXXXX") || exit 1
     TMPDIR="$backup" container export FULL_ID > "$backup/guest.tar" || exit 1
     printf 'Saved %s/guest.tar\n' "$backup"
   )
   ```

3. Expect a `Saved` path. If export fails, the archive may be incomplete. Keep the disk until you've verified that you can recover the files you need.

## Check a disposable guest

`sbx ls` tracks persistent disks only. If an ephemeral (`-e`) launch exits without confirmed cleanup, list all containers on your Mac:

```sh
container list --all
```

Verify ownership and the exact disposable container ID before removing anything. Never use `container` commands directly to delete a persistent `sbx-p-` disk.
