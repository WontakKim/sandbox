# Why a rebuild leaves your disk unchanged

An **image** supplies the starting filesystem and command for a new guest disk. A **generation** identifies a particular verified build of that image. A persistent disk keeps the generation and command it started with, even when `:latest` moves. That keeps a rebuild from replacing files you've installed or credentials you've saved in the guest.

## A rebuild in practice

Suppose you exit a persistent Codex sandbox and rebuild the image. If the verified image identity changes, these launches use different builds for the same project:

| Launch | Build used |
| --- | --- |
| Reopen the persistent sandbox | The original generation and command recorded for that disk. |
| Start a disposable sandbox with `-e` | The current verified build for the selected settings. |

The verified identity includes the digests of the image index, manifest, and filesystem layers, plus the startup command. If the rebuilt ordinary image has the **same** identity, `sbx` reuses its current generation.

The disposable VM still has write access to the same Mac project. Use a separate copy for independent edits. To adopt a different build permanently, [test it and save guest files before replacing the disk](../how-tos/manage-disks.md#replace-a-disk-safely).

## How a new disk gets its image

A first Codex launch can build Ubuntu, then Codex. Missing packaged images can build automatically, but a [custom image](../how-tos/build-an-image.md) requires an explicit build. The builder runs in a separate VM with its own cache. It receives a snapshot of the validated recipe and its `COPY` inputs, not your workspace.

With [host trust](../reference/configuration.md#host-ca-trust) enabled and eligible roots present, a separate variant adds those certificates to the selected build. It doesn't change the ordinary `:latest` image or add the roots to its parents.

During creation, an image lock prevents another `sbx` build from changing the selection. The launcher verifies the selected generation and records its identity and command. It releases the lock before the interactive session begins.

## Why the inventories differ

- **[`sbx images`](../how-tos/build-an-image.md#check-the-image-inventory) describes ordinary tags.** `built` means the tag exists. It doesn't prove ownership, show CA variants, or guarantee that a retained disk's original generation is still available.
- **[`sbx ls`](../how-tos/manage-disks.md#identify-the-disk) describes retained disks.** `update` means a different ordinary build or trust variant is recorded. The old disk can still work as long as its own generation and [access settings](../reference/setting-lifetimes.md#retained-disk) pass verification.

If verification fails, `sbx` doesn't silently substitute the latest image. Read the verification error first to identify which image or generation failed. `sbx images` alone can't tell you whether a retained generation is missing. Don't delete generation tags or state records to clear an error.
