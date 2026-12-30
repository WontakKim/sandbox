# When settings take effect

Use this reference to see whether a change affects your next Process, requires restarting the VM, or changes which Snapshot you use. For YAML keys, defaults, and examples, see [Local configuration](configuration.md).

## Disk selection

Before starting or joining a VM, review the selected workspace's `.sbx/config.yaml`. It can [override Mac defaults](configuration.md#defaults-and-precedence), including host access, without separate approval. All launch modes leave `/workspace` writable except for the [read-only `/workspace/.sbx` directory](configuration.md#configuration-file).

| Input | Effect on the next launch |
| --- | --- |
| `-w`, `--workspace` | Select the persistent Workspace by resolved Mac directory. Its Images and configuration modes share one data disk. |
| [`default_image`](configuration.md#defaults-and-precedence) | Select the Image unless the command names one. A different Image uses its own writable Snapshot and Container, not another VM. New tool mounts can require review. |
| `--no-config` | Select a separate slot on the same disk. Skip both files, additional and built-in host shares, Git defaults, host CA trust, and configured network rules. Explicit port flags and [built-in exclusions](configuration.md#built-in-exclusions) still apply. Switching modes on a running VM requires a confirmed restart, even with empty config files. |
| `-e`, `--ephemeral` | Start a fresh disposable VM without joining or restarting the persistent VM. Configuration still applies unless you also pass `--no-config`. |

For the full selection rules, see [how `sbx` selects a disk](../explanations/workspace-lifecycle.md#disk-selection).

## New Process

These inputs apply to each new Process, including when you join a running VM or continue with its current mounts and network settings. They don’t change the Snapshot selection.

| Input | Effect without restarting the VM |
| --- | --- |
| Arguments after `--` | `sbx` appends them to the Image’s full command for this Process only. |
| [`env`](configuration.md#process-variables) | Overrides matching image `ENV` values for the new command. Existing Processes keep their values. |
| [`git.user`](configuration.md#git-identity) | Supplies Git defaults unless `GIT_CONFIG_SYSTEM` is set in `env` or the image. Guest global and repository settings can override these defaults. |

For example, adding `MODE=debug` to `env` applies to a second shell you open in the same Container without changing the first shell. Pass only values you're willing to share with the guest. Guest processes can read, print, or save them.

## Running VM

All Containers share guest `localhost`, one gateway and the same [forward and reverse ports](configuration.md#tcp-ports). The grants last until the VM stops, even if the requesting Process exits. A server started by that Process ends with its other descendants. Network settings don't apply to image builds.

**Joining and restarting use different defaults.** When you join, omitting `-f` or `-r` inherits the running ports for that direction. Joining doesn't require another port approval. When you restart, `sbx` uses the current flags, [project port requests](configuration.md#project-port-requests), and Mac defaults, in that order for each direction. Repeat every command-line port you still need.

For example, with no configured ports, `sbx -f 3000` followed by `sbx` in a second terminal shares port `3000`. If you then run `sbx -r 8080`, a restart adds reverse access to `8080` but drops forwarding for `3000`. To request both on restart, use `sbx -f 3000 -r 8080`.

### Review a network change

When you request different ports or change configured ports or [outbound rules](configuration.md#outbound-network-rules), `sbx` shows the total active Process count and compares the running settings (`-`) with a fresh start (`+`). It also reports changes to Mac settings overridden by the workspace or flags, and to workspace settings overridden by flags. For example, clearing the workspace rules with `rules: []` instead of inheriting an empty list triggers review even though access stays the same. Reordering rules also counts as a change.

### Review changes to a running VM

On a persistent launch, `sbx` reviews configuration mode, [built-in shares](configuration.md#ssh-and-tool-sharing), project history, additional shares, and SSH agent forwarding together with any network changes. Check which mounts would disappear (`-`) or appear (`+`), including their resolved Mac paths, guest targets, and access modes. A replaced file or link can trigger review even when the path looks the same. Repeat any port flags you need on restart, even for a mount-only change.

Each Container gets only the VM mounts that apply to its Image’s command. For example, if Claude has a settings mount, opening an Ubuntu shell in the same VM doesn’t give Bash that mount. Conversely, starting Claude with settings sharing enabled can prompt for a restart if the VM lacks that mount. Continuing without a restart doesn’t add it.

**Current access remains in effect until the VM stops**, even if the new settings would restrict it. **Restarting ends all Processes and their descendants across every Container.** Save everyone’s work first. Checks against a retained Snapshot can still fail after the old VM stops.

With standard input and standard error on a terminal, choose:

- **Cancel** (default): Leave the VM alone and exit without starting a Process.
- **Continue with current settings**, when offered: Join in the same configuration mode with only the applicable running mounts, agent access, ports and outbound rules. This doesn’t approve or queue additions. `sbx` must still verify existing access, including current Mac grants or [project share approvals](configuration.md#project-share-approval) from this VM run. Changing modes, removing or replacing an existing mount, or losing authorization prevents continuation.
- **Restart sandbox and apply changes**: Check the disk ID, Workspace, Images, total Process count, and any [replacement sources](../how-tos/manage-disks.md#reapprove-a-replaced-file), extra project ports and shares. At the separate `[y/N]` prompt, `y` also accepts replacements for this disk and grants the displayed project access for the new VM run. A successful restart opens only the requested Process on the same disk. Press Enter to cancel instead.

Without a terminal, a mismatch fails instead of choosing for you. If verification fails before the stop, `sbx` won’t restart the VM. If [disk checks](#retained-disk) fail after the stop, `sbx` keeps the disk but doesn’t restore previous Processes or old access. Check `sbx ls` before retrying.

To avoid interrupting anyone, wait for each Process’s work to finish before exiting it. Run `sbx ls` on your Mac and [check the Workspace’s state and Process count](../how-tos/manage-disks.md#decide-what-to-do). Once the VM is `stopped`, [reopen the desired slot](../how-tos/manage-disks.md#reopen-a-retained-disk). The next start uses the updated settings without a restart prompt. Any required access approvals still apply.

## Retained disk

The disk keeps the Workspace identity. Each Image and mode keeps its own generation, host trust and mount target history. Changing [`trust_host_cas`](configuration.md#host-ca-trust), changing the eligible roots, or failing to verify them can block reuse of the selected slot. Enabled with no eligible roots is distinct from disabled. A [rebuild](../explanations/image-generations.md) doesn’t update existing Snapshots.

**Host mounts and SSH agent forwarding last for one VM run.** Each additional mount needs a current Mac grant or your explicit approval for this run. Approval for one run doesn’t carry over to the next.

After the VM stops, you can add, change, or remove shares and network settings without replacing the disk. A new mount needs an absent guest target. A previously verified mount needs an empty, protected placeholder of the same type in that Snapshot, even after an intervening run without that mount. If the guest stored data there or redirected the path, choose a different target. `sbx` won’t delete the data to make room.

Even with a Mac grant, [review replacements](../how-tos/manage-disks.md#reapprove-a-replaced-file) when reopening a disk. This includes replaced files, directories, links, built-in sources, and forwarded agent sockets. `sbx` records accepted source identities for the disk, not just one Image. Reverting to a previous identity also requires review. In-place edits may reach a running guest.
