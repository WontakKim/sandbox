# When settings take effect

Use this reference to decide whether a change needs a new session, a VM restart, or a different disk. For YAML keys, defaults, and examples, see [Local configuration](configuration.md).

## Disk selection

| Input | Effect on the next launch |
| --- | --- |
| [`default_image`](configuration.md#defaults-and-precedence) | Selects the image unless the command names one. A different image selects a different disk for the same workspace. |
| `--no-config` | Bypasses configuration, home shares, Git defaults, host trust, and configured network rules. [Built-in network exclusions](configuration.md#built-in-exclusions) still apply. A persistent launch selects a separate disk even without a config file. |
| `-e`, `--ephemeral` | Starts a fresh VM instead of joining or restarting a persistent disk. Configuration still applies unless you also use `--no-config`. |

All three choices leave `/workspace` writable. See [how the launcher selects a disk](../explanations/session-lifecycle.md#disk-selection).

## New session

| Input | Effect without restarting the VM |
| --- | --- |
| [`env`](configuration.md#session-variables) | Overrides matching image `ENV` values for the new command. Existing processes keep their values. |
| [`git.user`](configuration.md#git-identity) | Supplies Git defaults unless `GIT_CONFIG_SYSTEM` is set in `env` or the image. Guest global and repository settings can override the defaults. |
| [`--publish PORT`](../../README.md#reach-a-development-server-from-your-mac) | Starts monitoring for the requesting terminal. Forwarding ends with that session, not with the last session in the VM. |

For example, adding `MODE=debug` to `env` can affect a second shell without changing the first. It isn't a secret: guest processes can read, print, or save it.

## Running VM

All sessions in a VM share one gateway. A changed [`network`](configuration.md#outbound-network-rules) policy blocks new joins without interrupting active sessions. Even reordering rules can block a join because `sbx` compares the encoded policies, not just the destinations they allow.

Wait for background jobs to finish, exit all sessions normally, and check `sbx ls`. If the VM is still `running` with `0` sessions, [stop the idle VM](../how-tos/manage-disks.md#stop-an-idle-vm). Once it shows `stopped` and `0`, [reopen the same disk](../how-tos/manage-disks.md#reopen-a-retained-disk) to start a gateway with the new policy. The policy doesn't apply to image builds.

## Retained disk

| Input | What can block a join or restart |
| --- | --- |
| [`trust_host_cas`](configuration.md#host-ca-trust) and eligible roots | Turning import on or off, changing the eligible root set, or failing to verify it. Enabled with no eligible roots is different from disabled. |
| [`ssh.known_hosts`, `claude.*`, `codex.*`](configuration.md#ssh-and-tool-sharing) | A changed set of mounts, a replaced source, or a source that no longer passes safety checks. |
| [`ssh.forward_agent`](configuration.md#ssh-and-tool-sharing) | A changed forwarding setting or a replaced, missing, or inaccessible agent socket. |

Running sessions may see edits to a shared file made in place. Replacing a file at the same path can change its identity and block the next launch.

Stopping the VM doesn't rewrite the disk's grants or remove old certificates. A failed check doesn't revoke access from existing sessions. Check [the original settings and sources](../how-tos/manage-disks.md#replace-a-disk-safely) before deciding to replace a disk. A [rebuilt image](../explanations/image-generations.md) also leaves a retained disk on its original generation.
