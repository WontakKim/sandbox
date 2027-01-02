# When settings take effect

Use this reference to decide whether a change affects a new Process, needs a separate Container or blocks a join. For defaults and allowed values, see [Local configuration](configuration.md).

## Workspace and Image selection

| Choice | What the next launch uses |
| --- | --- |
| Current directory or `-w DIRECTORY` | The physical project directory, not the nearest Git repository. A different project gets its own Workspace. |
| Configured `run`, `shell` or `exec` | `--image NAME`, then `.sbx/Containerfile`, project `default_image`, Mac `default_image`, then Ubuntu. The Image's verified default command selects tool shares even if you run Bash or another executable. |
| `-i`, `--isolated` | A new Container, never reused by later launches. Same VM, project, applicable host mounts and network. |
| `--no-config` | Explicit Image or Ubuntu. No YAML, automatic project build, extra Mac shares, Git defaults, SSH forwarding or CA import. Explicit ports can still require approval. Project trust still applies. |
| Restricted run | A one-launch choice for an untrusted project without port flags. No saved trust, project recipe, YAML, automatic imports or ports. An explicit Image still applies. |

**Both configuration bypasses skip configured outbound restrictions.** Neither makes `/workspace` read-only. The top-level `.sbx` stays read-only. [Explicit builds](../how-tos/build-an-image.md#choose-a-parent) have separate rules.

## New Process

- Arguments after `--` append to the full Image command for `run` and to `/bin/bash` for `shell`. They supply the complete command for `exec`.
- [`env`](configuration.md#process-variables) and [Git identity](configuration.md#git-identity) apply per invocation. An approved variable import reads from the invoking Mac shell, not the first terminal to start the Workspace.
- Adding `MODE=debug` to the project `env` can change the next shell without changing the first. It doesn't require a separate Container. Treat values as visible to other commands with sufficient access.

## Running Workspace

### Review a network change

All Containers share one network. The effective outbound default, ordered rules and both port lists must match. `sbx` sorts and deduplicates ports. It checks current approval for the running grants. A port remains available to the Workspace after the requesting Process exits, though that Process's own server ends.

For each direction, flags replace YAML. A configured join can inherit the original launch's **command-line** ports only when the new request omits that direction entirely, including in both YAML files. An explicit `[]` is a request for no ports. Omitting a list previously supplied by YAML doesn't preserve it. With `--no-config`, repeat the port flags to match.

For example, with no configured ports, `sbx shell -f 3000` followed by `sbx shell` in a second terminal can share port 3000. But setting `network: {forward: []}` in the project or adding `-r 8080` to the second request conflicts with that run. A fresh start uses only current settings and flags.

### Review changes to a running Workspace

Incompatible trust, launch mode or network settings can produce `Workspace permissions or network settings differ.` This includes switching to `--no-config`, joining a configured run in restricted mode, or trying to reuse a trusted run after revocation and reapproval. **`-i` doesn't bypass the conflict.** `sbx` doesn't restart the Workspace or silently use the old policy.

A different Image manifest, host CA selection or set of approved mounts and agent access can instead start a **different Container in the same Workspace**. A matching healthy shared Container can be reused. New access can still be refused: source identity, active path reservations, Guest targets and approvals must pass their own checks. A changed share doesn't redirect an existing Container to the new source.

1. Check `sbx ls`, `sbx ps`, both YAML files and explicit flags. Review [permissions](../explanations/host-access.md#separate-access-decisions) even when a previous launch failed.
2. To keep the current run, request compatible settings. Existing commands keep their effective access, even if a file now requests less.
3. For a fresh start, let all commands finish. If necessary, [save work and confirm shutdown](../how-tos/manage-disks.md#stop-an-active-workspace) before retrying. Repeat any desired port flags.

## Between runs

[Project trust and grants](../explanations/host-access.md#project-trust) persist until revoked. Access is checked again against each request. A replaced source can need new approval, while changes to already approved build inputs can trigger [an automatic rebuild](../explanations/image-generations.md). Neither the temporary home nor running services survive shutdown.
