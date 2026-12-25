# Recover after losing a terminal

Use this procedure when a launcher exits unexpectedly and an **uncertain session** blocks access to a persistent sandbox. Recovery stops the VM and keeps the guest disk. It doesn't restore the lost terminal.

**Recovery can kill jobs you can no longer see.** If you need those jobs to finish, don't stop the VM. `sbx rm` permanently deletes a guest disk and is not a recovery command.

## 1. Identify the disk

Run the commands on your Mac. If you [run from a checkout](../../README.md#run-from-a-checkout), use `uv run --locked sbx` instead of `sbx` from the trusted checkout root.

```sh
sbx ls
```

Match the image, workspace, and trust mode. Use the displayed disk ID in place of `ID` below. Read `STATE` first. An uncertain session count appears as `?` in a terminal or `unknown` in redirected output. Even `0` counts only recorded sessions, not background jobs.

Both `sbx stop` and `sbx stop --recover` may start Apple Container services or install a missing kernel before checking the disk.

| `STATE` | `SESSIONS` | Next step |
| --- | --- | --- |
| `unknown` or `missing` | Any | Stop here. Recovery requires a verified running VM. Seek operator assistance. |
| `unresolved-…` | Any | Stop here. A pending operation may still take effect. Confirmation can't cancel it. |
| `running` | One or more | Exit the live sessions normally and check again. |
| `running` | `0` | You don't need recovery. Use `sbx stop ID` only if you want to stop the VM and its jobs. |
| `running` | `?` or `unknown` | Continue to step 2 only if no live launchers remain and you accept stopping unseen jobs. |
| `stopped` | `0` | Reopen the disk with the original launch command. |
| `stopped` | Any other count | Don't attempt recovery. Preserve the state records and seek operator assistance. |

If the error is about trust, shares, or a changed network policy, [check the relevant setting](../reference/setting-lifetimes.md) instead. Recovery doesn't change those settings.

## 2. Confirm the stop

Recovery requires a running VM, at least one recorded uncertain session, and no live session leases.

Confirmation requires a terminal (TTY) on stdin. Keep stderr attached to the terminal so you can see the preview and prompt. If you can't verify the target, don't confirm.

```sh
sbx stop --recover ID
```

Check the preview. Type the **full ID** shown at the prompt only if it identifies the intended disk. A short ID isn't enough to confirm.

After you confirm, the launcher rechecks the target and verifies that each uncertain session has a matching guest start marker. A marker indicates delivery, not completion. Other processes running as the guest user can interfere with markers. See [why an exit can be uncertain](../explanations/session-lifecycle.md#why-an-exit-can-be-uncertain).

## 3. Verify the result

Run `sbx ls` again. After successful recovery, expect the same disk ID, `stopped`, and `0` sessions. Repeat the original launch command on the Mac to start a new session on that disk.

If a live launcher blocks recovery, close it normally. If ownership, request delivery, or a pending operation can't be verified, preserve `~/.sandbox/state` and seek operator assistance. Don't delete locks, edit records, or force removal.
