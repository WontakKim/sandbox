# How Processes share a VM

Open two shells in the same project and each starts in `/workspace`, even if you changed directories in the first shell. They can reach each other’s servers on guest `localhost`. Whether they also share a guest home depends on the Image and configuration mode.

| What you choose | What you share |
| --- | --- |
| **Workspace** — the resolved Mac directory selected with `-w` or the current directory | One persistent data disk and at most one running VM. All Images in that VM share the [network and ports](../reference/setting-lifetimes.md#running-vm). |
| **Image** — a named build such as `ubuntu` or `codex` | Each Image name has a slot on the disk for each mode you use: configured or `--no-config`. Each slot pins an [image generation](image-generations.md) and keeps its own writable **Snapshot**, including `/home/sandbox`. |
| **Container** — the running environment for one slot | Processes using the same Image and mode share its guest files, saved credentials and eligible mounts. Different Images run in separate Containers in the same VM. Only one configuration mode can run at a time. |
| **Process** — one foreground command started by `sbx` | Each launch has its own terminal I/O, working directory, [arguments and environment](../reference/setting-lifetimes.md#new-process), exit status and descendants. A new launch never reattaches to an earlier Process. |

The [Mac workspace](host-access.md#files-and-credentials) is a live read-write mount, **not part of the Snapshot**. Even a different Image or disposable VM can change those same files. Only `/workspace/.sbx` is mounted read-only within the workspace.

## Disk selection

Starting from `sbx ubuntu -w ~/Projects/example`, here’s how each change affects the next launch:

| Change | Result |
| --- | --- |
| Use a symlink to the same directory | The resolved path selects the same disk. |
| Replace the directory at that path | If the device or inode differs, `sbx` refuses to use the replacement. |
| Choose `codex` | Use the Codex slot on the same disk. If Codex needs additional mounts, [review the changes](../reference/setting-lifetimes.md#review-changes-to-a-running-vm). |
| Add `--no-config` | Use another Ubuntu slot on the same disk, even with empty config files. Switching modes on a running VM requires a confirmed restart. This mode skips configured network restrictions. |
| Add `-e` or `--ephemeral` | Start a separate disposable VM. It doesn’t use the persistent disk or join the running VM. `sbx` tries to remove it on exit. |

The first persistent launch creates a private ext4 data disk. Each boot starts a VM from a verified managed Ubuntu image, called the **anchor**, and attaches the disk as storage. Your command runs as `sandbox` in the selected Image’s Container, not in the anchor. Stopping the VM keeps every Snapshot. Only confirmed [disk removal](../how-tos/manage-disks.md#remove-a-stopped-disk) deletes them all.

## Concurrent launches and exits

`sbx` serializes changes to a Workspace and checks the disk’s identity and attachment before reuse. Two launches that race to create the same Workspace don’t get independent disks. A new launch can join a verified running VM or start a new one after the previous VM releases the disk.

**Keep a server’s owning Process open while you need the server.** When the foreground command exits, `sbx` cleans up its descendants, including background jobs, even if another shell is still open. Other Processes keep running. After confirmed cleanup of the last Process in a Container, `sbx` retires that Container. When the last Container is gone, `sbx` normally stops and removes the VM.

## Why an exit can be uncertain

Each Mac launcher owns one Process and its terminal I/O. It holds a private lock, called a lease, for that Process. A separate monitor checks ownership and the guest command’s status. `sbx` uses the guest’s exit status, not the terminal connection’s return code. A child holding the output open doesn’t keep the foreground command alive.

A verified launcher loss or terminal hangup can trigger cleanup of that Process and its descendants without ending a live peer. Silence, end of input or a broken monitor connection alone doesn’t prove loss. If ownership is unknown, `sbx` won’t treat it as lost.

When the last launcher observes that its VM run has ended, it checks that the watcher and Reaper have released their locks and the monitor socket is gone. The lock files stay in place. These checks apply only to that run, not to a later VM using the same disk. A cleanup failure preserves a nonzero guest exit status but can turn a successful command into a nonzero launcher exit.

Cleanup isn’t guaranteed. A stalled lock holder can delay checks, and a request that timed out may still take effect. `sbx` can block reuse or shutdown rather than replay an operation or assume it failed. [Check all rows for the disk before recovering](../how-tos/recover-a-workspace.md).

To see the normal lifecycle in practice, [open two terminals on one project](../tutorials/two-terminals.md).
