# Install, update, or remove sbx

Choose which version of `sbx` you want to run before installing. You need an Apple Silicon Mac running macOS 26 or later. Image builds, including automatic first-use builds, require [Apple Container](https://github.com/apple/container/releases) **1.8.0**; installation doesn't enforce that version automatically.

| I want to… | Start here |
| --- | --- |
| Install the CLI and matching helpers from committed local `main` | [Build with Homebrew](../../README.md#installation) |
| Run local edits without reinstalling the CLI | [Run from a checkout](#run-from-a-checkout) |
| Install the published version | [Install Homebrew stable](#install-homebrew-stable) |

For the Workspace runtime described here, use this checkout and its matching helpers. The local Homebrew build works only if your **committed `main` includes these changes**. Neither an unrelated `main` nor a stable release supplies helpers for a feature branch. `sbx-runtime` requires Apple Container 1.8.0 and formats a private ext4 data disk for each persistent Workspace. Allow space for the disk, image exports, and writable Snapshots.

In the procedures below, run each step separately and stop to fix any error before continuing.

## Check the VM init image

Before starting or restarting a persistent VM, make sure Apple Container's configured `vminit` image is cached locally for `linux/arm64`. It's separate from your `sbx` image. `sbx-runtime` checks the local cache before requesting a VM and won't pull a missing init image.

With the Apple Container 1.8.0 server running, check the reference on your Mac:

1. Run `container system property list`. Find the `image` value under `[vminit]`.
2. Replace `REFERENCE` with that value and run `container image inspect REFERENCE`. Check the exit status immediately with `echo $?`.

An exit status of `0` means Container found the reference locally. It can print `[]` on success because it hides infrastructure images. This check **doesn't verify the platform**. If the lookup fails or the platform is uncertain, don't launch until you've confirmed the cache includes the matching Linux ARM64 image. A failed boot can leave the disk in [`unresolved-create`](recover-a-workspace.md#1-identify-the-disk) even if no VM exists.

## Before you switch

**Back up important guest files from every Image and mode before switching.** If you can’t verify a disk, preserve it and its state. Don’t delete records to make an installation accept it.

Run `sbx --version` (or `sbx -v`) to check the CLI version. From a checkout, use `uv run --locked sbx --version`. Two installations can report the same version, so check which executables your shell resolves:

- `command -v sbx`
- `command -v sbx-network`
- `command -v sbx-builder`
- `command -v sbx-runtime`

After verifying your backups, exit all guest commands and [check that the VMs have stopped](manage-disks.md#decide-what-to-do) before switching installations. Both Homebrew installations share the same `sbx` keg, so [remove the old installation](#remove-a-homebrew-installation) before switching taps. Once you've switched, repeat the `command -v` checks above.

Use Homebrew 7 for either tap. Both taps build from source, so check that `swift --version` reports Swift 6.2 or later before installing or upgrading. Homebrew installs Go for the build, Python 3.14 and Container, but **doesn't pin Container to 1.8.0**. Review the dependency plan **before installing or upgrading**: if Homebrew would replace Container 1.8.0 with an incompatible version, stop and follow the checkout instructions with compatible helpers instead.

## Run from a checkout

Use a trusted `sbx` checkout, [uv](https://docs.astral.sh/uv/), and Python 3.11 or later. Run the commands below from the checkout root on your Mac. Keep the checkout, its `.venv`, and the installed helpers outside any workspace you share with a guest; placing them inside would let the guest modify code your Mac runs later.

### Install matching helpers

Skip this section only if matching Homebrew helpers are already first on `PATH`. Otherwise, use Swift 6.2 or later from the Command Line Tools or Xcode, Go 1.26 or later and internet access for dependencies and pinned Linux tools.

- Put only the Mac helpers `sbx-builder`, `sbx-runtime` and `sbx-network` on your Mac’s `PATH`. Image builds and default host CA checks require `sbx-builder`, even for a cached image.
- Every launch needs `sbx-network-guest` beside the **resolved** `sbx-network` executable. Persistent launches also need four static Linux ARM64 tools beside the **resolved** `sbx-runtime`: `sbx-guest`, `containerd`, `containerd-shim-runc-v2` and `runc`. Keep all Linux tools off the Mac’s `PATH`.
- Use real, nonempty files for those four tools, not symlinks. You or root must own them and their containing directory. Neither the directory nor the files may be group- or world-writable. Use mode `0755` for the tools.

**Run each command separately in the same shell. Stop on any error.** Don’t activate a partial build or reuse older files from `dist/`.

1. **Create a fresh private directory** outside your workspaces. Save the path printed by `printf` for future shells:

   ```sh
   helpers=$(mktemp -d "$HOME/sbx-helpers.XXXXXXXX")
   printf '%s\n' "$helpers"
   mkdir -m 700 "$helpers/bin" "$helpers/libexec"
   ```

2. **Build and stage both Swift helpers:**

   ```sh
   swift build \
     --package-path src/builder \
     --scratch-path dist/builder \
     --force-resolved-versions \
     -c release
   install -m 755 \
     dist/builder/release/sbx-builder \
     dist/builder/release/sbx-runtime \
     "$helpers/libexec/"
   ```

3. **Stage the four Workspace tools.** The [build script](../../src/guest/build.sh) builds `sbx-guest` and verifies the downloaded containerd archive and `runc` binary against pinned SHA-256 checksums:

   ```sh
   bash src/guest/build.sh "$helpers/libexec"
   ```

4. **Build both network helpers:**

   ```sh
   go -C src/network build -mod=readonly -o "$helpers/libexec/sbx-network" .
   CGO_ENABLED=0 GOOS=linux GOARCH=arm64 \
     go -C src/network build -mod=readonly -o "$helpers/libexec/sbx-network-guest" ./guest
   ```

5. **Link only the Mac helpers** into the directory you’ll add to `PATH`:

   ```sh
   ln -s ../libexec/sbx-builder "$helpers/bin/sbx-builder"
   ln -s ../libexec/sbx-runtime "$helpers/bin/sbx-runtime"
   ln -s ../libexec/sbx-network "$helpers/bin/sbx-network"
   ```

### Check the installation

If you built the helpers above, use the same shell or set `helpers` to the saved absolute path. Prepend only its `bin` directory in each Mac shell you use:

```sh
export PATH="$helpers/bin:$PATH"
```

Keep `container` on `PATH` as well. Run these checks to verify your setup (none of them launch a VM):

1. **Check the Container version.** Expect `1.8.0`:

   ```sh
   container --version
   ```

2. **Check the helper paths.** Run each command and confirm it resolves to your intended binary:

   - `command -v sbx-network`
   - `command -v sbx-builder`
   - `command -v sbx-runtime`

   Follow any symlinks and check the Linux companions in the [matching helper layout](#install-matching-helpers). `sbx images` alone doesn’t check them.

3. **List the packaged image definitions.** Expect `ubuntu`, `claude`, and `codex` with source `packaged`:

   ```sh
   uv run --locked sbx images
   ```

   [Check the status column](build-an-image.md#check-the-image-inventory) separately from the image definitions.

You can now follow the [quick start](../../README.md#quick-start), replacing `sbx` with `uv run --locked sbx` in Mac commands. Always pass your project's path with `-w`, for example `uv run --locked sbx ubuntu -w ~/Projects/example`. Otherwise, the guest can modify the `sbx` checkout itself.

If you want a standalone Python command, `uv tool install .` installs **only the CLI**. Re-run `uv tool install --reinstall .` after Python edits, and rebuild the native helpers separately whenever they change.

## Install Homebrew stable

**Check the [formula](../../Formula/sbx.rb) in the tap before installing.** `sbx` reads [Mac defaults and workspace settings](../reference/configuration.md) from `~/.sbx/config.yaml` and `.sbx/config.yaml`, respectively.

Homebrew compiles the stable release on your Mac. The full Xcode app is optional. If you don’t have Apple’s developer tools, run `xcode-select --install` and finish the installation. Confirm that `swift --version` reports Swift 6.2 or later. The repository doubles as the tap:

1. **Add the tap** using the explicit repository URL:

   ```sh
   brew tap wontakkim/sandbox \
     https://github.com/WontakKim/sandbox.git
   ```

2. **Review `Formula/sbx.rb` in the tap, then trust it.** Trust also applies to future updates:

   ```sh
   brew trust --formula wontakkim/sandbox/sbx
   ```

3. **Preview the installation** to check the dependency plan:

   ```sh
   brew install --dry-run wontakkim/sandbox/sbx
   ```

   Stop here if Homebrew would replace Container 1.8.0 with an incompatible version.

4. **Install `sbx`:**

   ```sh
   brew install wontakkim/sandbox/sbx
   ```

5. **Check the Container version.** Expect `1.8.0`:

   ```sh
   container --version
   ```

6. **List the available images.** Expect the three `packaged` definitions (`ubuntu`, `claude`, and `codex`):

   ```sh
   sbx images
   ```

Follow the quick start for the published version. Earlier releases may not include the Workspace runtime described in this checkout.

## Update a Homebrew installation

Updating `sbx` from the same tap doesn’t require you to stop persistent VMs first. The update doesn’t stop them for you. **Save everyone’s work.** To avoid leaving running commands without their original helpers, exit them and [check that their VMs have stopped](manage-disks.md#decide-what-to-do) before updating if possible. Exit disposable VMs (`-e`) separately. If you can’t verify a run, [check recovery](recover-a-workspace.md) before updating.

On the next persistent launch, this CLI checks [recorded runtime versions](manage-disks.md#resolve-a-runtime-version-mismatch) and asks before stopping mismatched runs. An unknown version blocks launch. The check doesn’t cover unrecorded runs or disposable VMs, and older binaries may not perform it.

Keep Container at 1.8.0. After either update path below, run `container --version` and `sbx images` again to verify the installation.

### Local build

The local tap uses a remote named `source` so `brew update` doesn't pull changes from your checkout automatically. Only committed changes on `main` are available.

Before updating, review the new local `main` commit and its formula. In an interactive terminal, leave `HOMEBREW_NO_ASK` unset and don't pass `--no-ask`. Decline any dependency changes that would replace Container 1.8.0:

1. **Pull committed `main` changes** into the local tap:

   ```sh
   git -C "$(brew --repository local/sbx)" \
     pull --ff-only source main
   ```

2. **Reinstall `sbx`** from the updated tap:

   ```sh
   brew reinstall local/sbx/sbx
   ```

### Stable release

1. **Update Homebrew metadata**, then review the updated formula in the tap:

   ```sh
   brew update
   ```

2. **Preview the upgrade** and confirm the dependency plan keeps Container 1.8.0:

   ```sh
   brew upgrade --dry-run wontakkim/sandbox/sbx
   ```

3. **Upgrade `sbx`** if the plan is compatible:

   ```sh
   brew upgrade wontakkim/sandbox/sbx
   ```

## Remove a Homebrew installation

Back up important guest files, exit all guest commands and verify that the VMs have stopped. Follow **only** the steps for the tap you installed. These commands keep dependencies, `~/.sbx`, images, and guest disks; to [permanently remove a guest disk](manage-disks.md#remove-a-stopped-disk), do that separately before uninstalling the CLI.

**Local build:**

1. Uninstall `sbx` without removing its dependencies:

   ```sh
   HOMEBREW_NO_AUTOREMOVE=1 brew uninstall local/sbx/sbx
   ```

2. Remove trust for the formula:

   ```sh
   brew untrust --formula local/sbx/sbx
   ```

3. Remove the local tap:

   ```sh
   brew untap local/sbx
   ```

**Stable release:**

1. Uninstall `sbx` without removing its dependencies:

   ```sh
   HOMEBREW_NO_AUTOREMOVE=1 brew uninstall wontakkim/sandbox/sbx
   ```

2. Remove trust for the formula:

   ```sh
   brew untrust --formula wontakkim/sandbox/sbx
   ```

3. Remove the tap:

   ```sh
   brew untap wontakkim/sandbox
   ```

Afterward, run `command -v sbx`. If it still prints a path, another `sbx` installation is still active in that shell.
