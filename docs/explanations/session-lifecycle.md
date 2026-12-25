# How sessions share a VM

A session is a terminal running a guest command. The virtual machine (VM) has its own long-running process, independent of the first terminal. This lets you run a server in one shell and tests in another using the same guest `localhost`.

Both commands run as `sandbox`. They share the guest home, saved credentials, services, and temporary files. Each has its own terminal, working directory, environment, and exit status. Starting a new session doesn't reattach to an old process or resume an agent conversation.

## Disk selection

A persistent launch looks up a disk by image name, resolved workspace path, workspace access, and whether configuration is enabled. Workspace access is currently read-write. An explicit image overrides `default_image`. Without either, you get `ubuntu`.

Starting from `sbx ubuntu ~/Projects/example`, here's what happens when you change one input:

| Change | Result |
| --- | --- |
| Use a symlink to the same directory | The resolved path selects the same disk. |
| Replace the directory at that path | If its device or inode differs, the launch stops instead of attaching the replacement. |
| Choose `codex` | Codex gets a separate disk and guest home. Both VMs can still edit the same project. |
| Add `--no-config` | A separate persistent disk is selected, even if the config file is empty. |
| Add `-e` or `--ephemeral` | Each launch gets a fresh VM. The launcher tries to remove it on exit without touching the persistent disk. |

A matching path and name aren't proof of ownership. Before reuse, the launcher checks the directory identity, the VM's ownership labels, [image generation](image-generations.md), and mounts against its records in `~/.sandbox/state`. A new launch never resumes an old profile-based disk, but you can still [manage it by ID](../../README.md#inspect-recover-or-discard-a-disk).

## Concurrent launches and exits

A project lock lets only one launcher at a time change the project's session records. Each launcher also holds a separate lock, called a **lease**, for the lifetime of its session. The project lock doesn't stay held while you work.

If two terminals open a new project together, only one launcher creates the disk. The other may find it on the first lookup or when it checks again during setup. It verifies the disk before joining.

When a new session arrives as the last one exits, the order matters:

- If the new session registers first, the VM stays up.
- If the stop has begun, the new launcher waits. It can restart the VM on the same disk only after the stop is confirmed. An unresolved stop blocks reuse.

A normal stop ends background jobs. They don't count as additional interactive sessions. A file saved in the guest home survives the stop, but a running process doesn't.

## Why an exit can be uncertain

A guest command can exit with status `1`. Apple Container can also return `1` when the connection fails. The host can't distinguish those outcomes from the number alone.

For a persistent session, a guest process writes the command's exit status to a session-specific **receipt**. The launcher accepts that status only if `container exec` completes successfully and the receipt is valid and matches the session. A start marker shows that the guest received the request, not that the command finished.

If a launcher disappears, its lease can end while its session record remains. A stop request can also take effect after the launcher disappears. These cases need different responses. [Check the state and session count before recovering](../how-tos/recover-a-session.md).

To observe the normal sequence, [open two terminals on one project](../tutorials/two-terminals.md).
