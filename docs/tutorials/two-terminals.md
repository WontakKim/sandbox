# Use one sandbox from two terminals

Open two Bash shells in the same Ubuntu VM. You'll see that exiting one shell leaves the other running, and that reopening the project after the last exit keeps the disk ID.

## Before you start

Use the [current CLI and matching helpers](../../README.md#choose-an-installation) on your Mac. If you run from source, use `uv run --locked sbx` in place of `sbx` from the trusted launcher checkout. The first launch may start Apple Container, install a kernel, and download and build images.

Choose an existing project directory without secrets or other active sessions. Replace `~/Projects/example` with that directory throughout. **The guest can change the original files.** Don't share the launcher checkout. Review [what else the guest can access](../explanations/host-access.md) before starting.

Open three terminal tabs on the Mac. Use A and B for guest shells. Keep C at the Mac prompt for every `sbx ls` check, including when both shells are open.

## 1. Open the first shell

In Mac terminal A, run:

```sh
sbx ubuntu ~/Projects/example
```

In the guest, change directories and leave the shell open:

```sh
cd /tmp
pwd
```

Expect `/tmp`. In C, run `sbx ls`. Find the `ubuntu` row for your project and note its ID. It should show `running` and `1` session.

If `SESSIONS` shows `?` at any step, [check for an uncertain session](../how-tos/recover-a-session.md) before continuing.

## 2. Join from another terminal

In Mac terminal B, run the same launch command:

```sh
sbx ubuntu ~/Projects/example
```

Run `pwd` in B. Expect `/workspace`, not `/tmp`. Each shell has its own working directory. Run `sbx ls` in C. The same row should now show `2` sessions, not two separate disks.

## 3. Exit one shell at a time

**The last exit stops the VM, including background jobs.** Leave B open until those jobs finish. Run `sbx ls` in C after each exit, before continuing.

1. Run `exit` in A. In C, check for `running` and `1` session. Run `pwd` in B to confirm the second shell still works.
2. Run `exit` in B. In C, check for `stopped` and `0` sessions.

## 4. Reopen the project

Repeat the launch command in A. Run `pwd` in A and `sbx ls` in C. The disk ID should match step 1, but `pwd` now prints `/workspace`. You started a new process on the retained disk.

Compare your observations in C with the full sequence:

| Action | `STATE` | `SESSIONS` |
| --- | --- | --- |
| Open A | `running` | `1` |
| Open B | `running` | `2` |
| Exit A | `running` | `1` |
| Exit B | `stopped` | `0` |
| Reopen A with the same command | `running` | `1` |

When you're done, run `exit` in A to stop the VM again.

To understand why both shells shared one disk, see [How sessions share a VM](../explanations/session-lifecycle.md).
