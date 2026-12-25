# Why a rebuild leaves your disk unchanged

An **image** supplies the starting filesystem and command for a new guest disk. A **generation** identifies a particular verified build of that image. If a rebuild produces the same verified image identity, `sbx` can reuse the current generation. Even when `:latest` moves to a different generation, the disk where you've installed tools or saved credentials stays unchanged.

## A rebuild in practice

Suppose you exit a persistent Codex sandbox and rebuild the image. If the verified image identity changes, these launches use different builds for the same project:

| Launch | Build used |
| --- | --- |
| Reopen the persistent sandbox | The original generation and command recorded for that disk. |
| Start a disposable sandbox with `-e` | The current verified build for the selected settings. |

The disposable VM still has write access to the same Mac project. Use a separate copy for independent edits. To adopt the new build permanently, [test it and save guest files before replacing the disk](../../README.md#replace-a-disk-safely).

## How a new disk gets its image

On first use, a packaged image can build automatically. For example, a first Codex launch can build Ubuntu, then Codex. A [custom image](../../README.md#build-a-local-image) requires an explicit build. The builder runs in a separate VM with its own cache. It receives a snapshot of the validated recipe and its `COPY` inputs, not your workspace.

With [host trust](../../README.md#control-host-ca-trust) enabled and eligible roots present, a separate variant adds those certificates to the selected build. It doesn't change the ordinary `:latest` image or add the roots to its parents.

During creation, an image lock prevents another `sbx` build from changing the selection. The launcher verifies the selected generation and records its identity and command. It releases the lock before the interactive session begins.

## Why the inventories differ

- **`sbx images` describes ordinary tags.** `built` means the tag exists. It doesn't prove ownership, show CA variants, or guarantee that a retained disk's original generation is still available.
- **`sbx ls` describes retained disks.** `update` means a different ordinary build or trust variant is recorded. The old disk can still work as long as its own generation and [access settings](../reference/setting-lifetimes.md) pass verification.

If verification fails, `sbx` doesn't silently substitute the latest image. Check the [image status](../../README.md#inspect-image-definitions-and-build-records) before rebuilding. Don't delete generation tags or state records to clear an error.
