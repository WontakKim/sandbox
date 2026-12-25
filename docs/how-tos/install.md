# Install, update, or remove sbx

Choose the version you want to run before installing. Use an Apple Silicon Mac with macOS 26 or later and [Apple Container](https://github.com/apple/container/releases) 1.8.0. First-use image builds also require that Container version.

| I want to… | Start here |
| --- | --- |
| Install the CLI and matching helpers from committed local `main` | [Build with Homebrew](../../README.md#installation) |
| Run local edits without reinstalling the CLI | [Run from a checkout](#run-from-a-checkout) |
| Install the published version, which uses TOML rather than YAML | [Install Homebrew stable](#install-homebrew-stable) |

The checkout instructions assume the current CLI, `sbx-builder`, and both network binaries. The v0.1.2 helpers don't understand `host-cas` or `--policy`.

## Before you switch

**If you're upgrading from v0.1.2, copy important guest files off the old disks while v0.1.2 is still installed.** Do this before closing sessions. The current checkout can [manage legacy disks by ID](manage-disks.md#identify-the-disk) but can't reopen them.

Check which executables your shell selects. Both versions list the same three packaged images, so `sbx images` alone can't tell you which installation is active.

```sh
command -v sbx
command -v sbx-network
command -v sbx-builder
```

Once you've verified your backups, close all sessions before replacing binaries. The two Homebrew installations share the same `sbx` keg. [Remove the old installation](#remove-a-homebrew-installation) before switching taps.

After switching, repeat the path checks. When moving to the checkout, [migrate TOML defaults](../reference/configuration.md#migrate-from-toml) before the first launch or build.

Use Homebrew 7 for either tap. Homebrew supplies Python 3.14 and Container but doesn't pin Container to 1.8.0. Review the dependency plan **before installing or upgrading**. If it would replace 1.8.0 with an incompatible version, stop and use the source instructions with compatible helpers instead.

## Run from a checkout

Use a trusted checkout, [uv](https://docs.astral.sh/uv/), and Python 3.11 or later. Run the commands below from the checkout root on the Mac. Keep the checkout, its `.venv`, and the installed helpers outside any workspace you give the guest. The guest can change files in that workspace.

### Install matching helpers

Skip the build if the matching Homebrew helpers are already first on `PATH`. Otherwise, use Swift 6.2 or later and Go 1.26. Every launch needs `sbx-network` and the Linux ARM64 `sbx-network-guest` beside it. Builds and default host CA checks also need `sbx-builder`, even for a cached image.

The following commands install or replace binaries under `~/.local/bin`. If a step fails, some helpers may already have been replaced. Fix the error and rerun the entire block successfully before launching. Don't install an older binary left in `dist/`.

```sh
mkdir -p "$HOME/.local/bin" &&
  swift build --package-path src/builder --scratch-path dist/builder --force-resolved-versions -c release --product sbx-builder &&
  install -m 755 dist/builder/release/sbx-builder "$HOME/.local/bin/sbx-builder" &&
  go -C src/network build -mod=readonly -o "$HOME/.local/bin/sbx-network" . &&
  CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go -C src/network build -mod=readonly -o "$HOME/.local/bin/sbx-network-guest" ./guest
```

### Check the installation

If you built the helpers above, run `export PATH="$HOME/.local/bin:$PATH"` in each Mac shell you use. Keep `container` on `PATH` too. These checks don't launch a VM:

```sh
container --version
command -v sbx-network
command -v sbx-builder
uv run --locked sbx images
```

Expect Container `1.8.0`, the intended helper paths, and three `packaged` definitions: `ubuntu`, `claude`, and `codex`. [Check the status column](build-an-image.md#check-the-image-inventory) separately from the definitions.

Follow the [quick start](../../README.md#quick-start), replacing `sbx` with `uv run --locked sbx` in Mac commands. For example, use `uv run --locked sbx ubuntu ~/Projects/example`, not `uv run --locked sbx .` from the launcher checkout.

For a standalone Python command, `uv tool install .` installs **only the CLI**. Refresh it with `uv tool install --reinstall .` after edits. Rebuild the native helpers separately when they change.

## Install Homebrew stable

**Stable v0.1.2 is not the version described by the checkout guides.** It reads `~/.sandbox/config.toml` and ignores all of `config.yaml`, including network restrictions. It has no `--no-config` or automatic host CA import. Without configured defaults, `sbx -e .` opens a **root shell** in stock Ubuntu.

The bottle targets Apple Silicon on macOS 26 (`arm64_tahoe`). A source build requires Xcode 26 or later. The repository doubles as the tap. Add it with the explicit URL:

```sh
brew tap wontakkim/sandbox https://github.com/WontakKim/sandbox.git
```

Review `Formula/sbx.rb` in the tap before trusting it. Trust also applies to future updates. Preview the installation:

```sh
brew trust --formula wontakkim/sandbox/sbx &&
  brew install --dry-run wontakkim/sandbox/sbx
```

If the plan is compatible, install and check the result:

```sh
brew install wontakkim/sandbox/sbx
container --version
sbx images
```

Expect Container `1.8.0` and the three packaged definitions. Use the [v0.1.2 run instructions](https://github.com/WontakKim/sandbox/blob/v0.1.2/README.md#run) for that release.

## Update a Homebrew installation

Close running sessions first. After either update, check `container --version` and `sbx images` again. Homebrew links the CLI and host helpers. The guest binary stays beside the network executable, not on `PATH`.

### Local build

The local tap uses a remote named `source` so `brew update` won't pull changes from your checkout automatically. Review the new local `main` commit and its formula first. Only committed changes are available. In an interactive terminal, leave `HOMEBREW_NO_ASK` unset and don't use `--no-ask`. Decline dependency changes that would replace Container 1.8.0.

```sh
git -C "$(brew --repository local/sbx)" pull --ff-only source main &&
  brew reinstall local/sbx/sbx
```

### Stable release

Run `brew update`, review the updated formula, then run `brew upgrade --dry-run wontakkim/sandbox/sbx`. If the dependency plan is compatible, run `brew upgrade wontakkim/sandbox/sbx`.

## Remove a Homebrew installation

If you're [switching installations](#before-you-switch), back up guest files before closing sessions. Close all sessions, then choose **only** the block for the tap you used. These commands keep dependencies, `~/.sandbox`, images, and guest disks. To [permanently remove a guest disk](manage-disks.md#remove-a-stopped-disk), do that separately before uninstalling the CLI.

Local build:

```sh
HOMEBREW_NO_AUTOREMOVE=1 brew uninstall local/sbx/sbx &&
  brew untrust --formula local/sbx/sbx &&
  brew untap local/sbx
```

Stable release:

```sh
HOMEBREW_NO_AUTOREMOVE=1 brew uninstall wontakkim/sandbox/sbx &&
  brew untrust --formula wontakkim/sandbox/sbx &&
  brew untap wontakkim/sandbox
```

Run `command -v sbx` again. If it still prints a path, another installation is available in that shell.
