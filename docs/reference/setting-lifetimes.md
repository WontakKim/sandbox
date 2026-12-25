# When settings take effect

Use this reference to decide whether to open a new session, restart the VM, or check a retained disk. For YAML syntax and examples, see [Set local defaults](../../README.md#set-local-defaults).

## Disk selection

| Input | Effect on the next launch |
| --- | --- |
| `default_image` | Selects the image unless the command names one. Changing the selected image selects a different disk for the same workspace. |
| `--no-config` | Bypasses configuration, home shares, Git defaults, host trust, and configured network rules. A persistent launch selects a separate disk even without a config file. |
| `-e`, `--ephemeral` | Starts a fresh guest instead of joining or restarting a persistent disk. Configuration still applies unless you also use `--no-config`. |

All three choices leave `/workspace` writable. See [how the launcher selects a disk](../explanations/session-lifecycle.md#disk-selection).

## New session

| Input | Effect without restarting the VM |
| --- | --- |
| [`env`](../../README.md#set-session-variables) | Overrides matching image `ENV` values for the new command. Existing processes keep their values. |
| [`git.user`](../../README.md#choose-a-git-identity) | Supplies Git defaults unless `GIT_CONFIG_SYSTEM` is set in `env` or the image. Guest global and repository settings can override the defaults. |
| [`--publish PORT`](../../README.md#reach-a-development-server-from-the-mac) | Starts monitoring for the requesting terminal. Forwarding ends with that session, not with the last session in the VM. |

For example, `MODE=debug` in `env` can affect a second shell without changing the first. It isn't a secret: guest processes can read, print, or save it.

## Running VM

All sessions in a VM share one gateway. A changed [`network`](../../README.md#restrict-outbound-traffic) policy blocks new joins without interrupting active sessions. Even reordering rules can block a join because `sbx` compares the encoded policies, not just the destinations they allow.

Exit all sessions normally. When `sbx ls` shows `stopped`, reopen the same disk to start a gateway with the new policy. The policy doesn't apply to image builds.

## Retained disk

| Input | What can block a join or restart |
| --- | --- |
| [`trust_host_cas`](../../README.md#control-host-ca-trust) and eligible roots | Turning import on or off, changing the eligible root set, or failing to verify it. Enabled with no eligible roots is different from disabled. |
| [`ssh.known_hosts`, `claude.*`, `codex.*`](../../README.md#control-ssh-and-tool-sharing) | A changed set of mounts, a replaced source, or a source that no longer passes safety checks. |
| `ssh.forward_agent` | A changed forwarding setting or a replaced, missing, or inaccessible agent socket. |

Running sessions may see edits to a shared file made in place. Replacing the file at the same path can change its identity and block the next launch.

Stopping the VM doesn't rewrite the disk's grants or remove old certificates. A failed check doesn't revoke access from existing sessions. Check the [original settings and sources](../../README.md#inspect-recover-or-discard-a-disk) before deciding to [replace the disk](../../README.md#replace-a-disk-safely).
