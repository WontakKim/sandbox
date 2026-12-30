# When image changes take effect

An **Image** supplies a base filesystem and default command. A **generation** identifies one verified build. A running [Environment](workspace-lifecycle.md) uses a specific generation, not a live view of a changing `:latest` tag. You can build a new version without replacing another terminal’s filesystem.

## A rebuild in practice

Suppose your project’s `.sbx/Containerfile` adds Ruby to Claude. You change the recipe on your Mac while `sbx` is running. The next `sbx` checks the inputs and can build a new generation. If that conflicts with an active Environment for the same Image, the launch stops rather than switching builds or silently running the old one. `-i` doesn’t bypass the conflict. Save your work, exit the Workspace’s Processes and launch again.

`sbx` compares the recipe bytes, names and contents of explicit `COPY` inputs, managed parent generation, Image scope and name, target platform and build rules. A Workspace Image also depends on the resolved directory path, device and inode. Identical recipes in different projects therefore have separate build records and caches. Use a [global Image](../how-tos/build-an-image.md#share-an-image-between-projects) to reuse one definition across projects.

- Editing source outside the captured inputs, touching a file without changing its contents, or switching Git branches alone doesn’t trigger a rebuild. A different recipe or copied file on the new branch does.
- Remote changes behind a public base tag or package URL aren’t changes to the captured inputs. Pin dependencies where reproducibility matters. An explicit build requests a build, not a guarantee of fresh downloads.
- A changed input can still yield identical output. `sbx` compares the image index and manifest digests, layer identities and startup command. It can reuse an identical verified generation.

[Host CA import](../reference/configuration.md#host-ca-trust) can select a separate variant of the final Image without changing its ordinary tag or installing those roots in its parent. A change in trust can block a join even when the recipe hasn’t changed.

## How a new Workspace gets its Images

Your Mac controls what becomes a trusted local Image. `sbx` captures the recipe and its explicit inputs, builds in a separate VM and verifies the result before publication. A Workspace cannot publish a running Environment as an Image. Verification checks identity and structure, **not whether a recipe is safe**.

`sbx` prepares the verified Images in a dedicated VM without mounting the actual project, forwarding your agent or starting your workload. It imports and unpacks layers, checks the inventory and publishes the disk only after shutdown and detachment checks. This **prepared cache** holds filesystem data, not a running VM, terminal or saved session.

- The builtin cache groups managed Ubuntu and available builtin agent builds. It doesn’t require you to download every agent first.
- A global or workspace cache starts from a clone of the builtin cache and adds the selected Image. Changes to the included generations, trust variant, parent cache or guest storage requirements can require a different cache even when your recipe is unchanged.
- For a new Workspace, `sbx` uses an APFS copy-on-write clone as the writable runtime disk. Linux sees an ext4 filesystem. The VM uses a managed Ubuntu Image for administration, separate from the Environment that runs your command. A running VM can import another verified Image from the Mac if it isn’t already on the runtime disk.

Runtime changes never flow back into prepared caches or the host image store. [Pruning caches](../how-tos/manage-disks.md#inspect-and-prune-prepared-caches) doesn’t stop a running clone. A later start can prepare a missing cache from verified local Images without rebuilding them.

## Why the inventories differ

- [`sbx images`](../how-tos/build-an-image.md#check-the-image-inventory) reports ordinary builds, not trust variants, caches or running Environments.
- `sbx cache ls` reports published prepared disks. Multiple generations can have the same source and name.
- [`sbx ls ID`](../how-tos/manage-disks.md#identify-the-workspace) reports the Environments and ports of one Workspace. An `update` notice means a different build is recorded, not that `sbx` changed a running Environment.

Keep managed tags, immutable generations and state records intact. If verification fails, inspect the diagnostic rather than trying to repair a binding by retagging an Image.
