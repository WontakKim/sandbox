# How sessions share a VM

Opening another terminal can give you a second shell without starting another VM. The two shells can reach the same server on guest `localhost`, but exiting one doesn't close the other.

| What a launch uses | What happens when a shell exits |
| --- | --- |
| **Session** — one terminal's guest command, working directory, environment, and exit status | That process ends. A new session doesn't reattach to it or resume an agent conversation. |
| **VM** — the running Linux system, its services, and background jobs | The VM keeps running while another session is active. The last confirmed exit stops it, including background jobs. |
| **Persistent disk** — the guest filesystem, including the guest home and saved credentials | Stopping the VM keeps the disk. The next matching launch starts a new process on it. |

Both shells run as `sandbox` and can access the same guest files. The [Mac workspace](host-access.md#files-and-credentials) is a separate live mount. Even VMs with different disks can write to the same project.

## Disk selection

A persistent launch looks up a disk by image name, resolved workspace path, workspace access, and whether configuration is enabled. Workspace access is currently read-write. An explicit image overrides [`default_image`](../reference/configuration.md#defaults-and-precedence). Without either, you get `ubuntu`.

Starting from `sbx ubuntu ~/Projects/example`, here's what happens when you change one input:

| Change | Result |
| --- | --- |
| Use a symlink to the same directory | The resolved path selects the same disk. |
| Replace the directory at that path | If the device or inode differs, the launch stops instead of attaching the replacement. |
| Choose `codex` | Codex gets a separate disk and guest home. Use separate project copies if you need independent edits. |
| Add `--no-config` | `sbx` selects a separate disk even if the config file is empty. It also skips configured network restrictions. |
| Add `-e` or `--ephemeral` | Each launch gets a fresh VM. `sbx` tries to remove it on exit without touching the persistent disk. |

Selecting a disk isn't enough to reuse it. The launcher checks the directory identity, VM ownership labels, [image generation](image-generations.md), and mounts against its records. [Changed settings](../reference/setting-lifetimes.md) can block a join or restart. A new launch never resumes an old profile-based disk, but you can still [manage it by ID](../how-tos/manage-disks.md).

## Concurrent launches and exits

A project lock lets only one launcher at a time change the project's session records. It doesn't stay held while you work. Instead, each launcher holds a separate lock, called a **lease**, for the lifetime of its session.

If two terminals request the same new persistent disk at the same time, only one launcher creates it. The other may find it on the first lookup or when it checks again during setup. It verifies the disk before joining.

When a new session arrives as the last one exits, the order matters:

- If the new session registers first, the VM stays up.
- If the stop has begun, the new launcher waits. It can restart the VM on the same disk only after the stop is confirmed.

An [unresolved create, start, stop, or delete request](../how-tos/manage-disks.md#decide-what-to-do) blocks reuse even if the VM appears to be running or stopped. The request could still take effect.

## Why an exit can be uncertain

A guest command can exit with status `1`. Apple Container can also return `1` when the connection fails. The host can't distinguish those outcomes from the number alone.

For a persistent session, a guest process writes the command's exit status to a session-specific **receipt**. The launcher accepts that status only if `container exec` completes successfully and the receipt is valid and matches the session. A start marker shows that the guest received the request, not that the command finished.

If a launcher disappears, its lease can end while its session record remains. A stop request can also take effect after the launcher disappears. These cases need different responses. [Check the state and session count before recovering](../how-tos/recover-a-session.md).

To observe the normal sequence, [open two terminals on one project](../tutorials/two-terminals.md).
