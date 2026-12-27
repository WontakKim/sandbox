# How sessions share a VM

Launching the same persistent sandbox from a second terminal attaches a new shell to the running VM instead of starting another one. Both shells can reach the same servers on guest `localhost`, and exiting one shell leaves the other running.

| What a launch uses | What happens when a shell exits |
| --- | --- |
| **Session** — one terminal's guest command, working directory, environment, and exit status | That guest process ends. A later session starts a new process rather than reattaching or resuming an agent conversation. |
| **VM** — the running Linux system, its services, [network settings](../reference/setting-lifetimes.md#running-vm), and background jobs | A normal exit leaves other sessions running. The last confirmed exit stops the VM, including background jobs. A [forced stop](../how-tos/manage-disks.md#stop-an-active-vm) ends them all at once. |
| **Persistent disk** — the guest filesystem, including `/home/sandbox` and saved credentials | Stopping the VM preserves the disk. The next matching launch starts a fresh process on the same filesystem. |

Every shell runs as `sandbox` and sees the same guest files. Your [Mac workspace](host-access.md#files-and-credentials) is a separate live read-write mount, so even VMs with different persistent disks can modify the same project files.

## Disk selection

A persistent launch looks up its disk using four inputs: the image name, the resolved workspace path, workspace access (currently always read-write), and whether configuration is enabled. Passing an explicit image overrides [`default_image`](../reference/configuration.md#defaults-and-precedence); if neither is set, `sbx` selects `ubuntu`.

Starting from `sbx ubuntu -w ~/Projects/example`, here's how each change affects the next launch:

| Change | Result |
| --- | --- |
| Use a symlink to the same directory | The resolved path selects the same disk. |
| Replace the directory at that path | If the directory's device or inode differs, `sbx` refuses to launch instead of attaching the replacement directory. |
| Choose `codex` | `codex` gets its own persistent disk and guest home. Use separate copies of the project if you need independent workspace edits. |
| Add `--no-config` | `sbx` selects a separate disk even when the config file is empty, and skips configured network restrictions. |
| Add `-e` or `--ephemeral` | Each launch starts a fresh VM that `sbx` tries to remove on exit, leaving the persistent disk untouched. |

Matching a disk record isn't enough to reuse it. Before joining or restarting a VM, `sbx` verifies the workspace directory's device and inode, VM ownership labels, [image generation](image-generations.md), host mounts, and network compatibility against its records. [Changed settings](../reference/setting-lifetimes.md) can block a join or restart. Before opening each session, `sbx` also checks that `/workspace/.sbx` is mounted read-only in the guest. You can still [manage incompatible disks by ID](../how-tos/manage-disks.md#reopen-a-retained-disk), including disks created without this protection.

## Concurrent launches and exits

`sbx` coordinates concurrent terminals with two kinds of locks. A short-lived project lock ensures only one launcher updates a project's session records at a time, while each active launcher holds its own **lease** lock for the lifetime of its session.

If two terminals request the same new persistent disk at once, only one launcher creates it. The other launcher discovers the disk either on its initial lookup or when it rechecks during setup, and verifies the disk before joining.

When a new session arrives as the last active session exits, order determines what happens:

- If the new session registers before the stop begins, the VM stays running.
- If the stop has already begun, the new launcher waits and restarts the VM on the same disk only after the stop is confirmed.

An [unresolved `create`, `start`, `stop`, or `delete` request](../how-tos/manage-disks.md#decide-what-to-do) blocks reuse even if the VM appears to be running or stopped, because the pending request could still take effect.

## Why an exit can be uncertain

A guest command can exit with status `1`, and Apple Container can also return `1` when the connection fails. From that exit code alone, the host can't tell whether the command actually finished.

To remove that ambiguity in persistent sessions, a guest observer writes the command's exit status to a session-specific **receipt**. `sbx` accepts that exit status only when `container exec` completes cleanly and the receipt is valid and matches the session. A **start marker** indicates only that the guest received the launch request, not that the command finished.

If a launcher process disappears unexpectedly, its lease can end while its session record remains, leaving an uncertain session. A stop request sent before a launcher disappears can also take effect afterward. Because those cases need different responses, [check the VM state and session count before recovering](../how-tos/recover-a-session.md).

To see the normal lifecycle in practice, [open two terminals on one project](../tutorials/two-terminals.md).
