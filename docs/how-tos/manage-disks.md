# Inspect and manage sandbox disks

Use `sbx ls` on the Mac to find a persistent sandbox before stopping its VM, discarding its guest files, or moving to a new build. A **stop** keeps the disk. **Removal permanently deletes the guest disk**, including installed tools and saved logins. Neither operation rolls back edits to the Mac workspace or other writable host mounts.

Use the [current CLI](install.md). If you're running from source, replace `sbx` with `uv run --locked sbx` from the trusted launcher checkout.

## Identify the disk

Run `sbx ls`. Match the image, workspace, and `TRUST` column, not just the project name. Different [launch settings can select different disks](../explanations/session-lifecycle.md#disk-selection) for the same directory.

| `TRUST` | Meaning |
| --- | --- |
| `host` | Host CA import is enabled, even if no roots qualify. |
| `off` | Configuration is enabled with `trust_host_cas: false`. |
| `bare` | The disk was created with `--no-config`. |
| `legacy` or `legacy=NAME` | The disk predates the move from profiles to host trust. You can manage it by ID, but new launches don't resume it. |

Use the displayed `ID` in place of `ID` below. In a terminal, `sbx` normally shows the first 12 lowercase hexadecimal digits after `sbx-p-`. If they also identify another disk, even a removed one, use the full ID.

For scripts, redirect or pipe `sbx ls`. Each row contains the full ID, image, trust mode, `rw`, state, session count or `unknown`, JSON-quoted workspace, and any notices. A missing VM appears as `unknown` in this output. The CLI checks stdout and stderr separately. `NO_COLOR=1` disables styling without turning off terminal layout or live progress.

## Decide what to do

Read `STATE` before `SESSIONS`. The count covers recorded sessions, not background jobs. `stop` and `rm` may start Container services or install a missing kernel before checking the disk. They don't need valid launch defaults, the original directory, or an available image tag.

| What you see | Next action |
| --- | --- |
| `unknown` or `missing` under `STATE` | Don't attempt recovery. Check Container availability and the diagnostic from `sbx ls`. |
| `unresolved-create`, `unresolved-start`, `unresolved-stop`, or `unresolved-delete` | Stop here. A request may still take effect. Preserve `~/.sandbox/state` and seek operator assistance. Confirmation can't cancel the request. |
| `running` with one or more sessions | Exit the shells normally. The last confirmed exit stops the VM, including background jobs. |
| `running` with `0` sessions | [Stop the VM](#stop-an-idle-vm) if its jobs can end. |
| `?` under `SESSIONS` (`unknown` in redirected output) | Don't assume the VM is idle. [Check whether session recovery is safe](recover-a-session.md). |
| `stopped` with `0` sessions | [Check whether you can reopen the disk](#reopen-a-retained-disk), or [remove it](#remove-a-stopped-disk) if you no longer need its contents. |

If ownership or request delivery is uncertain, don't edit records, delete locks, or force removal. See [why an exit can be uncertain](../explanations/session-lifecycle.md#why-an-exit-can-be-uncertain).

## Stop an idle VM

**Stopping ends background jobs.** Wait for any work you need to finish. Run `sbx stop ID`, then `sbx ls`. Expect the same ID with `stopped` and `0` sessions. An active or uncertain session blocks a normal stop. Losing a terminal calls for a [separate recovery check](recover-a-session.md), not disk removal.

## Reopen a retained disk

A stopped VM with `0` sessions isn't necessarily reusable. The current CLI can't reopen disks marked `legacy` or `legacy=NAME`. It also can't start or join VMs that use Apple's old default network. For other disks, check for [trust or share changes](#replace-a-disk-safely) before launching.

Use the image name and workspace from `sbx ls` in place of `IMAGE` and `DIRECTORY`. Naming the image explicitly avoids selecting a different disk if `default_image` has changed.

- For `host` or `off`, run `sbx IMAGE DIRECTORY` with the original trust and share settings.
- For `bare`, `--no-config` also skips configured network restrictions. If that's appropriate for this project, run `sbx --no-config IMAGE DIRECTORY`.

Don't add `-e`: it creates a disposable VM. Run `sbx ls` in another Mac terminal and check that the original ID is `running`.

## Remove a stopped disk

**Copy any guest files you need elsewhere while the disk is still accessible.** `sbx` has no disk export command. Removal requires a stopped VM with no active or uncertain sessions. It deletes the guest disk, not the project directory or image. Use a terminal for stdin and keep stderr attached so you can see the preview and prompt.

1. Run `sbx rm ID` on the Mac.
2. Check the image, workspace, trust mode, and state in the preview. Type the **full ID** only if this is the disk you intend to delete. A short ID can't confirm removal.
3. Run `sbx ls`. The removed disk should no longer appear.

## Replace a disk safely

Rebuilding an image doesn't upgrade a retained disk. Changes to trust or shares can block new sessions and restarts without revoking a running session's access. Stopping alone doesn't change the disk's certificates or mounts.

| Notice or launch error | What to check first |
| --- | --- |
| `update` | Keep the [recorded build](../explanations/image-generations.md) or test the replacement with `-e`. |
| `stale-trust` | Check `sbx-builder`, the configuration, and [host CA trust](../reference/configuration.md#host-ca-trust). The trust setting or roots changed, or verification failed. |
| `stale shares` | Check [selected sources](../reference/configuration.md#ssh-and-tool-sharing), permissions, and the SSH agent socket. Replacing a file at the same path can change its identity. |
| Network policy changed | Keep the disk. After background jobs finish, exit all sessions and check `sbx ls`. If the VM is still `running` with `0` sessions, [stop the idle VM](#stop-an-idle-vm). Once it shows `stopped` and `0`, [reopen the same disk](#reopen-a-retained-disk) to apply the new policy. |

1. Correct any configuration or permission errors. If the original settings and sources are still appropriate, restore them and retry before replacing the disk. Before upgrading, save data from old profile-based disks and disks using Apple's old default network. The latter can't start or accept new sessions with the current CLI.
2. **A test VM can still change the original project.** Use a separate copy for independent edits. For a `bare` disk, add `--no-config` to both build and launch commands. For a custom image, [build it](build-an-image.md) with the intended settings. Test with `sbx -e IMAGE DIRECTORY`, using the image name and test project's path.
3. Back up guest files and check that the new VM works. If you can't retrieve important data, keep the old disk. Otherwise, stop the old VM and [remove the stopped disk](#remove-a-stopped-disk) by ID.
4. Launch the intended image and project without `-e`. Check `sbx ls` for the new disk ID.

## Check a disposable guest

`sbx ls` tracks persistent disks only. If a disposable launch exits without confirmed cleanup, check `container list --all`. Verify ownership and the exact disposable ID before removing anything. Never use this route to delete a persistent `sbx-p-` disk.
