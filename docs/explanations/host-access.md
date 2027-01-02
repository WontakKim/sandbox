# What the guest can access

The VM separates Linux commands from macOS. It doesn't protect the project you give them. **Choose a directory whose entire contents the guest may read and change.** Keep secrets, the `sbx` checkout, its installation and private storage outside it. A guest can edit scripts or Git hooks that you later run on your Mac.

## Project trust

Review the physical directory, `.sbx/config.yaml`, `.sbx/Containerfile`, every `COPY` source and [Mac defaults](../reference/configuration.md) before launching. When you launch an untrusted project, the Mac terminal asks how to open it:

- **T — Trust project and approve any defaults listed for T.** The Host can use project settings and automatically build the selected recipe, including future changes. Trust follows the real path and directory identity, not a branch, file digest or author. Switching branches doesn't revoke it.
- **R — Restricted run**, offered without explicit port flags. Skip **both** YAML files, the project recipe and automatic Mac imports. Use Ubuntu or your explicit Image. No additional shares or ports, no saved trust. The guest can still read and change the project and use the default outbound network. A missing builtin may still need a build.
- **C or Enter — Cancel.** Nothing runs. Launch setup can already have created the project's `.sbx` directory.

With settings enabled, the trust prompt can list defaults if neither `~/.sbx/config.yaml` nor `.sbx/config.yaml` exists, no project recipe applies and you didn't specify ports. An explicit `--image` bypasses the project recipe. When listed, **T** approves these permissions for this project now and in the future:

- Trust eligible public Mac CA certificates for supported build downloads and in the Workspace.
- Use your Mac's Git name and email as Workspace defaults.
- Allow outbound IPv4 by default, subject to [built-in exclusions](../reference/configuration.md#built-in-exclusions).

**`--no-config` isn't a request for restricted access.** It skips configuration on this launch but still goes through project trust. Choosing T here trusts future configured requests too. Explicit port flags still apply and can need approval. Both modes omit configured outbound restrictions. [Explicit builds follow different rules](../how-tos/build-an-image.md#choose-a-parent).

### Separate access decisions

The Host asks separately for **other new access**, including permissions requested by YAML or explicit port flags. Review every `[y/N]` prompt. `y` saves the displayed access for this project, not just this command; Enter declines. Prompts require standard input and stderr on a terminal.

- Initial requests can include public Mac CA roots, Git identity, named variable imports, looking up your SSH agent, outbound policy and TCP ports. Overridden settings don't themselves grant access.
- Once the Image is known, check the actual files and directories, resolved targets, access modes and SSH socket. Even a shell or `exec` command can receive tool shares selected by the Image's default command. An automatic build can already have completed before this review.
- An import approval covers the variable **name**, not one value. File grants cover particular sources and targets, not fixed contents. New targets, replacement files or links, a different agent socket or an upgrade to writes can need fresh approval. A write grant also covers matching read-only use.

If you choose **T** but decline a separate request for initial access, the Host doesn't save your trust decision. Declining a later request for files, directories or an SSH socket doesn't undo trust or permissions the Host already saved. Neither does a failed build or an incompatible join.

The Host stores trust and approved permissions under `~/.sbx/state/trust`. Disabling access in YAML doesn't erase a saved permission. Omitting a setting can restore an inherited default. If inputs change during review, inspect them again rather than assuming the same decision applies.

### Revoke trust

From the project root **on the Mac**, run `sbx trust revoke`. Verify the project and answer `y` to revoke trust and saved permissions. Future launches require a new decision. **Running commands retain access.** To end it, save everyone's work and [stop the Workspace](../how-tos/manage-disks.md#stop-an-active-workspace). Trusting it again doesn't let you join a run admitted under the old trust decision. Revocation doesn't remove local Images or recover data already copied.

## Files and credentials

| Location | What can happen |
| --- | --- |
| `/workspace` | Guest writes and deletions affect your Mac immediately, including `.git`, nested `.sbx` directories and build output. |
| `/workspace/.sbx` | The top-level settings and recipe are readable but mounted read-only, even on restricted and `--no-config` launches. Edit them on the Mac. |
| Unmounted guest home and `/tmp` | Compatible commands share files and saved logins until the Container ends. |
| [Approved Mac shares](../reference/configuration.md#additional-host-paths) | Writes to writable sources persist. A read-only mount still permits copying and disclosure. In-place Mac edits can reach a running guest. |

Check symbolic links **before approving**. A link in a selected read-only source path can share a target outside your home. A link *inside* a shared directory resolves in Linux instead. A link to `/workspace/file` can still reach a writable Mac file. Review directory contents, not just the chosen path.

`sbx` doesn't automatically transfer agent logins, but credentials in files, [variables](../reference/configuration.md#process-variables) or arguments can be read, saved or sent elsewhere. Forwarding an SSH agent lets guest commands request signatures. Claude settings can contain secrets and hooks. [Claude project history](../reference/configuration.md#claude-project-history) shares a whole writable directory, even with `-i`. All three are off by default.

## Network and trust

The Host runs the Workspace gateway. Name lookup, outbound permission and [TLS certificate trust](../reference/configuration.md#host-ca-trust) are separate decisions. DNS success doesn't authorize a connection. The [outbound policy](../reference/configuration.md#outbound-network-rules) can allow reachable private networks. [Forward and reverse ports](../reference/configuration.md#tcp-ports) work independently of that policy. Don't expose a service that implicitly trusts local clients unless the whole Workspace should have that trust.

`-i` separates guest writes, not the project, kernel, gateway or guest `localhost`. Use separate, non-overlapping projects for separate VMs and check for other shared Mac data. See [what commands share](workspace-lifecycle.md) and [when settings take effect](../reference/setting-lifetimes.md).

## What can become an Image

The Host alone [publishes Images and prepared roots](image-generations.md#how-a-new-workspace-gets-its-images). A running Container has no command to commit its disk or publish a cache. The Builder receives captured inputs, not a live project mount, tool logins or your forwarded agent. Its network is separate from the Workspace's.

This boundary doesn't make project files trustworthy. A command can edit ordinary source, Git state or files you later place in a recipe's build context. Review those changes before using them as build inputs. Trust permits future recipe changes without a prompt for each file.
