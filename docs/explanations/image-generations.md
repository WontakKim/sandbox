# Why a rebuild leaves your disk unchanged

An **Image** supplies a base filesystem and default command. A **generation** identifies one verified build of that Image. Each [Workspace](workspace-lifecycle.md#disk-selection) has one persistent data disk with a slot for each Image name and configuration mode you use. Each slot pins a generation and keeps a writable **Snapshot**. Moving `:latest` doesn’t overwrite installed tools, guest files or credentials in that Snapshot.

## A rebuild in practice

Suppose you exit a persistent Codex Process and rebuild `codex`. If the rebuild produces a different verified identity, the next launch depends on which slot you choose:

| Launch | Build used |
| --- | --- |
| Reopen the same slot | The original generation and startup command recorded for that Image and mode. |
| Use an Image and mode for the first time on this disk | The current verified build for those settings, in a new slot. |
| Start a disposable VM with `-e` | The current verified build for the selected settings, without using a persistent Snapshot. |

A build's verified identity consists of the digests of its image index, manifest, and filesystem layers, together with its startup command. If a rebuilt ordinary image has the **same** verified identity, `sbx` reuses the current generation rather than publishing a new one.

A disposable VM still has read-write access to the same Mac project directory. Use a separate copy of the project for independent edits. To adopt a newer build in an existing slot, [test the new build and save guest files before replacing the disk](../how-tos/manage-disks.md#replace-a-disk-safely). **Replacing the disk discards every Snapshot, not just Codex’s.**

## How a new disk gets its image

`sbx` can build missing packaged images automatically on first use—for example, a first Codex launch can build Ubuntu and then Codex. A [custom image](../how-tos/build-an-image.md), by contrast, always requires an explicit build. Builds run in a separate builder VM with its own cache. Their build context is a snapshot of the validated recipe and its `COPY` inputs—never your workspace—and pinned agent download steps can also receive eligible host CAs as a temporary build secret.

When [host trust](../reference/configuration.md#host-ca-trust) is enabled and eligible Mac root certificates are present, `sbx` selects or builds a separate CA variant on top of the selected image. That variant adds the certificates only to the selected build; it leaves the ordinary `:latest` tag unchanged and does not add those roots to parent images.

A new Workspace also pins a managed Ubuntu generation to boot the VM, even if your command runs in a custom Image. The VM attaches a separate data disk. To create a Snapshot, `sbx` verifies and transfers the selected local Linux ARM64 build into the VM. A later launch reuses the Snapshot rather than importing a replacement. Keep both the VM’s Ubuntu generation and the selected slot’s generation available locally. If the slot pins a host CA variant, also keep the exact ordinary generation it was built from.

## Why the inventories differ

Because `sbx images` and `sbx ls ID` inspect different layers of state, their statuses do not always match:

- **[`sbx images`](../how-tos/build-an-image.md#check-the-image-inventory) reports ordinary tags.** Seeing `built` means only that the `sbx/<name>:latest` tag exists. It does not prove ownership, list host CA variants, or guarantee that a retained generation is still present and launchable.
- **[`sbx ls ID`](../how-tos/manage-disks.md#identify-the-disk) reports slots on retained disks.** An `update` notice means a different ordinary build or host CA variant is now recorded for that Image. The notice alone doesn’t block launch or change the slot’s generation or [access settings](../reference/setting-lifetimes.md#retained-disk).

If verification fails, `sbx` stops instead of silently substituting the latest image. Read the verification error to see which image or generation failed, since `sbx images` alone cannot tell you whether a retained generation is missing. Never delete generation tags or state records to clear a verification error.
