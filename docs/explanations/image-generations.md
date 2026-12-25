# Why a rebuild leaves your disk unchanged

An **image** supplies the base filesystem and default command for a new guest disk, while a **generation** identifies one particular verified build of that image. Once a persistent disk is created, it keeps its original generation and command even when `:latest` moves to a newer build. Pinning each disk this way prevents a rebuild from overwriting tools you installed or credentials you saved inside the guest.

## A rebuild in practice

Suppose you exit a persistent Codex sandbox and rebuild the `codex` image. If the rebuild produces a different verified image identity, the next launch depends on whether you reopen the persistent disk or start a disposable VM:

| Launch | Build used |
| --- | --- |
| Reopen the persistent sandbox | The original generation and startup command recorded for that disk. |
| Start a disposable sandbox with `-e` | The current verified build for the selected settings. |

A build's verified identity consists of the digests of its image index, manifest, and filesystem layers, together with its startup command. If a rebuilt ordinary image has the **same** verified identity, `sbx` reuses the current generation rather than publishing a new one.

Keep in mind that a disposable VM still has read-write access to the same Mac project directory; use a separate copy of the project if you want to make independent edits. To adopt a newer build for a persistent sandbox, [test the new build and save guest files before replacing the disk](../how-tos/manage-disks.md#replace-a-disk-safely).

## How a new disk gets its image

`sbx` can build missing packaged images automatically on first use—for example, a first Codex launch can build Ubuntu and then Codex. A [custom image](../how-tos/build-an-image.md), by contrast, always requires an explicit build. Builds run in a separate builder VM with its own cache. Their build context is a snapshot of the validated recipe and its `COPY` inputs—never your workspace—and pinned agent download steps can also receive eligible host CAs as a temporary build secret.

When [host trust](../reference/configuration.md#host-ca-trust) is enabled and eligible Mac root certificates are present, `sbx` selects or builds a separate CA variant on top of the selected image. That variant adds the certificates only to the selected build; it leaves the ordinary `:latest` tag unchanged and does not add those roots to parent images.

While a new disk is being created, an image lock prevents another `sbx` build from changing the selection underneath it. Under that lock, the launcher verifies the chosen generation and saves its identity and startup command in the disk's record, then releases the lock before the interactive session begins.

## Why the inventories differ

Because `sbx images` and `sbx ls` inspect different layers of state, their statuses do not always match:

- **[`sbx images`](../how-tos/build-an-image.md#check-the-image-inventory) reports ordinary tags.** Seeing `built` means only that the `sbx/<name>:latest` tag exists. It does not prove ownership, list host CA variants, or guarantee that a retained disk's original generation is still present and launchable.
- **[`sbx ls`](../how-tos/manage-disks.md#identify-the-disk) reports retained disks.** Seeing `update` means a different ordinary build or host CA variant is now recorded for that image. The existing disk can still launch as long as its own recorded generation and [access settings](../reference/setting-lifetimes.md#retained-disk) pass verification.

If verification fails, `sbx` stops instead of silently substituting the latest image. Read the verification error to see which image or generation failed, since `sbx images` alone cannot tell you whether a retained generation is missing. Never delete generation tags or state records to clear a verification error.
