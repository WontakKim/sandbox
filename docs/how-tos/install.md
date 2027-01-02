# Install, update, or remove sbx

To run the code you're reading, [build the checkout](#run-from-a-checkout). Use [Homebrew HEAD](#build-with-homebrew) only if the tap's committed `main` contains the revision you want. The [formula](../../Formula/sbx.rb) has no stable source pinned here. Don't use a version number or a public tap as evidence that it contains this implementation.

## Requirements

- Apple silicon, macOS Tahoe (26) or later, and permission to use Apple's Virtualization.framework. Run as a regular user.
- Apple developer tools for `make`, C compilation and local code signing. If missing, run `xcode-select --install` and complete setup. For checkout builds, check `go version` against [go.mod](../../go.mod) (Go 1.26.8 or later).
- A canonical home directory you own without group or other write access. Keep `~/.sbx` on APFS, with caches and runtime storage on the same volume for cloning. Allow space for [packed Images, prepared roots and temporary writes](manage-disks.md#budget-disk-space).
- Network access for Go dependencies, pinned build tools and system resources. First-use Image builds also need registry and package access. You don't need Docker, a separate VM manager or a running Builder to assemble the system images.

Keep the checkout, installation and `~/.sbx` outside every shared project and writable share. A guest could change code you later run on your Mac. Launch rejects a project overlapping the installation or private storage.

## Run from a checkout

Use a fresh, trusted checkout on the revision you want. Run each command from its root in the same Mac shell. Stop on any error. Leave `build/system` absent: the assembler won't replace an existing output directory.

1. **Build and sign.**

   ```sh
   make build
   ```

   This generates protocol bindings, builds `build/sbx` and `build/sbx-host` for Darwin ARM64, signs and verifies the Host with the virtualization entitlement, and cross-compiles `build/sbx-guest` for Linux ARM64.

2. **Assemble the system images.**

   ```sh
   make system-image
   ```

   The [assembler](../../scripts/system/main.go) verifies pinned inputs including a prebuilt kernel, Alpine and Ubuntu filesystems, runc and BuildKit. It embeds the Guest in both system disks. To supply the raw resources locally, use `make system-image SYSTEM_INPUTS=/absolute/path/to/resources` instead. Under that directory, place each unmodified download at `RESOURCE/UPSTREAM_FILENAME`, using the resource names `kata`, `alpine`, `ubuntu`, `runc` and `buildkit` and the filenames in the assembler URLs. This doesn't supply Go modules or the [protocol compiler](../../scripts/proto.sh).

3. **Make the CLI available in this shell.** From the checkout root:

   ```sh
   export PATH="$PWD/build:$PATH"
   ```

   In other shells use the same absolute build path. Keep `sbx`, `sbx-host` and `system/` together. `system/` contains read-only `kernel`, `runtime.ext4` and `builder.ext4`. A symlink to `sbx` can point into this layout; don't copy the CLI alone. Run only `sbx`, not the Host or Linux Guest.

## Check the installation

Change to a **separate empty project**, not a parent or child of the installation. The [quick start](../../README.md#quick-start) shows how to create one. From there run:

```sh
command -v sbx
sbx --version
sbx --help
sbx images --format json
```

Confirm the intended executable, version and `run`, `shell`, `exec` usage. Expect `builtin` entries for `ubuntu`, `claude`, `codex` and `pi`. In fresh storage they show `available`. Check for [inventory warnings](build-an-image.md#check-the-image-inventory). These commands don't boot a VM. Use the quick start to check a real launch.

## Build with Homebrew

The formula builds from source on the Mac, using Go as a build dependency. It links only `sbx` into `bin` and keeps the Host and `system/` beside the real CLI in `libexec`.

**Review the tap and formula first.** `--HEAD` reads the `main` branch of the tap repository itself, not arbitrary checkout edits. Don't proceed if that branch doesn't contain the reviewed Go sources and formula. Trusting a formula also affects future updates. Use Homebrew with formula trust support and an unused local tap name. From the root of the repository containing the reviewed local `main`:

```sh
git clone --origin source --branch main --single-branch "file://$PWD" \
  "$(brew --repository)/Library/Taps/local/homebrew-sbx"
brew trust --formula local/sbx/sbx
brew install --dry-run --HEAD local/sbx/sbx
```

Check the proposed dependencies. If acceptable, run `brew install --HEAD local/sbx/sbx` and [check the installation](#check-the-installation). For a stable build, wait for a reviewed [source release](../development/release.md) with a matching formula and follow that version's instructions.

## Update an installation

Save work, exit commands and [verify shutdown](manage-disks.md#identify-the-workspace) before replacing any files. Resolve [recovery issues](recover-a-workspace.md) first.

- **Checkout:** Repeat both build steps in a fresh checkout, then update your `PATH`. Compiling the Guest alone doesn't update existing system disks.
- **Local tap:** Review the new committed `main` and formula. Run `git -C "$(brew --repository local/sbx)" pull --ff-only source main`, then `brew reinstall local/sbx/sbx` for the installed HEAD formula.

Repeat the installation checks before sharing a project.

## Remove a Homebrew installation

Save work and verify shutdown first. [Prune prepared caches](manage-disks.md#inspect-and-prune-prepared-caches) before uninstalling if desired. For the local tap above, these commands remove the package, formula trust and tap, not dependencies, project files or private data under `~/.sbx`:

```sh
HOMEBREW_NO_AUTOREMOVE=1 brew uninstall local/sbx/sbx
brew untrust --formula local/sbx/sbx
brew untap local/sbx
```

For a checkout build, remove its `build` entry from `PATH`. Run `command -v sbx` to check whether another installation is still selected.
