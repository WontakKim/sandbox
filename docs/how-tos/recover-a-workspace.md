# Recover after losing a terminal

First determine whether the command is still running or has already changed your project. **Don't repeat a command just because the connection broke.** A lost reply doesn't prove failure. `sbx` doesn't automatically replay an uncertain execution.

Losing a launcher can end its Process and descendants while other commands keep running. Recovery finishes verified cleanup; it doesn't reconnect a terminal, restore a guest home or undo Mac writes.

## 1. Identify the Workspace

On the Mac, use the same account and home directory as the original launch. Run `sbx ls` without `--running`. Match the [project path and Workspace ID](manage-disks.md#identify-the-workspace). If a row remains, replace `ID` below with that Workspace ID, not a Process ID:

```sh
sbx ls ID
sbx ps ID
```

Check exit status and diagnostics. Inspection can itself finish recovery after the Host exits. A successful unfiltered listing without the project means there's no listed run to recover. It doesn't tell you whether a command completed. Check resulting files and any external effects independently.

| What you see | Next step |
| --- | --- |
| `starting` or `stopping` | Check other terminals for pending launches or prompts. Allow setup or cleanup to finish, then recheck. |
| `running` | Identify live peers. Let them exit normally if possible. Even a zero count can omit pending work. |
| `recovery required` | Normal status or cleanup couldn't be confirmed. Preserve state and verify whether any work is still active. Don't infer that the disk is detached. |
| `cannot verify processes` or `workspace inventory incomplete` | Treat activity as unknown. Check unfiltered `sbx ls`, paths, ownership and permissions. Don't use a missing Process row as proof of exit. |

For `command result not confirmed`, check `sbx ps` and the operation's effects. For an unconfirmed operation or acknowledgement, also check `sbx ls` and `sbx images`. The Host can query and record Guest results, but a saved result and its acknowledgement are distinct. Don't assume it's safe to retry a non-repeatable operation.

## 2. Confirm the stop

**Save everyone's work first.** A stop can discard temporary homes and unshared files. If no active work remains but cleanup is pending, try `sbx stop ID`. An active Host refuses a normal stop. If the owner can't be reached, `sbx` checks ownership and shutdown before recovering resources. A timeout or socket failure alone isn't enough.

[Confirm a forced stop](manage-disks.md#stop-an-active-workspace) only if you accept ending all commands, descendants and pending launches. Read each ID, project path and proposed action. Press Enter to cancel. Force doesn't authorize deletion of an unidentified disk.

## 3. Verify the result

Run `sbx ls` again. After cleanup the row should disappear. A later run of the same directory can have the same Workspace ID. If work remains, recheck `sbx ps` and other terminals before taking further action.

If recovery still can't verify the owner, disk identity or detachment, keep `~/.sbx/state` and `~/.sbx/runtime` intact. Preserve diagnostics privately and seek operator assistance. Don't kill a process based on a PID alone, remove locks, edit records, attach disks or use cache pruning for Workspace recovery.
