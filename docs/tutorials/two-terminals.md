# Use one Workspace from two terminals

Open two Ubuntu shells for one project. You’ll see what they share, try a separate guest home in the same Workspace, then check which files disappear when the last shell closes.

## Before you start

Install the [current CLI and matching helpers](../how-tos/install.md) and [check the VM init image](../how-tos/install.md#check-the-vm-init-image). From the [source checkout](../how-tos/install.md#run-from-a-checkout), substitute `uv run --locked sbx` for `sbx` and run Mac commands from the trusted checkout root. The first launch may start Apple Container, install a kernel, build Images and prepare a disk cache.

Choose a trusted writable test project with no secrets or running Workspace. Replace `~/Projects/example` with its path. **Both guest shells can change or delete original Mac files.** Don’t share the `sbx` checkout. Review `.sbx/config.yaml` and [what else the guest can access](../explanations/host-access.md). Use the builtin `ubuntu` Image with no extra mounts or custom shell setup. Keep the settings unchanged.

Use Mac terminal tabs **A** and **B** for the shells. Open tab **C** at a Mac prompt for inspection. If asked to restart, cancel and [review what changed](../reference/setting-lifetimes.md#review-changes-to-a-running-workspace). Restarting ends every Process. If `PROCESSES` shows `?`, [check recovery](../how-tos/recover-a-workspace.md) before continuing.

## 1. Open the first shell

1. **A · Mac** — Open Ubuntu:

   ```sh
   sbx ubuntu -w ~/Projects/example
   ```

2. **A · Guest** — Run `pwd` and `id -un`. Expect `/workspace` and `sandbox`. Create a temporary guest-only file, print its path and change directories:

   ```sh
   marker=$(mktemp "$HOME/demo.XXXXXXXX")
   printf '%s\n' "$marker"
   cd /tmp
   ```

   Keep A open. Note the printed path under `/home/sandbox`.

3. **C · Mac** — Run `sbx ls`. Find the project with `STATE` `running`, `ENVIRONMENTS` `1` and `PROCESSES` `1`. Use that row’s `ID` for the following checks.

## 2. Join from another terminal

1. **B · Mac** — Open Bash in the same Image:

   ```sh
   sbx shell ubuntu -w ~/Projects/example
   ```

2. **B · Guest** — Run `pwd`. Expect `/workspace`, not `/tmp`. Replace `MARKER` with the full path from A and run `ls MARKER`. Expect to see the file. The two Processes have separate working directories and shell variables but share a guest home.
3. **C · Mac** — Run `sbx ls ID`. Expect one `shared` Environment with two Processes. Run [`sbx ps ID`](../how-tos/manage-disks.md#find-the-terminals-using-a-workspace). Expect two `running` rows with the same Environment but different Process IDs and Mac terminals.

## 3. Try an isolated shell

**Exiting a shell ends its own background jobs.** Wait for any work you need to finish first.

1. **B · Guest** — Run `exit`. In C, `sbx ls ID` should show one Process. A still has the file.
2. **B · Mac** — Start a fresh Environment:

   ```sh
   sbx shell ubuntu -i -w ~/Projects/example
   ```

3. **B · Guest** — Run `ls MARKER` with the same full path. Expect a missing-file error. The isolated guest home doesn’t include A’s changes. You still share `/workspace`, guest `localhost` and applicable host mounts.
4. **C · Mac** — Run `sbx ls ID`. Expect two Environments, `shared` and `isolated`, each with one Process.
5. **A · Guest** — Run `exit`. A’s Environment ends and its guest writes are discarded. In C, `sbx ls ID` should now show just the isolated Environment.
6. **B · Guest** — Run `exit`. After successful cleanup, run `sbx ls` in C. Expect the original ID to be gone.

## 4. Reopen the project

1. **A · Mac** — Run `sbx ubuntu -w ~/Projects/example` again.
2. **A · Guest** — Run `ls MARKER` with the original full path. Expect a missing-file error. A new Environment doesn’t inherit the guest home, even for the same Image.
3. **C · Mac** — Run `sbx ls`. Expect a new Workspace ID and one Process. Run `exit` in A to finish.

See [how Processes share a Workspace](../explanations/workspace-lifecycle.md) for the lifetime of project files, credentials and background jobs, or [define tools for future runs](../how-tos/build-an-image.md).
