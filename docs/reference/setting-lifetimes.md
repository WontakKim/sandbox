# When settings take effect

Use this reference to see whether a change affects your next Process or requires a new Workspace run. For YAML keys, defaults and examples, see [Local configuration](configuration.md).

## Workspace and Image selection

Review the project’s `.sbx/Containerfile`, its inputs and `.sbx/config.yaml` before launching or joining. Project settings can [override Mac defaults](configuration.md#defaults-and-precedence), including host access, without separate approval. `/workspace` stays writable except for the [read-only `/workspace/.sbx` directory](configuration.md#configuration-file).

| Input | Effect on the next launch |
| --- | --- |
| `-w`, `--workspace` | Select the resolved Mac directory. Each active Workspace has its own VM. |
| `IMAGE`, `.sbx/Containerfile`, [`default_image`](configuration.md#defaults-and-precedence) | An explicit Image wins, then the project recipe, then the workspace and Mac defaults, then Ubuntu. A different Image uses its own Environment in the same Workspace. |
| `shell` | Run Bash as the same non-root user. This changes the Process command, not Image selection or eligible tool shares. |
| `-i`, `--isolated` | Start a fresh Environment without joining the shared one. The project, applicable mounts, guest localhost and network remain shared. |
| `--no-config` | Skip both YAML files, automatic workspace Image selection, host shares outside the project, SSH forwarding, Git defaults, host CA import and **configured network restrictions**. Explicit Image and port flags and [built-in exclusions](configuration.md#built-in-exclusions) still apply. Switching modes on a running Workspace requires a confirmed restart, even with empty files. |

See [what Processes share](../explanations/workspace-lifecycle.md#choose-what-to-share) before choosing an isolated Environment.

## New Process

These inputs apply to each new Process, including when you join a running Workspace or continue with its current mounts and network settings.

| Input | Effect without restarting the Workspace |
| --- | --- |
| Arguments after `--` | `sbx` appends them to the Image’s full command for this Process only. With `sbx shell`, they go to Bash instead. |
| [`env`](configuration.md#process-variables) | Overrides matching image `ENV` values for the new command. Existing Processes keep their values. |
| [`git.user`](configuration.md#git-identity) | Supplies Git defaults unless `GIT_CONFIG_SYSTEM` is set in `env` or the image. Guest global and repository settings can override these defaults. |

For example, adding `MODE=debug` to `env` applies to a second shell you open in the same Environment without changing the first shell. Pass only values you're willing to share with the guest. Guest processes can read, print, or save them.

## Running Workspace

All Environments in a Workspace share guest `localhost`, one gateway and the same [forward and reverse ports](configuration.md#tcp-ports). The grants last until the Workspace stops, even if the requesting Process exits. A server started by that Process ends with its other descendants. Network settings don't apply to image builds.

**Joining and restarting use different defaults.** When you join, omitting `-f` or `-r` inherits the running ports for that direction. Joining doesn't require another port approval. When you restart, `sbx` uses the current flags, [project port requests](configuration.md#project-port-requests), and Mac defaults, in that order for each direction. Repeat every command-line port you still need.

For example, with no configured ports, `sbx -f 3000` followed by `sbx` in a second terminal shares port `3000`. If you then run `sbx -r 8080`, a restart adds reverse access to `8080` but drops forwarding for `3000`. To request both on restart, use `sbx -f 3000 -r 8080`.

### Review a network change

When you request different ports or change configured ports or [outbound rules](configuration.md#outbound-network-rules), `sbx` shows the total active Process count and compares the running settings (`-`) with a fresh start (`+`). It also reports changes to Mac settings overridden by the workspace or flags, and to workspace settings overridden by flags. For example, clearing the workspace rules with `rules: []` instead of inheriting an empty list triggers review even though access stays the same. Reordering rules also counts as a change.

### Review changes to a running Workspace

`sbx` reviews configuration mode, [built-in shares](configuration.md#ssh-and-tool-sharing), project history, additional shares, and SSH agent forwarding together with any network changes. Check which mounts would disappear (`-`) or appear (`+`), including their resolved Mac paths, guest targets, and access modes. A replaced file or link can trigger review even when the path looks the same. Repeat any port flags you need on restart, even for a mount-only change.

Each Environment gets only the running mounts that apply to its Image’s default command. A Claude settings mount applies to `sbx shell claude` but not automatically to `sbx shell ubuntu`. Starting Claude with settings sharing enabled can prompt for a restart if the Workspace lacks that mount. Continuing without a restart doesn’t add it.

**Current access remains in effect until the Workspace stops**, even if the new settings would restrict it. **Restarting ends all Processes and their descendants across every Environment and discards guest changes.** Save everyone’s work first.

With standard input and standard error on a terminal, choose:

- **Cancel** (default): Leave the Workspace alone and exit without starting a Process.
- **Continue with current settings**, when offered: Join in the same configuration mode with only the applicable running mounts, agent access, ports and outbound rules. This doesn’t approve or queue additions. `sbx` must still verify existing access, including current Mac grants or [project share approvals](configuration.md#project-share-approval) from this Workspace run. Changing modes, removing or replacing an existing mount, or losing authorization prevents continuation.
- **Restart Workspace and apply changes**: Check the Workspace ID, path, Images, total Process count and any [replacement sources](../how-tos/manage-disks.md#reapprove-a-replaced-file), extra project ports and shares. At the separate `[y/N]` prompt, `y` also accepts replacements and grants the displayed project access for the new Workspace run. A successful restart opens only the requested Process in a fresh Environment. Press Enter to cancel instead.

Without a terminal, a mismatch fails instead of choosing for you. Checks can fail after shutdown. `sbx` won’t restore previous Processes or guest files. Check `sbx ls` before retrying.

To avoid interrupting anyone, let the Processes finish normally. Check [the Workspace’s state and Process count](../how-tos/manage-disks.md#decide-what-to-do) on your Mac. Once the original row disappears, launch with the desired settings and repeat any required approvals.

## Between runs

**Host mounts and SSH agent forwarding last for one Workspace run.** An additional share requires a current Mac grant or explicit approval for that run. Approval doesn’t carry over. `sbx` keeps source fingerprints for the same resolved project path and directory identity, not the grants or guest home. [Review replacements](../how-tos/manage-disks.md#reapprove-a-replaced-file), including links, built-in sources and forwarded sockets. In-place edits may reach a running guest.

A new run uses a fresh runtime disk and checks current Image and trust settings. Within a run, changing [`trust_host_cas`](configuration.md#host-ca-trust), changing eligible roots or failing to verify them can block another launch of that Image. Enabled with no eligible roots is distinct from disabled. A [new build](../explanations/image-generations.md) doesn’t update running filesystems. Finish the existing work and retry after shutdown.
