# When settings take effect

Use this reference to see whether a change takes effect on your next session, requires restarting the VM, or requires a different disk. For YAML keys, defaults, and examples, see [Local configuration](configuration.md).

## Disk selection

Before starting or joining a VM, review the selected workspace's `.sbx/config.yaml`. It can [override Mac defaults](configuration.md#defaults-and-precedence), including host access, without separate approval. The lifetimes below apply to the resulting settings from both files. All launch modes leave `/workspace` writable except for the [read-only `/workspace/.sbx` directory](configuration.md#configuration-file).

| Input | Effect on the next launch |
| --- | --- |
| [`default_image`](configuration.md#defaults-and-precedence) | Selects the image unless your command names one. Choosing a different image selects a different disk for the same workspace. |
| `--no-config` | Bypasses configuration, additional and built-in host shares, Git defaults, host CA trust, and configured network rules, while [built-in network exclusions](configuration.md#built-in-exclusions) still apply. A persistent launch selects a separate disk even when no config file exists. |
| `-e`, `--ephemeral` | Starts a fresh VM instead of joining or restarting a persistent disk. Configuration still applies unless you also pass `--no-config`. |

For the full selection rules, see [how `sbx` selects a disk](../explanations/session-lifecycle.md#disk-selection).

## New session

These settings apply to each new session you start, including when you join a running VM, without requiring a VM restart.

| Input | Effect without restarting the VM |
| --- | --- |
| Arguments after `--` | `sbx` appends them to the image command for this session only. They don't select a different disk or change network settings. |
| [`env`](configuration.md#session-variables) | Overrides matching image `ENV` values for the new command. Existing processes keep their values. |
| [`git.user`](configuration.md#git-identity) | Supplies Git defaults unless `GIT_CONFIG_SYSTEM` is set in `env` or the image. Guest global and repository settings can override these defaults. |

For example, adding `MODE=debug` to `env` applies to a second shell you open in the same VM without changing the first shell. Pass only values you're willing to share with the guest. Guest processes can read, print, or save them.

## Running VM

All sessions share one gateway and the same [forward and reverse ports](configuration.md#tcp-ports). Forward monitoring and reverse access belong to the running VM, not to the terminal that requested them. Network settings don't apply to image builds.

**Joining and restarting use different defaults.** When you join, omitting `-f` or `-r` inherits the running ports for that direction. Joining doesn't require another port approval. The launch receipt on a terminal shows the ports in effect. When you restart, `sbx` uses the current flags, [project port requests](configuration.md#project-port-requests), and Mac defaults, in that order for each direction. Repeat every command-line port you still need.

For example, with no configured ports, `sbx -f 3000` followed by `sbx` in a second terminal shares port `3000`. If you then run `sbx -r 8080`, a restart adds reverse access to `8080` but drops forwarding for `3000`. To request both on restart, use `sbx -f 3000 -r 8080`.

### Review a network change

When you request different ports or change configured ports or [outbound rules](configuration.md#outbound-network-rules), `sbx` shows the active session count and compares the running settings (`-`) with a fresh start (`+`). It also reports changes to Mac settings overridden by the workspace or flags, and to workspace settings overridden by flags. For example, clearing the workspace rules with `rules: []` instead of inheriting an empty list triggers review even though access stays the same. Reordering rules also counts as a change.

### Review changes to a running VM

On your next persistent launch, `sbx` reviews changes to [built-in shares](configuration.md#ssh-and-tool-sharing), project history, additional shares, and SSH agent forwarding together with any network changes. Check which mounts would disappear (`-`) or appear (`+`), including their resolved Mac paths, guest targets, and access modes. A replaced file or link can trigger review even when the path looks the same. Repeat any port flags you need on restart, even for a mount-only change.

**Current access remains in effect until the VM stops**, even if the new settings would restrict it. **Restarting ends all sessions and background processes.** Save your work first; you can lose unsaved changes. `sbx` can check for conflicts with retained guest data only after stopping the VM.

With standard input and standard error on a terminal, choose:

- **Cancel** (default): Leave the VM alone and exit without opening a session.
- **Continue with current settings**: Join with the running mounts, agent access, ports, and outbound rules. `sbx` doesn’t apply or queue changes or approve new grants. For example, you can join without a newly requested share. This choice isn’t available if an existing mount or agent changed, was removed, or is no longer authorized.
- **Restart sandbox and apply changes**: Check the disk ID, image, workspace, session count, and any [replacement sources](../how-tos/manage-disks.md#reapprove-a-replaced-file), extra project ports, and [shares](configuration.md#project-share-approval). Answering `y` at the separate `[y/N]` prompt **also accepts replacements for this disk and grants the displayed project access for the new VM run**. A successful restart opens only the requested session on the same disk. Press Enter to cancel instead.

Without a terminal, a mismatch fails instead of choosing for you. If verification fails before the stop, `sbx` won’t restart the VM. If [disk checks](#retained-disk) fail after the stop, `sbx` keeps the disk but doesn’t restore previous sessions or old access. Check `sbx ls`, resolve the conflict, and retry.

To apply the changes without interrupting anyone:

1. Wait for background jobs to finish and exit all sessions normally.
2. Run `sbx ls` on your Mac.
3. If the VM still shows `running` with `0` sessions, [stop the idle VM](../how-tos/manage-disks.md#stop-an-idle-vm).
4. Once `sbx ls` shows `stopped` and `0`, [reopen the same disk](../how-tos/manage-disks.md#reopen-a-retained-disk). The next start uses the updated settings without a restart prompt. Any required access approvals still apply.

## Retained disk

The disk keeps its original image generation, workspace identity, and host trust. Changing [`trust_host_cas`](configuration.md#host-ca-trust), changing the eligible root set, or failing to verify it can block reuse. Enabled with no eligible roots is distinct from disabled. A [rebuild](../explanations/image-generations.md) doesn’t update the disk.

**Host mounts and SSH agent forwarding last for one VM run.** Each additional mount needs a current Mac grant or your [explicit approval](configuration.md#project-share-approval) from this VM start. Approval for one run doesn’t carry over to the next.

After the VM stops, you can add, change, or remove shares and network settings without replacing the disk. A new mount needs an absent guest target. A previously verified mount needs its original empty placeholder of the same type, even after an intervening run without that mount. If the guest stored data there or redirected the path, choose a different target. `sbx` won’t delete the data to make room.

Even with a Mac grant, [review replacements](../how-tos/manage-disks.md#reapprove-a-replaced-file) when reopening a disk. This includes replaced files, directories, links, built-in sources, and forwarded agent sockets. `sbx` remembers a new identity only after verifying the running VM and its mounts. Reverting to a previous identity also requires review. In-place edits may reach a running guest.
