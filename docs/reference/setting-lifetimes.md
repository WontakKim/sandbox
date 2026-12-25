# When settings take effect

Use this reference to see whether a change takes effect on your next session, requires restarting the VM, or requires a different disk. For YAML keys, defaults, and examples, see [Local configuration](configuration.md).

## Disk selection

These options control which disk or VM your next launch uses. All three choices leave `/workspace` writable.

| Input | Effect on the next launch |
| --- | --- |
| [`default_image`](configuration.md#defaults-and-precedence) | Selects the image unless your command names one. Choosing a different image selects a different disk for the same workspace. |
| `--no-config` | Bypasses configuration, shared Mac home files, Git defaults, host CA trust, and configured network rules, while [built-in network exclusions](configuration.md#built-in-exclusions) still apply. A persistent launch selects a separate disk even when no config file exists. |
| `-e`, `--ephemeral` | Starts a fresh VM instead of joining or restarting a persistent disk. Configuration still applies unless you also pass `--no-config`. |

For the full selection rules, see [how `sbx` selects a disk](../explanations/session-lifecycle.md#disk-selection).

## New session

These settings apply to each new session you start, including when you join a running VM, without requiring a VM restart.

| Input | Effect without restarting the VM |
| --- | --- |
| [`env`](configuration.md#session-variables) | Overrides matching image `ENV` values for the new command. Existing processes keep their values. |
| [`git.user`](configuration.md#git-identity) | Supplies Git defaults unless `GIT_CONFIG_SYSTEM` is set in `env` or the image. Guest global and repository settings can override these defaults. |

For example, adding `MODE=debug` to `env` applies to a second shell you open in the same VM without changing the first shell. Pass only values you're willing to share with the guest. Guest processes can read, print, or save them.

## Running VM

All sessions share one gateway and the same [forward and reverse ports](configuration.md#tcp-ports). Forward monitoring and reverse access belong to the running VM, not to the terminal that requested them. Network settings don't apply to image builds.

- **Joining:** Omit `-f` or `-r` to inherit the running list for that direction. If you supply ports, the whole list for that direction must match. The launch receipt on a terminal shows the effective ports, including inherited ones.
- **Changing settings:** A change to configured ports or [outbound rules](configuration.md#outbound-network-rules) blocks new joins without interrupting active sessions. This includes reordering rules or changing a port list that a command-line flag overrides. A VM started by an older launcher without a full network record also needs to stop before you join with the new version.
- **Starting again:** `sbx` uses current settings and flags, not the previous VM's ports. For example, `sbx -f 3000` followed by `sbx` in a second terminal shares port `3000`. Once the VM stops, a plain `sbx` doesn't forward `3000` unless it's configured.

To start a VM gateway with the updated policy:

1. Wait for background jobs to finish and exit all sessions normally.
2. Run `sbx ls` on your Mac.
3. If the VM still shows `running` with `0` sessions, [stop the idle VM](../how-tos/manage-disks.md#stop-an-idle-vm).
4. Once `sbx ls` shows `stopped` and `0`, [reopen the same disk](../how-tos/manage-disks.md#reopen-a-retained-disk) to start a gateway with the updated policy.

## Retained disk

Some settings are bound to a persistent disk when it is created, so changing them—or their underlying host sources—can block future joins or restarts.

| Input | What can block a join or restart |
| --- | --- |
| [`trust_host_cas`](configuration.md#host-ca-trust) and eligible roots | Turning import on or off, changing the eligible root set, or failing to verify it. Enabled with no eligible roots counts as different from disabled. |
| [`ssh.known_hosts`, `claude.*`, `codex.*`](configuration.md#ssh-and-tool-sharing) | Changing the set of mounts, replacing a shared source, or having a source fail safety checks. |
| [`ssh.forward_agent`](configuration.md#ssh-and-tool-sharing) | Changing the forwarding setting, or having a replaced, missing, or inaccessible agent socket. |

Running sessions may see in-place edits to a shared file on your Mac, whereas replacing a file at the same path can change its identity and block the next launch.

Stopping the VM doesn't rewrite a disk's grants or remove old certificates, and a failed check doesn't revoke access from sessions already running. Review [the original settings and sources](../how-tos/manage-disks.md#replace-a-disk-safely) before deciding to replace a disk. A [rebuilt image](../explanations/image-generations.md) also leaves a retained disk on its original generation.
