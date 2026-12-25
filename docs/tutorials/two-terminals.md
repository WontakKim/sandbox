# Use one sandbox from two terminals

Open two Ubuntu shells for the same project. You'll see two sessions on one disk, watch one shell keep running when the other exits, and reopen the disk after the VM stops.

## Before you start

Use the [current CLI and matching helpers](../how-tos/install.md) on your Mac. From a [source checkout](../how-tos/install.md#run-from-a-checkout), replace `sbx` with `uv run --locked sbx` and run Mac commands from the launcher checkout. The first launch may start Apple Container, install a kernel, and download and build images.

The examples assume the packaged `ubuntu` image opens Bash in `/workspace` and that shell startup scripts don't change directories.

Choose an existing project without secrets or active sessions. Replace `~/Projects/example` with that directory throughout. **Both shells can change the original Mac files.** Don't share the launcher checkout. Review [what else the guest can access](../explanations/host-access.md) before starting.

Open three Mac terminal tabs. Use A and B for guest shells. Keep C at the Mac prompt for every `sbx ls` check so you can inspect the VM without closing either shell.

## 1. Open the first shell

In A, run:

```sh
sbx ubuntu ~/Projects/example
```

In the guest, change directories and leave the shell open:

```sh
cd /tmp
pwd
```

Expect `/tmp`. In C, run `sbx ls`. Several `ubuntu` disks can share your project path. Find the row showing `running` and `1` session for that project. Note its ID and follow that ID in every subsequent check.

If `SESSIONS` shows `?` for the disk you're using, [check for an uncertain session](../how-tos/recover-a-session.md) before continuing.

## 2. Join from another terminal

In B, run the same command from the Mac:

```sh
sbx ubuntu ~/Projects/example
```

Run `pwd` in B. Expect `/workspace`, not `/tmp`. Each shell has its own working directory. Run `sbx ls` in C. The same disk should now show `2` sessions, not two separate disks.

## 3. Exit one shell at a time

**The last exit stops the VM, including background jobs.** Leave B open until any jobs you need have finished.

1. Run `exit` in A. Run `sbx ls` in C. Expect `running` and `1` session. Run `pwd` in B to confirm the second shell still works.
2. Run `exit` in B. Run `sbx ls` in C again. Expect `stopped` and `0` sessions.

## 4. Reopen the project

Repeat the original launch command in A. Run `pwd` in A and `sbx ls` in C. The disk ID should match step 1, but `pwd` now prints `/workspace`. You've started a new process on the retained disk.

Compare the row in C with the full sequence:

| Action | `STATE` | `SESSIONS` |
| --- | --- | --- |
| Open A | `running` | `1` |
| Open B | `running` | `2` |
| Exit A | `running` | `1` |
| Exit B | `stopped` | `0` |
| Reopen A with the same command | `running` | `1` |

Run `exit` in A to stop the VM again. You can [keep or discard the disk](../how-tos/manage-disks.md) or learn [how sessions share a VM](../explanations/session-lifecycle.md).
