# Use one sandbox from two terminals

Open two Ubuntu shells for the same project to see how `sbx` shares a single VM. You'll attach two sessions to one persistent disk, watch the second shell keep running after the first exits, and reopen the same disk after the VM stops.

## Before you start

Install the [current CLI and matching helpers](../how-tos/install.md) on your Mac. If you're running from a [source checkout](../how-tos/install.md#run-from-a-checkout), replace `sbx` with `uv run --locked sbx` and run all Mac commands from the `sbx` checkout root. On first launch, `sbx` may start Apple Container, install a kernel, and download and build images.

Choose an existing project directory that has no secrets or active sessions, and replace `~/Projects/example` with its path throughout this tutorial. **Both guest shells can modify or delete your original Mac files.** Don't share the `sbx` checkout, and review [what else the guest can access](../explanations/host-access.md) before starting.

These steps assume the packaged `ubuntu` image starts Bash in `/workspace` and that your shell startup scripts don't change directories.

Open three Mac terminal tabs:

- **Tab A** and **Tab B** for your two guest shells.
- **Tab C** at the Mac prompt for every `sbx ls` check, so you can inspect the VM without closing either shell.

## 1. Open the first shell

1. **A · Mac** — Launch an Ubuntu shell:

   ```sh
   sbx ubuntu -w ~/Projects/example
   ```

2. **A · Guest** — Change to `/tmp` and leave the shell open:

   ```sh
   cd /tmp
   ```

   Run `pwd` in **A · Guest** and expect `/tmp`.

3. **C · Mac** — Inspect your persistent disks:

   ```sh
   sbx ls
   ```

   Because one project path can have more than one `ubuntu` disk (for example, a configured disk and a `--no-config` disk), find the row for your project showing `STATE` `running` and `SESSIONS` `1`. Note its `ID` and follow that same `ID` in every later check.

If `SESSIONS` shows `?` for the disk you're using, [check for an uncertain session](../how-tos/recover-a-session.md) before continuing.

## 2. Join from another terminal

1. **B · Mac** — Run the same launch command:

   ```sh
   sbx ubuntu -w ~/Projects/example
   ```

   On a terminal, the startup progress may show `Reused` because tab B joins the running VM instead of starting a new one.

2. **B · Guest** — Print the working directory:

   ```sh
   pwd
   ```

   Expect `/workspace`, not `/tmp`. Both shells share one VM and disk, but each session has its own working directory and shell process.

3. **C · Mac** — Run `sbx ls` again. The same disk ID should now show `STATE` `running` and `SESSIONS` `2`, rather than two separate disks.

## 3. Exit one shell at a time

**The last confirmed exit stops the VM, including any background jobs.** Keep tab B open until any work you need has finished.

1. **A · Guest** — Exit the first shell:

   ```sh
   exit
   ```

   On a terminal, the exit progress may show `Detached` because another session is still active.

2. **C · Mac** — Run `sbx ls`. Expect the same disk ID with `STATE` `running` and `SESSIONS` `1`.

3. **B · Guest** — Run `pwd` to confirm the second shell is still active in `/workspace`.

4. **B · Guest** — Exit the remaining shell:

   ```sh
   exit
   ```

   Because this is the last session, the exit progress may show `Stopped`.

5. **C · Mac** — Run `sbx ls`. Expect the same disk ID with `STATE` `stopped` and `SESSIONS` `0`.

## 4. Reopen the project

1. **A · Mac** — Run the original launch command again:

   ```sh
   sbx ubuntu -w ~/Projects/example
   ```

2. **A · Guest** — Run `pwd`. Expect `/workspace` rather than `/tmp`—you started a fresh shell process on the retained disk rather than resuming the earlier shell.

3. **C · Mac** — Run `sbx ls`. Expect the same disk ID from step 1, now back to `STATE` `running` and `SESSIONS` `1`.

Compare the row in tab C against the full sequence:

| Action | `STATE` | `SESSIONS` |
| --- | --- | --- |
| Open A | `running` | `1` |
| Open B | `running` | `2` |
| Exit A | `running` | `1` |
| Exit B | `stopped` | `0` |
| Reopen A with the same command | `running` | `1` |

Run `exit` in **A · Guest** to stop the VM again. From here, you can [keep or discard the disk](../how-tos/manage-disks.md) or read [how sessions share a VM](../explanations/session-lifecycle.md).
