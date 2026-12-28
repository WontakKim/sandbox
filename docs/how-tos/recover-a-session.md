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
| `unknown` or `missing` | Any | Check the diagnostic. For an unexpected VM stop, continue only when no launcher is live. If the disk or ownership cannot be verified, stop here and seek operator assistance. |
| `unresolved-create` | Any | If the launcher has exited, continue below. Recovery requires `sbx` to verify that the recorded VM exists and is stopped. |
| `unresolved-start`, `unresolved-admit`, `unresolved-stop`, or `unresolved-delete` | Any | If the launcher has exited, continue below. `sbx` checks the recorded run and refuses to guess the outcome of a pending request. `delete` here means VM retirement, not guest disk removal. |
| `unresolved-provision` or `unresolved-remove` | Any | See [disk management](manage-disks.md#decide-what-to-do). Session recovery cannot resolve disk creation or removal. |
| `running` | One or more | Exit the live sessions normally, then check `sbx ls` again. |
| `running` | `0` | Recovery isn't needed. [Stop the idle VM](manage-disks.md#stop-an-idle-vm) only if its background jobs can safely end. |
| `running` | `?` or `unknown` | Continue only if no live launchers remain and you accept stopping unseen jobs. |
| `stopped` | `0` | Recovery isn't needed. [Check whether you can reopen the disk](manage-disks.md#reopen-a-retained-disk). |
| `stopped` | Any other count | Don't attempt recovery. Preserve `~/.sbx/state` and seek operator assistance. |

**If the recorded VM is absent, `sbx stop --recover` can't clear `unresolved-create`.** `sbx` can't rule out a pending request. It won't retry creation or let you remove that disk even after you restore a missing [init image](install.md#check-the-vm-init-image) or share. Preserve `~/.sbx/state` and seek operator assistance.

If the launch error concerns trust, shares, or a changed network policy and no operation is pending, [check when settings take effect](../reference/setting-lifetimes.md) instead—recovery doesn't change those settings.

## 2. Confirm the stop

Recovery succeeds only when all of these conditions hold:

- `sbx` can verify the disk, its attachment, and the recorded VM or its absence. For an interrupted create, start, stop, or delete request, the observed state must confirm the requested effect.
- No recorded session has a live lease.
- If the VM is running, each recorded session has a matching guest start marker.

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

Recovery succeeded if the same disk `ID` now shows `STATE` `stopped` and `SESSIONS` `0`. `sbx` doesn’t restore sessions, resume startup, or infer approval for unverified mounts. [Check how to reopen a retained disk](manage-disks.md#reopen-a-retained-disk) before launching.

If a live launcher blocks recovery, close that session normally. If `sbx` can't verify VM ownership, request delivery, or the outcome of a pending operation, preserve `~/.sbx/state` and seek operator assistance—don't delete lock files, edit state records, or force removal.
