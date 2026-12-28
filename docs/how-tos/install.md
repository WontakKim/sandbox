# Install, update, or remove sbx

Choose which version of `sbx` you want to run before installing. You need an Apple Silicon Mac running macOS 26 or later. Image builds, including automatic first-use builds, require [Apple Container](https://github.com/apple/container/releases) **1.8.0**; installation doesn't enforce that version automatically.

| I want to… | Start here |
| --- | --- |
| Install the CLI and matching helpers from committed local `main` | [Build with Homebrew](../../README.md#installation) |
| Run local edits without reinstalling the CLI | [Run from a checkout](#run-from-a-checkout) |
| Install the published version | [Install Homebrew stable](#install-homebrew-stable) |

Use matching `sbx-builder`, `sbx-runtime`, `sbx-network`, and `sbx-network-guest` helpers with the checkout. The `sbx-runtime` helper requires Apple Container 1.8.0 and creates new persistent disks by cloning local image snapshots. Keep `~/.sbx/state` on the same APFS volume as those snapshots.

In the procedures below, run each step separately and stop to fix any error before continuing.

## Check the VM init image

Before starting or restarting a persistent VM, make sure Apple Container's configured `vminit` image is cached locally for `linux/arm64`. It's separate from your `sbx` image. `sbx-runtime` checks the local cache before requesting a VM and won't pull a missing init image.

With the Apple Container 1.8.0 server running, check the reference on your Mac:

1. Run `container system property list`. Find the `image` value under `[vminit]`.
2. Replace `REFERENCE` with that value and run `container image inspect REFERENCE`. Check the exit status immediately with `echo $?`.

An exit status of `0` means Container found the reference locally. It can print `[]` on success because it hides infrastructure images. This check **doesn't verify the platform**. If the lookup fails or the platform is uncertain, don't launch until you've confirmed the cache includes the matching Linux ARM64 image. A failed boot can leave the disk in [`unresolved-create`](recover-a-session.md#1-identify-the-disk) even if no VM exists.

## Before you switch

**Back up important guest files before closing sessions.**

Check which executables your shell currently resolves. Both installations list the same three packaged images, so `sbx images` alone won't tell you which installation is active:

- `command -v sbx`
- `command -v sbx-network`
- `command -v sbx-builder`
- `command -v sbx-runtime`

After verifying your backups, close all running sessions before replacing any binaries. Both Homebrew installations share the same `sbx` keg, so [remove the old installation](#remove-a-homebrew-installation) before switching taps. Once you've switched, repeat the `command -v` checks above.

Use Homebrew 7 for either tap. Homebrew installs Python 3.14 and Container, but **doesn't pin Container to 1.8.0**. Review the dependency plan **before installing or upgrading**: if Homebrew would replace Container 1.8.0 with an incompatible version, stop and follow the checkout instructions with compatible helpers instead.

## Run from a checkout

Use a trusted `sbx` checkout, [uv](https://docs.astral.sh/uv/), and Python 3.11 or later. Run the commands below from the checkout root on your Mac. Keep the checkout, its `.venv`, and the installed helpers outside any workspace you share with a guest; placing them inside would let the guest modify code your Mac runs later.

### Install matching helpers

Skip this section if matching Homebrew helpers are already first on `PATH`. Otherwise, install Swift 6.2 or later and Go 1.26. Every launch requires `sbx-network` and the Linux ARM64 `sbx-network-guest` binary beside it. Image builds and default host CA checks also require `sbx-builder`, even for a cached image.

The steps below install or replace binaries under `~/.local/bin`. **Run each step separately, and stop if any command fails.** If a later step fails, earlier helpers may already have been replaced, leaving a partial or mismatched set. Fix the error and complete every step cleanly before launching. Never install an older binary left in `dist/`.

1. **Create `~/.local/bin`** if it doesn't exist yet:

   ```sh
   mkdir -p "$HOME/.local/bin"
   ```

2. **Build both Swift helpers:**

   ```sh
   swift build \
     --package-path src/builder \
     --scratch-path dist/builder \
     --force-resolved-versions \
     -c release
   ```

3. **Install `sbx-builder` and `sbx-runtime`** only after the build above succeeds:

   ```sh
   install -m 755 \
     dist/builder/release/sbx-builder \
     dist/builder/release/sbx-runtime \
     "$HOME/.local/bin/"
   ```

4. **Build and install `sbx-network`:**

   ```sh
   go -C src/network build \
     -mod=readonly \
     -o "$HOME/.local/bin/sbx-network" \
     .
   ```

5. **Build and install `sbx-network-guest`** for Linux ARM64 beside `sbx-network`:

   ```sh
   CGO_ENABLED=0 GOOS=linux GOARCH=arm64 \
     go -C src/network build \
     -mod=readonly \
     -o "$HOME/.local/bin/sbx-network-guest" \
     ./guest
   ```

### Check the installation

If you built the helpers above, prepend `~/.local/bin` to `PATH` in each Mac shell you use:

```sh
export PATH="$HOME/.local/bin:$PATH"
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

3. **List the packaged image definitions.** Expect `ubuntu`, `claude`, and `codex` with source `packaged`:

   ```sh
   uv run --locked sbx images
   ```

   [Check the status column](build-an-image.md#check-the-image-inventory) separately from the image definitions.

You can now follow the [quick start](../../README.md#quick-start), replacing `sbx` with `uv run --locked sbx` in Mac commands. Always pass your project's path with `-w`, for example `uv run --locked sbx ubuntu -w ~/Projects/example`. Otherwise, the guest can modify the `sbx` checkout itself.

If you want a standalone Python command, `uv tool install .` installs **only the CLI**. Re-run `uv tool install --reinstall .` after Python edits, and rebuild the native helpers separately whenever they change.

## Install Homebrew stable

**Check the [formula](../../Formula/sbx.rb) in the tap before installing.** `sbx` reads [Mac defaults and workspace settings](../reference/configuration.md) from `~/.sbx/config.yaml` and `.sbx/config.yaml`, respectively.

The bottle targets Apple Silicon on macOS 26 (`arm64_tahoe`), and a source build requires Xcode 26 or later. The repository doubles as the tap:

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

Follow the [quick start](../../README.md#quick-start) to open an Ubuntu shell.

## Update a Homebrew installation

Close all running sessions before updating. Homebrew links the CLI and host helpers, while the guest binary stays beside `sbx-network` rather than on `PATH`. After either update path below, run `container --version` and `sbx images` again to verify the installation.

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

Back up important guest files and close all running sessions, then follow **only** the steps for the tap you installed. These commands keep dependencies, `~/.sbx`, images, and guest disks; to [permanently remove a guest disk](manage-disks.md#remove-a-stopped-disk), do that separately before uninstalling the CLI.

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
