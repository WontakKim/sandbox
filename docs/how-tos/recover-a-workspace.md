# Recover after losing a terminal

If a terminal or launcher disappears, first check whether `sbx` has already cleaned up its foreground Process. A verified loss can end that Process and its descendants while other Processes keep running. A quiet terminal or broken connection alone [doesn’t prove that the owner is gone](../explanations/workspace-lifecycle.md#why-an-exit-can-be-uncertain).

**Recovery is for finishing cleanup, not retrieving a guest home or resuming a command.** In a running Workspace, `sbx stop --force ID` can end all Processes, their descendants and unseen jobs in every Environment. Save everyone’s work first. Stopping discards guest-only changes, not edits already made to mounted Mac files.

If a launcher says it’s waiting for the disk lock to check Process status, let it retry. A busy lock doesn’t mean the command ended or the launcher was lost. Interrupting can end your Process and its background jobs. If you leave the wait, check the Workspace in another Mac terminal. Don’t remove the lock.

## 1. Identify the Workspace

Run `sbx ls` on your Mac. From a [source checkout](install.md#run-from-a-checkout), replace `sbx` with `uv run --locked sbx` and run commands from the trusted checkout root. Match the [Workspace path and ID](manage-disks.md#identify-the-workspace). Don’t filter to running Workspaces. Check the exit status: a busy lock or invalid state can leave partial output.

If the command succeeds and the original ID is gone, there’s no listed run to recover. Otherwise, substitute that Workspace `ID` below:

```sh
sbx ls ID
sbx ps ID
```

Read `STATE`, `PROCESSES` and diagnostics. Check [Mac terminals](manage-disks.md#find-the-terminals-using-a-workspace) for live peers. `lost` confirms launcher loss, not guest exit. A `?` count or `unknown` Process isn’t proof of an idle VM.

| Workspace state | Next step |
| --- | --- |
| `running` | Let live commands finish normally. Recheck after their launchers exit. |
| `recovery` | Check whether cleanup is still in progress. With `0` Processes and no work to preserve, try `sbx stop ID`. With uncertain activity, verify launcher loss before attempting a forced stop. |
| `stale` | The recorded VM is stopped or absent. After all launchers exit, a confirmed forced stop can clear verified stale state. |
| `unresolved-create`, `unresolved-start`, `unresolved-admit`, `unresolved-stop`, `unresolved-delete` | A VM operation is incomplete. After the launcher exits, recovery can check the recorded run. `delete` concerns the VM. |
| `unresolved-bootstrap`, `unresolved-ensure`, `unresolved-prepare`, `unresolved-release`, `unresolved-clean`, `unresolved-retire`, `unresolved-shutdown` | A guest request may still take effect. Recovery needs the original operation’s verified result. Timeout or an apparently empty VM isn’t enough. |
| `unresolved-remove` | Runtime disk cleanup was interrupted. Try `sbx stop ID` to finish verified cleanup. |
| `unresolved-provision`, `unknown` or `missing` | Don’t assume the disk was never created or the VM is gone. Preserve state and seek operator assistance if the diagnostic can’t be resolved. |

If the error concerns trust, shares or network policy and no operation is pending, [check when settings take effect](../reference/setting-lifetimes.md). Recovery doesn’t change those settings.

## 2. Confirm the stop

A recovery attempt may start Apple Container services or install a missing kernel. `sbx` must verify disk identity, attachment and the VM or its absence. For example, `unresolved-create` requires the recorded VM to exist and be stopped. An absent VM can’t rule out a pending create, even after you restore a missing [init image](install.md#check-the-vm-init-image).

To recover lost launchers, `sbx` must verify that **every** remaining Process has lost its launcher lease. Unknown ownership or a mix of live and lost launchers blocks recovery. If every launcher is live, the same command can [stop the entire active Workspace](manage-disks.md#stop-an-active-workspace).

Only if you accept ending all remaining work, run the following with stdin and stderr attached to a Mac terminal:

```sh
sbx stop --force ID
```

Check the Workspace, Images, trust modes and Process count. A recorded count doesn’t prove those jobs are running. For a stopped or absent VM the prompt can ask to clear stale state instead. Press Enter to cancel or `y` to confirm the displayed action. `sbx` rechecks the target and ownership before proceeding.

## 3. Verify the result

Run `sbx ls` again. After successful cleanup the original ID should be absent. A fresh launch starts new Environments with fresh access checks.

If uncertainty persists, keep `~/.sbx/state` and `~/.sbx/runtime` intact and seek operator assistance. Don’t delete locks, edit records, repeat the guest request by hand or try to release the disk with cache pruning.
