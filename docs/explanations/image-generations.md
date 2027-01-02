# When image changes take effect

An Image supplies a filesystem and default command. A [running Container](workspace-lifecycle.md) uses a particular Image manifest, not a live view of a recipe. You can rebuild without changing another terminal's filesystem. Only a new launch can use the new build.

## A rebuild in practice

Suppose your trusted project's `.sbx/Containerfile` installs Ruby. You edit it on your Mac to add another package. The next configured launch without `--image` can build the changed recipe. A different manifest gets a separate Container in the same Workspace if [join checks](../reference/setting-lifetimes.md#running-workspace) pass. The first shell keeps its original filesystem. If the output is identical, a compatible shared Container can still be reused.

The Host distinguishes **what to build** from **what to run**:

- The build input digest covers the recipe bytes, explicit `COPY` paths and contents, Image reference, managed parent manifest digest and target platform. A workspace reference includes the Workspace ID, so identical recipes in different projects are separate Images. Identical OCI blobs can still share storage.
- Touching a file without changing its contents or changing unrelated project source doesn't require a rebuild. Changing branches matters when it changes captured inputs. Remote changes behind a tag or URL aren't detected by comparing local inputs. Pin dependencies where reproducibility matters.
- A verified matching build avoids starting a Builder. An [explicit build](../how-tos/build-an-image.md#choose-a-parent) requests a rebuild, not a promise of newer packages. Global launches always use the published build; editing the global recipe alone doesn't update it.

## How a new Workspace gets its Images

1. **Build when needed.** A separate Ubuntu VM runs BuildKit's OCI worker with a captured context and access to the approved parent. It exports blobs into private staging. Its temporary work disk and build cache aren't reused across builds.
2. **Publish on the Mac.** Only the Host can update the local OCI store. It rechecks authority and inputs, verifies the staged result, including platform, manifest, configuration, blob digests, sizes and ordered layer contents, and atomically replaces `~/.sbx/images/store/index.json`. This checks identity and structure, not the safety of the software. Shared and in-use blobs must survive cleanup.
3. **Prepare on first use.** Building alone leaves a packed Image. A separate, networkless preparation VM uses the runtime system image to apply verified layers to an ext4 filesystem without your project, SSH agent or workload. A compatible prepared parent can seed an APFS clone so only additional layers need applying. Otherwise preparation starts from packed layers. The Host publishes the verified root and metadata after shutdown and detachment checks.
4. **Run from a read-only clone.** The Workspace gets only the selected roots, not the whole store or Prepared Cache. The Guest uses the clone as a read-only OverlayFS base. All Containers share the Workspace's one temporary runtime disk, with a separate writable layer for each Container. A running VM can mount another Image without restarting existing Containers.

**Guest-only changes never become an Image or prepared root.** There is no commit-from-Container operation. Edits to writable Mac files do survive and can affect code or inputs you later choose to build. Review those files separately from the [Host publication checks](host-access.md#what-can-become-an-image).

## Why the inventories differ

- [`sbx images`](../how-tos/build-an-image.md#check-the-image-inventory) compares definitions, packed builds and matching prepared roots for named Images and the current project.
- [`sbx cache ls`](../how-tos/manage-disks.md#inspect-and-prune-prepared-caches) lists prepared disks by reference across projects. A disk can remain after its packed manifest is superseded. Pruning doesn't change the packed build or a running clone.
- `sbx ls` and `sbx ps` report Workspaces and Processes, not build freshness. The same Image label on two rows doesn't establish that they share a writable filesystem.

After removing a current cache, the next launch needing a new clone can prepare it from the verified packed Image without rebuilding. A running Workspace that already mounted that manifest can keep using its clone.
