# Recover after losing a terminal

Use this procedure when a launcher exits unexpectedly and an **uncertain session** blocks access to a persistent sandbox. Recovery stops the VM and keeps the guest disk. It doesn't restore the lost terminal.

**Recovery can kill jobs you can no longer see.** If you need those jobs to finish, don't stop the VM. `sbx rm` permanently deletes a guest disk and is not a recovery command.

## 1. Identify the disk

Run the commands on the Mac. From a [source checkout](install.md#run-from-a-checkout), use `uv run --locked sbx` in place of `sbx` from the trusted checkout root.

```sh
sbx ls
```

Match the [image, workspace, and trust mode](manage-disks.md#identify-the-disk). Use the displayed disk ID in place of `ID` below. Read `STATE` first. A `?` in `SESSIONS` means the count is uncertain, not that recovery is possible. Redirected output uses `unknown` instead. Even `0` counts only recorded sessions, not background jobs.

Both `sbx stop` and `sbx stop --recover` may start Apple Container services or install a missing kernel before checking the disk.

| `STATE` | `SESSIONS` | Next step |
| --- | --- | --- |
| `unknown` or `missing` | Any | Stop here. Recovery requires a verified running VM. Seek operator assistance. |
| `unresolved-create`, `unresolved-start`, `unresolved-stop`, or `unresolved-delete` | Any | Stop here. A pending operation may still take effect. Confirmation can't cancel it. |
| `running` | One or more | Exit the live sessions normally and check again. |
| `running` | `0` | You don't need recovery. [Stop the idle VM](manage-disks.md#stop-an-idle-vm) only if its jobs can end. |
| `running` | `?` or `unknown` | Continue only if no live launchers remain and you accept stopping unseen jobs. |
| `stopped` | `0` | No recovery is needed. [Check whether you can reopen the disk](manage-disks.md#reopen-a-retained-disk). |
| `stopped` | Any other count | Don't attempt recovery. Preserve the state records and seek operator assistance. |

If the error concerns trust, shares, or a changed network policy, [check when settings take effect](../reference/setting-lifetimes.md) instead. Recovery doesn't change those settings.

## 2. Confirm the stop

The launcher must verify that the running VM belongs to the selected disk. Recovery requires at least one recorded uncertain session and no live session leases. Each uncertain session must also have a matching guest start marker. A marker indicates delivery, not completion. Other processes running as the guest user can interfere with markers. See [why an exit can be uncertain](../explanations/session-lifecycle.md#why-an-exit-can-be-uncertain).

Use a terminal (TTY) for stdin. Keep stderr attached to the terminal to see the preview and prompt. If you can't verify the target, don't confirm.

```sh
sbx stop --recover ID
```

Check the preview. Type the **full ID** only if it identifies the intended disk. A short ID isn't enough to confirm. The launcher rechecks the target and verifies the start markers before stopping the VM.

## 3. Verify the result

Run `sbx ls` again. Recovery succeeded if the same disk ID shows `stopped` and `0` sessions. This doesn't guarantee that the disk can restart. The current CLI can't reopen legacy disks, and changes to trust or shares can block reuse. [Check how to reopen a retained disk](manage-disks.md#reopen-a-retained-disk) before launching.

If a live launcher blocks recovery, close it normally. If you can't verify ownership, request delivery, or the outcome of a pending operation, preserve `~/.sandbox/state` and seek operator assistance. Don't delete locks, edit records, or force removal.
