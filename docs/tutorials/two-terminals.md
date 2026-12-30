# Use one sandbox from two terminals

Open two Ubuntu shells for the same project. You’ll see two foreground Processes share one Container, exit one without interrupting the other, and reopen the same writable Snapshot after the VM stops.

## Before you start

Install the [current CLI and matching helpers](../how-tos/install.md) and [check the VM init image](../how-tos/install.md#check-the-vm-init-image) on your Mac. From a [source checkout](../how-tos/install.md#run-from-a-checkout), replace `sbx` with `uv run --locked sbx` and run Mac commands from the trusted `sbx` checkout root. On first launch, `sbx` may start Apple Container, install a kernel, and download and build images.

Choose a trusted, writable project directory without secrets or a running VM. Replace `~/Projects/example` with its path throughout this tutorial. **Both guest shells can modify or delete your original Mac files.** Don’t share the `sbx` checkout. Review `.sbx/config.yaml` and [what else the guest can access](../explanations/host-access.md) before starting. Leave the settings unchanged during the exercise.

These steps assume the packaged `ubuntu` image starts Bash in `/workspace` and that your shell startup scripts don't change directories.

Open three Mac terminal tabs:

- **Tab A** and **Tab B** for your two guest shells.
- **Tab C** at the Mac prompt for `sbx ls` and `sbx ps` checks, so you can inspect the VM without closing either shell.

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

   Find your Workspace’s row with `STATE` `running` and `PROCESSES` `1`. Note the `ID` and follow that row throughout. To check the Image, run `sbx ls ID` with the displayed ID. The `ubuntu` slot with `TRUST` `host` or `off` should have one Process.

If `PROCESSES` shows `?`, [check whether recovery is safe](../how-tos/recover-a-workspace.md) before continuing.

## 2. Join from another terminal

1. **B · Mac** — Run the same launch command:

   ```sh
   sbx ubuntu -w ~/Projects/example
   ```

   Startup progress may show `Reused` because tab B joins the running VM instead of starting a new one. If you’re asked to restart, cancel and [review what changed](../reference/setting-lifetimes.md#review-changes-to-a-running-vm). Restarting would end tab A’s Process.

2. **B · Guest** — Print the working directory:

   ```sh
   pwd
   ```

   Expect `/workspace`, not `/tmp`. The two shells share the same guest home and filesystem but have separate working directories.

3. **C · Mac** — Run `sbx ls` again. The same row should now show `running` and `2`, not two separate disks. Run [`sbx ps ID`](../how-tos/manage-disks.md#find-the-terminals-using-a-workspace). Expect two `running` rows with the same Workspace ID but different Process IDs and Mac terminals.

## 3. Exit one shell at a time

**Exiting either shell ends its own background jobs**, even while the other shell is open. Wait for any work you need in that shell to finish first.

1. **A · Guest** — Exit the first shell:

   ```sh
   exit
   ```

   Exit progress may show `Detached` because another Process remains. You can’t reconnect to the exited shell.

2. **C · Mac** — Run `sbx ls`. Expect `running` and `1`.

3. **B · Guest** — Run `pwd` to confirm the second shell is still active in `/workspace`.

4. **B · Guest** — Exit the remaining shell:

   ```sh
   exit
   ```

   This is the last Process in the only active Container, so exit progress may show `Stopped`.

5. **C · Mac** — Run `sbx ls`. After cleanup, expect `stopped` and `0` for that ID.

## 4. Reopen the project

1. **A · Mac** — Run the original launch command again:

   ```sh
   sbx ubuntu -w ~/Projects/example
   ```

2. **A · Guest** — Run `pwd`. Expect `/workspace` rather than `/tmp`—you started a fresh shell on the retained Snapshot instead of resuming the earlier shell.

3. **C · Mac** — Run `sbx ls`. Expect the original Workspace row, now back to `running` and `1`.

Compare the row in tab C against the full sequence:

| Action | `STATE` | `PROCESSES` |
| --- | --- | --- |
| Open A | `running` | `1` |
| Open B | `running` | `2` |
| Exit A | `running` | `1` |
| Exit B | `stopped` | `0` |
| Reopen A with the same command | `running` | `1` |

Run `exit` in **A · Guest** to stop the VM again. From here, you can [keep or discard the disk](../how-tos/manage-disks.md) or read [how Processes share a VM](../explanations/workspace-lifecycle.md).
