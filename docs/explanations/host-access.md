# What the guest can access

The VM separates guest Linux processes from macOS, but it doesn't isolate the project directory you share with it. Inside `/workspace`, the guest works directly on your original Mac files—including `.git`, project settings, and any credentials stored in that directory.

**Choose a trusted project directory without secrets.** Keep the `sbx` checkout, its `.venv`, and helper binaries outside the writable workspace; otherwise, a guest could modify code that your Mac runs later.

**Review `.sbx/Containerfile`, every `COPY` input and `.sbx/config.yaml` before launching or joining.** A project can trigger a build without a separate recipe prompt. The builder gets captured inputs, not your live project or your SSH agent. Only the Mac publishes verified Images. `sbx` never turns a running guest or its disk into a [trusted Image or prepared cache](image-generations.md#how-a-new-workspace-gets-its-images).

The YAML file can [override your Mac defaults](../reference/configuration.md#defaults-and-precedence) without separate approval. Contributors can choose the Image, import exported variables, enable SSH agent forwarding, share Claude settings and writable project history, change host CA trust and loosen outbound rules.

The Mac terminal prompt covers additional project ports and [shares](../reference/configuration.md#additional-host-paths) for one Workspace run. On restart or the next launch, it can also ask you to [reapprove a replacement source](../how-tos/manage-disks.md#reapprove-a-replaced-file), even if your Mac settings grant access.

## Files and credentials

Where a file lives determines which guest changes reach your Mac and what survives cleanup. A login saved only in an unmounted guest home can be read by other Processes in that Environment and disappears when it ends. `sbx` doesn’t automatically import your agent logins. Credentials in the project, shared files or exported variables can still be copied or used before shutdown.

| Location | Effect of a guest change |
| --- | --- |
| `/workspace/notes.txt` | Edits and deletions affect your Mac immediately, even with `-i`. |
| `/workspace/.sbx/` | The guest can read [workspace settings](../reference/configuration.md#configuration-file), not edit or replace them through this mount. This applies even with `--no-config`. |
| `/home/sandbox/notes.txt` (not mounted) | Processes in the same Environment share this file. It disappears with that Environment, even if another keeps the Workspace running. |
| Any shared Mac file or directory | Live host mount, not a copy. Discarding a guest doesn't roll back changes made through writable mounts. |

By default, `sbx` mounts your Mac's `~/.ssh/known_hosts` and [selected tool files](../reference/configuration.md#ssh-and-tool-sharing) read-only when present. A custom Image running `/opt/tools/claude` uses the Claude defaults regardless of its name.

Tool shares follow the Image’s verified default command, **even with `sbx shell`**. Bash in a Claude Image can use the same settings and history as Claude. Bash in Ubuntu doesn’t automatically get those mounts. Pi has no dedicated tool-share defaults. If a new Image needs extra mounts, [review the changes](../reference/setting-lifetimes.md#review-changes-to-a-running-workspace) before restarting. **A restart ends every Process in the Workspace.**

[Additional shares](../reference/configuration.md#additional-host-paths) apply across Images and can expose files and entire directories outside your home. All guest processes with sufficient permissions can use these mounts, not just the tool you intended. Review every file, even for a read-only share. Don't share credentials or let a guest write to scripts or configuration your Mac will run later.

**Choose the workspace root carefully.** Only its top-level `.sbx` directory gets read-only protection. If you share a parent folder, `/workspace/project/.sbx` remains writable. Git can read tracked settings, but operations that need to update them in the working tree must run on your Mac. The guest can still modify `.git`, including the index.

**Review link targets, not just filenames.** `sbx` follows symbolic links in read-only Mac share paths, including parent directories. The guest sees the target under the selected name. A linked `known_hosts` can expose an unrelated file, and a linked skill exposes the whole target directory, even outside your Mac home directory. Disable any share whose target you don't want the guest to read.

Read-only mounts prevent writes through the mount, not copying or disclosure. In-place edits on your Mac can reach a running guest. Retargeting a link in the selected Mac source path doesn't redirect a running mount. It can block joins until you [review and apply the change](../reference/setting-lifetimes.md#review-changes-to-a-running-workspace).

**Links inside a read-only directory stay links.** The guest can read the link text, but the link doesn't share an additional Mac file or directory. Linux resolves relative paths from the link's directory in the guest and absolute paths from the guest root. A link that works on your Mac can point elsewhere or be broken in Linux. A link to `/workspace/notes.txt` reaches the writable workspace, so editing that file through the link still changes your Mac project.

By default, the guest can also receive your Mac's global Git name and email. `sbx` reads those fields without following includes; they identify the commit author but don't authenticate you. Set [`git.user`](../reference/configuration.md#git-identity) to supply a different name and email without reading your Mac's Git configuration.

The guest doesn't inherit your entire Mac shell environment, but it can read, print, and save any [variables you pass](../reference/configuration.md#process-variables).

The following permissions are off by default:

- [SSH agent forwarding](../reference/configuration.md#ssh-and-tool-sharing) exposes the entire agent. The guest can request signatures from any key the agent makes available, not just a key for this project.
- Sharing [Claude settings](../reference/configuration.md#ssh-and-tool-sharing) mounts the entire `~/.claude/settings.json` file read-only. The guest can read secrets in the file, and hooks can run commands.
- Sharing [Claude project history](../reference/configuration.md#claude-project-history) gives the guest read-write access to the project's entire history directory, not just one conversation. Guest edits and deletions affect your Mac immediately and survive Workspace shutdown, even with `-i`.

## Network and trust

Each VM starts without Apple Container's default network. A guest helper sends traffic over a private `container exec` stream to a gateway on your Mac. If the gateway fails to start, `sbx` stops the launch instead of falling back to Apple Container's default network.

Three separate decisions affect an outbound HTTPS request:

1. **Name lookup.** With `network.default: deny`, allow `192.168.127.1` to use gateway DNS. A successful lookup doesn't grant access to the IP addresses it returns.
2. **Connection.** The gateway filters IPv4 TCP and UDP by [exact destination address](../reference/configuration.md#outbound-network-rules). It [checks your Mac's interface addresses](../reference/configuration.md#built-in-exclusions) before forwarding TCP SYN packets and UDP datagrams, not when opening a socket. This doesn't guarantee your Mac is unreachable, and other reachable private networks are allowed by default.
3. **Certificate verification.** [Host CA trust](../reference/configuration.md#host-ca-trust) adds eligible public roots to a separate guest image variant. It can't fix DNS failures or refused connections, and clients that use their own trust stores may need separate configuration.

All Environments in a Workspace share `localhost` and one outbound policy. A service listening only on guest loopback can still be reachable from other Images and isolated shells. VM network policies don’t restrict image builds, including automatic builds. Only the [builtin agent download steps](../how-tos/build-an-image.md#how-builds-use-host-cas) can receive eligible roots as a temporary build secret.

[TCP port access](../reference/configuration.md#tcp-ports) is separate from outbound filtering and off by default. Grants apply to the entire running Workspace, not just one terminal or application:

- [Forwarding](../../README.md#reach-a-development-server-from-your-mac) exposes a listening guest service on Mac loopback (`127.0.0.1`) to any local client. `Monitoring` means `sbx` is watching for a service, not that the port is open.
- [Reverse access](../../README.md#reach-a-mac-service-from-the-guest) lets any guest process reach a selected Mac loopback port, even with `network.default: deny`. The guest helper maps `host.sbx` to the gateway in `/etc/hosts`; gateway DNS access isn't required. The gateway connects to `127.0.0.1` on the Mac, so a service that trusts loopback clients can grant the guest the same privileges.

## Isolated Environments and host defaults

`-i` (or `--isolated`) starts a fresh Environment that later launches won’t reuse. It doesn’t isolate the project, shared mounts, guest loopback, kernel or network policy. Don’t run mutually untrusted jobs in one Workspace. If you need independent project edits, select separate project copies and check for other shared host paths.

**`--no-config` isn’t a security mode.** It skips automatic selection of `.sbx/Containerfile`, both YAML files, additional and built-in host shares, SSH forwarding, Git defaults and host CA import. That also skips configured outbound restrictions. Explicit Image and port flags and [built-in exclusions](../reference/configuration.md#built-in-exclusions) still apply. Neither option makes `/workspace` read-only. Changing configuration mode while the Workspace runs requires a confirmed restart.

Before changing a running project, check [when each setting takes effect](../reference/setting-lifetimes.md).
