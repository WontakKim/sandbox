# Recover after losing a terminal

If a terminal or launcher disappears, first check whether `sbx` has already cleaned up its foreground Process. A verified loss can end that Process and its descendants while other Processes keep running. A quiet terminal or broken connection alone [doesn’t prove that the owner is gone](../explanations/workspace-lifecycle.md#why-an-exit-can-be-uncertain).

**On a running VM, `sbx stop --force ID` ends all Processes and their descendants and may kill unseen jobs in any Container.** Save everyone’s work first. The command keeps the guest disk and its Snapshots but can’t restore unsaved work, a terminal, or a command. Never use `sbx rm` for recovery: it deletes every Snapshot on the disk.

## 1. Identify the disk

Run these commands on your Mac. From a [source checkout](install.md#run-from-a-checkout), replace `sbx` with `uv run --locked sbx` and run commands from the trusted `sbx` checkout root.

```sh
sbx ls
```

Match the [Workspace and disk ID](manage-disks.md#identify-the-disk). Read `STATE` and diagnostics, then check the VM total under `PROCESSES`. A `?` means the count is uncertain, not that every launcher is gone. Run `sbx ls ID` for counts by Image and mode.

Run [`sbx ps ID`](manage-disks.md#find-the-terminals-using-a-workspace) to identify recorded Processes and Mac terminals. `lost` confirms launcher loss, not guest exit. If you see `unknown` or the command fails, don’t assume the VM is idle or that the list is complete.

| What you see | Next step |
| --- | --- |
| `stopped`, count `0`, monitor cleanup incomplete | [Recheck cleanup](manage-disks.md#decide-what-to-do) with `sbx stop ID` before reopening. |
| `stopped`, count `0`, no diagnostics | No recovery needed. [Reopen the retained slot](manage-disks.md#reopen-a-retained-disk). |
| `running`, count known | Let live commands finish normally. If the count is `0` and any remaining jobs can end, [stop the idle VM](manage-disks.md#stop-an-idle-vm). |
| `running` with an uncertain count | Check other terminals. Continue only after all launchers have exited and you accept stopping unseen jobs. |
| `stale` | The recorded VM is stopped or absent. Once all launchers have exited, check whether you can clear the run with `sbx stop -f ID`. |
| `unknown` or `missing` | Read the diagnostic. If the disk is missing or ownership can’t be verified, stop here. |
| `unresolved-create`, `unresolved-start`, `unresolved-admit`, `unresolved-stop`, `unresolved-delete` | A VM operation is incomplete. After the launcher exits, recovery can check the recorded run. `delete` means VM retirement, not disk removal. |
| `unresolved-bootstrap`, `unresolved-ensure`, `unresolved-prepare`, `unresolved-release`, `unresolved-clean`, `unresolved-retire`, `unresolved-shutdown` | A guest request may still take effect. `sbx` needs the original operation’s verified reply. An apparently empty VM or a timeout isn’t enough. |
| `unresolved-provision` or `unresolved-remove` | Recovery can’t resolve disk creation or removal. See [disk management](manage-disks.md#decide-what-to-do). |

If a launcher holds a lock, `sbx ls` can fail or skip a Workspace and exit nonzero. Recovery can wait or fail. **Don’t delete lock files.** If the check stays blocked or the disk, ownership or request outcome can’t be verified, preserve `~/.sbx/state` in place and seek operator assistance.

If the launch error concerns trust, shares, or network policy and no operation is pending, [check when settings take effect](../reference/setting-lifetimes.md). Recovery doesn’t change those settings.

## 2. Confirm the stop

A recovery attempt may start Apple Container services or install a missing kernel. It requires a recorded VM run. `sbx` must verify the disk, its attachment, and the VM or its absence. If every launcher is live, the same command can [stop the active VM](manage-disks.md#stop-an-active-vm). To recover lost launchers, `sbx` must verify that every remaining Process has lost its launcher lease. **Unknown ownership or a mix of live and lost launchers blocks the stop.** Before cleaning up recorded Processes on a running VM, `sbx` also checks the guest inventory and Process status.

For an interrupted VM create, start, stop, or delete request, the observed state must confirm the requested effect. For example, `unresolved-create` requires the recorded VM to exist and be stopped. An absent VM can’t rule out a pending create, even after you restore a missing [init image](install.md#check-the-vm-init-image) or share.

If you accept ending all remaining work, run the command in a Mac terminal with stdin and stderr attached. Substitute the disk `ID` from `sbx ls`:

```sh
sbx stop --force ID
```

Check the Workspace, Images, trust modes, and Process count. A recorded count doesn’t prove those Processes are still running. If the VM is already stopped or absent, the prompt asks to clear stale run state instead of stopping jobs. Answer `y` to confirm the displayed action or press Enter to cancel. `sbx` rechecks the target and ownership before proceeding.

## 3. Verify the result

Run `sbx ls` again. Check that the command succeeds. Expect the row for the original ID to show `STATE` `stopped` and `PROCESSES` `0` before you [reopen a retained slot](manage-disks.md#reopen-a-retained-disk). Recovery doesn’t infer approval for unverified mounts.

If some launchers are still live, exit their commands normally. If uncertainty persists, keep the disk and state intact. Don’t edit records, repeat the original request by hand, or force removal.
