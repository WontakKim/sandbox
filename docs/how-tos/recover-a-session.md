# Recover after losing a terminal

Use this procedure when a launcher exits unexpectedly and leaves an **uncertain session** blocking access to a persistent sandbox. Recovery stops the VM while keeping its guest disk; it doesn't restore the lost terminal.

**Recovery can kill jobs you can no longer see.** If you need those jobs to finish, don't stop the VM. Also don't use `sbx rm` for recovery—`sbx rm` permanently deletes the guest disk.

## 1. Identify the disk

Run these commands on your Mac. From a [source checkout](install.md#run-from-a-checkout), replace `sbx` with `uv run --locked sbx` and run commands from the trusted `sbx` checkout root.

```sh
sbx ls
```

Match the [image, workspace, and trust mode](manage-disks.md#identify-the-disk), and use the displayed `ID` in place of `ID` below. Read `STATE` before `SESSIONS`. A `?` under `SESSIONS` (`unknown` in redirected output) means the session count is uncertain, not that recovery is automatically possible. Even `0` counts only recorded `sbx` sessions, not background jobs running in the VM.

Note that both `sbx stop` and `sbx stop --recover` may start Apple Container services or install a missing kernel before inspecting the disk.

| `STATE` | `SESSIONS` | Next step |
| --- | --- | --- |
| `unknown` or `missing` | Any | Stop here. Recovery requires a verified running VM. Seek operator assistance. |
| `unresolved-create`, `unresolved-start`, `unresolved-stop`, or `unresolved-delete` | Any | Stop here. A pending operation may still take effect, and confirmation can't cancel it. |
| `running` | One or more | Exit the live sessions normally, then check `sbx ls` again. |
| `running` | `0` | Recovery isn't needed. [Stop the idle VM](manage-disks.md#stop-an-idle-vm) only if its background jobs can safely end. |
| `running` | `?` or `unknown` | Continue only if no live launchers remain and you accept stopping unseen jobs. |
| `stopped` | `0` | Recovery isn't needed. [Check whether you can reopen the disk](manage-disks.md#reopen-a-retained-disk). |
| `stopped` | Any other count | Don't attempt recovery. Preserve `~/.sandbox/state` and seek operator assistance. |

If the launch error concerns trust, shares, or a changed network policy, [check when settings take effect](../reference/setting-lifetimes.md) instead—recovery doesn't change those settings.

## 2. Confirm the stop

Recovery succeeds only when all of these conditions hold:

- The running container is verified to belong to the selected disk.
- The disk has at least one recorded uncertain session and no live session leases.
- Each uncertain session has a matching guest start marker.

A start marker indicates delivery, not completion, and other processes running as the guest user can interfere with markers. See [why an exit can be uncertain](../explanations/session-lifecycle.md#why-an-exit-can-be-uncertain).

Run the recovery command on your Mac with stdin attached to a terminal (TTY) and stderr visible in the terminal so you can read the preview and prompt. If you can't verify the target disk in the preview, don't confirm.

```sh
sbx stop --recover ID
```

Check the preview and type the **full ID** only if it matches the disk you intend to stop; a short ID can't confirm recovery. After you confirm, `sbx` rechecks the target and verifies the start markers before stopping the VM.

## 3. Verify the result

On your Mac, inspect the disk again:

```sh
sbx ls
```

Recovery succeeded if the same disk `ID` now shows `STATE` `stopped` and `SESSIONS` `0`. A successful stop doesn't guarantee that the disk can be reopened: the current CLI can't reopen `legacy` disks or VMs created on Apple's old default network, and changes to trust or shares can still block reuse. [Check how to reopen a retained disk](manage-disks.md#reopen-a-retained-disk) before launching.

If a live launcher blocks recovery, close that session normally. If `sbx` can't verify VM ownership, request delivery, or the outcome of a pending operation, preserve `~/.sandbox/state` and seek operator assistance—don't delete lock files, edit state records, or force removal.
