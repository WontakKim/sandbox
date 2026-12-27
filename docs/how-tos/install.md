# Install, update, or remove sbx

Choose which version of `sbx` you want to run before installing. You need an Apple Silicon Mac running macOS 26 or later. Image builds, including automatic first-use builds, require [Apple Container](https://github.com/apple/container/releases) **1.8.0**; installation doesn't enforce that version automatically.

| I want to… | Start here |
| --- | --- |
| Install the CLI and matching helpers from committed local `main` | [Build with Homebrew](../../README.md#installation) |
| Run local edits without reinstalling the CLI | [Run from a checkout](#run-from-a-checkout) |
| Install the published version with its own configuration paths | [Install Homebrew stable](#install-homebrew-stable) |

The checkout instructions require the current CLI together with matching `sbx-builder`, `sbx-network`, and `sbx-network-guest` helpers. Helpers from v0.1.2 don't understand `host-cas` or `--policy`.

In the procedures below, run each step separately and stop to fix any error before continuing.

## Before you switch

**Back up important guest files with your old CLI before closing sessions or upgrading.** The current checkout can [manage older disks by ID](manage-disks.md#identify-the-disk), but it can't reopen disks created without read-only protection for `/workspace/.sbx`. This includes disks from v0.1.2 and v0.3.0.

Check which executables your shell currently resolves. Both versions list the same three packaged images, so `sbx images` alone won't tell you which installation is active:

- `command -v sbx`
- `command -v sbx-network`
- `command -v sbx-builder`

If you're moving to the current checkout, [migrate the old paths](../reference/configuration.md#migrate-the-old-paths) before using the new CLI, even for `sbx images` or `sbx ls`. Preserve the entire state directory, not just your defaults.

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

2. **Build `sbx-builder`:**

   ```sh
   swift build \
     --package-path src/builder \
     --scratch-path dist/builder \
     --force-resolved-versions \
     -c release \
     --product sbx-builder
   ```

3. **Install `sbx-builder`** only after the build above succeeds:

   ```sh
   install -m 755 \
     dist/builder/release/sbx-builder \
     "$HOME/.local/bin/sbx-builder"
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

3. **List the packaged image definitions.** Expect `ubuntu`, `claude`, and `codex` with source `packaged`:

   ```sh
   uv run --locked sbx images
   ```

   [Check the status column](build-an-image.md#check-the-image-inventory) separately from the image definitions.

You can now follow the [quick start](../../README.md#quick-start), replacing `sbx` with `uv run --locked sbx` in Mac commands. Always pass your project's path with `-w`, for example `uv run --locked sbx ubuntu -w ~/Projects/example`. Otherwise, the guest can modify the `sbx` checkout itself.

If you want a standalone Python command, `uv tool install .` installs **only the CLI**. Re-run `uv tool install --reinstall .` after Python edits, and rebuild the native helpers separately whenever they change.

## Install Homebrew stable

**Check which version you're installing.** The checked-in formula selects v0.3.0, which uses `~/.sandbox/config.yaml` for Mac defaults and `.sbx/config.yml` for workspace port requests only. It ignores the current checkout's paths, including network restrictions. Don't mix versions after [moving your state](../reference/configuration.md#migrate-the-old-paths).

The older v0.1.2 release reads `~/.sandbox/config.toml` and ignores YAML. It lacks `--no-config` and automatic host CA import. Without configured defaults, `sbx -e .` on that release opens a **root shell** in stock Ubuntu.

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

Follow the instructions for your installed release, for example the [v0.3.0 quick start](https://github.com/WontakKim/sandbox/blob/v0.3.0/README.md#quick-start) or the [v0.1.2 run instructions](https://github.com/WontakKim/sandbox/blob/v0.1.2/README.md#run).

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

If you're [switching installations](#before-you-switch), back up important guest files before closing sessions. Close all running sessions, then follow **only** the steps for the tap you installed. These commands keep dependencies, `~/.sbx` (or `~/.sandbox` on older versions), images, and guest disks; to [permanently remove a guest disk](manage-disks.md#remove-a-stopped-disk), do that separately before uninstalling the CLI.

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
