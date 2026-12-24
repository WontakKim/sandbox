# sbx

**`sbx .` now keeps a project sandbox by default.** The last confirmed exit stops the VM, but the disk can retain credentials, installed tools and other guest files. With no [configured defaults](#set-local-defaults), `sbx DIRECTORY` means `sbx ubuntu DIRECTORY`. Use `sbx -e .` for a disposable VM with the same image selection. Both modes now default to managed Ubuntu, not a root shell in stock Ubuntu.

Each sandbox runs in a Linux ARM64 VM on an Apple Silicon Mac and starts in the directory shared at `/workspace`.

**The directory is writable, not a copy.** Changes and deletions affect your Mac immediately and survive exit. Choose a project directory without secrets. `sbx` doesn't automatically share your environment, credentials or SSH agent, but files inside the selected directory are accessible to the guest. `sbx` refuses to share `~/.sandbox`, anything inside it or any directory that contains it (including your home), even before first use. `~/.sandbox` must not be a symlink.

## Install with Homebrew

Use an Apple Silicon Mac with macOS 26 or later and Homebrew 7 on your `PATH`. Homebrew supplies `python@3.14` and `container` to run `sbx`. **Image builds, including first-use builds, require [Apple Container](https://github.com/apple/container/releases) 1.8.0 exactly.** Homebrew's `container` formula isn't pinned. Review dependency changes before installing or upgrading. If Homebrew would install a different version, use Container 1.8.0, [install the helpers manually](#install-the-helpers) and [run from a checkout](#run-from-a-checkout) instead.

**Stable v0.1.2** still uses TOML and starts stock Ubuntu for an unconfigured `sbx -e .`. To use YAML and `--no-config`, [run from a checkout](#run-from-a-checkout) and [migrate your defaults](#set-local-defaults) if you have a TOML file.

Choose one installation. A local `--HEAD` build and a release share the same `sbx` keg. Remove the previous installation before switching and check that nothing shadows `sbx`, `sbx-network` or `sbx-builder` on `PATH`.

### Install a release

After the [first release](#publish-a-release) reaches `main`, this public GitHub repository doubles as the tap. Replace `OWNER/REPO` with its GitHub name. In tap and formula names only, use lowercase and omit any `homebrew-` or `linuxbrew-` prefix from `REPO`. The explicit URL prevents Homebrew from looking for a separate repository.

```sh
brew tap OWNER/REPO https://github.com/OWNER/REPO.git
```

Review `Formula/sbx.rb` and trust only that formula, including future updates from this tap. Preview the install before proceeding:

```sh
brew trust --formula OWNER/REPO/sbx
brew install --dry-run OWNER/REPO/sbx
```

The release provides an `arm64_tahoe` bottle for macOS 26. If Homebrew builds from source, select Xcode 26 or later (Swift 6.2+); Homebrew supplies Go 1.26 or later. If the plan looks right, install and check the result:

```sh
brew install OWNER/REPO/sbx
container --version
sbx images
```

`sbx images` should show `ubuntu`, `claude` and `codex` as `packaged` without starting a VM.

To update, run `brew update` and `brew upgrade --dry-run OWNER/REPO/sbx`. Review the updated formula and dependency plan, then run `brew upgrade OWNER/REPO/sbx` and check `container --version` again.

### Build from a local checkout

With Xcode 26 or later selected, review the local `main` commit, including `Formula/sbx.rb`. From the root of the trusted checkout, check that `local/sbx` is unused and create a private tap from committed files only. Naming its remote `source` instead of `origin` keeps `brew update` from automatically loading changes from your checkout.

```sh
git clone --origin source --branch main --single-branch "file://$PWD" "$(brew --repository)/Library/Taps/local/homebrew-sbx" &&
  brew trust --formula local/sbx/sbx &&
  brew install --dry-run --HEAD local/sbx/sbx
```

If the dependency plan preserves Container 1.8.0, build and check the installation:

```sh
brew install --HEAD local/sbx/sbx
container --version
sbx images
```

`sbx images` should list `ubuntu`, `claude` and `codex` with `packaged` in the `SOURCE` column without starting a VM. [Image status](#inspect-image-definitions-and-build-records) depends on your local tags. Homebrew links `sbx`, `sbx-network` and `sbx-builder` on the Mac. The Linux guest helper stays beside the real network executable inside the package. Running `sbx` needs neither `uv` nor the checkout.

To update, review the new `main` commit in the original checkout, then fast-forward the tap and rebuild. `brew reinstall` reuses the HEAD installation. Run it in an interactive terminal with `HOMEBREW_NO_ASK` unset and without `--no-ask`; otherwise Homebrew can skip confirmation. Review any proposed dependency changes and answer `n` if they would replace Container 1.8.0 with another version. This keeps your working installation.

```sh
git -C "$(brew --repository local/sbx)" pull --ff-only source main &&
  brew reinstall local/sbx/sbx &&
  container --version &&
  sbx images
```

Optional developer check: Homebrew 7 can persistently enable developer mode, making future `brew update` runs track Homebrew's `main` instead of stable releases. If you accept that change, run `brew test --HEAD local/sbx/sbx`. Homebrew can reject installed dependency versions that differ from its catalogue before running the test.

To remove the package and its private tap without removing dependencies, close active sessions first. This leaves `~/.sandbox`, Container images and retained disks in place.

```sh
HOMEBREW_NO_AUTOREMOVE=1 brew uninstall local/sbx/sbx
brew untrust --formula local/sbx/sbx
brew untap local/sbx
```

## Publish a release

The [Release workflow](.github/workflows/release.yml) creates `vX.Y.Z` from `[project].version` in `pyproject.toml`. Use a **public GitHub.com repository** with a protected `main` as its default branch. The source archive and bottle must be public. Enable Actions and allow the publish job's `GITHUB_TOKEN` to write contents, create `v*` tags and push a formula-only fast-forward to `main`. Restrict tag creation to the release workflow and prevent tag moves and deletions.

The [Test workflow](.github/workflows/test.yml) runs the non-VM test suite only on pull requests. Direct pushes to `main` and manual releases skip that suite. Release starts with a version and tag check on Linux.

Before releasing, review the changes to `main`, including the workflow, and keep `main` unchanged during the run. Packaging uses a GitHub-hosted `macos-latest` runner. Check that the current image still produces an `arm64_tahoe` bottle and review which `container` version Homebrew will install. The formula is unpinned and publication stops unless `container --version` reports exactly 1.8.0. CI doesn't launch VMs or build guest images.

- **First release:** choose **Actions → Release → Run workflow** on `main`. A manual run can release the current version without a version bump. Until the first formula update, the tap supports only `--HEAD`.
- **Next releases:** increase `[project].version` to a new `X.Y.Z`, run `uv lock` and merge `pyproject.toml` and `uv.lock` into `main`. Leave `Formula/sbx.rb` alone. CI compares the versions before and after the entire push. If the version is unchanged, CI skips packaging and publication.

Release builds the bottle from the source commit's archive, verifies a local reinstall from the bottle, runs `brew test` and checks Container and `sbx images`. Only then does it tag that commit, publish the GitHub Release and update `Formula/sbx.rb` on `main`. Check all three results. Download the bottle, its JSON metadata and `SHA256SUMS` together and run `shasum -a 256 -c SHA256SUMS` in that directory to check both files.

If a run fails, inspect the tag and any draft or published release first. If no tag or release exists, fix the failure, review the current `main` tip and use **Run workflow** to retry. CI won't reuse a tag, even at the same commit. Don't move tags or overwrite assets. If the tag exists but publication is incomplete, investigate the partial release and use a higher version for a new run.

If the release succeeded but branch rules or a new commit blocked the formula push, recover from a clean, trusted checkout of the source commit. Use Python 3.11+ and replace `COMMIT` with the full SHA from the run. Download the archive at the URL printed by `python3 -I scripts/bottle.py OWNER/REPO COMMIT source-url`. Run `python3 -I scripts/bottle.py OWNER/REPO COMMIT verify ARCHIVE ASSETS` with that file and a directory containing only the three release assets. Save the output **outside** the checkout, review it against current `main` and submit only the stable section of `Formula/sbx.rb` through the normal review process. Never overwrite a newer release.

## Run

Keep `container` on `PATH` and check that `container --version` reports 1.8.0. The first launch may start Container services, install the recommended Linux kernel if missing, and download images. These downloads need internet access; Container keeps its cache and services after you exit.

All launches need `sbx-network` and its guest binary. Builds, including the first `sbx -e .` if the image isn't built yet, also need `sbx-builder`. A failed [packaged image build](#build-a-local-image) stops the launch; `sbx` never switches to stock Bash automatically.

Concurrent launches take turns checking and preparing Container, not running shells. Leave `~/.sandbox/state/startup.lock` in place, even between runs. You must own `~/.sandbox` and be the only user who can write to it. `sbx` creates `state` (`0700`) and its lock file (`0600`) if missing and refuses links or unsafe permissions instead of changing them.

`sbx` checks stdout and stderr separately for a terminal. Set `NO_COLOR=1` to disable `sbx` styling while keeping the terminal layout and live build progress.

Pass one relative or absolute directory:

```sh
sbx .
sbx ./src
sbx ~/Projects/example
```

No configuration file is required. With no [configured defaults](#set-local-defaults), `sbx .` and `sbx -e .` open Bash as the non-root `sandbox` user in managed Ubuntu. Escape command names used as directories with `sbx ./ls` or `sbx -- ls`. For a directory named `-e` or `--ephemeral`, use `sbx -- -e` or `sbx -- --ephemeral`.

`sbx` [keeps a project sandbox](#keep-a-project-sandbox) for every image unless you specify `-e` (short for `--ephemeral`). `--ephemeral` gives you a separate disposable VM with the selected tools and trust. For a new VM, `sbx` automatically builds packaged images and their required parents on first use ([`not built`, not `missing`](#inspect-image-definitions-and-build-records)):

```sh
sbx --ephemeral ubuntu .   # Bash with the packaged tools
sbx claude --ephemeral .   # Claude Code
sbx codex . --ephemeral    # Codex
```

To add [verified public CAs](#check-local-ca-profiles), use `sbx --ephemeral codex -p company .` or `sbx --profile company --ephemeral .`. A profile doesn't change the image selection. When creating a VM from a packaged image, `sbx` builds the selected [profile variant](#build-with-a-ca-profile) only if there's no matching variant record. If the record exists but the variant is gone, verification fails instead. `sbx` rechecks the profile before starting your command and refuses to start if trust changed during setup.

For a [trusted user image](#inspect-image-definitions-and-build-records), build the exact selection first. For example, run `sbx build codex-java --no-profile`, then `sbx codex-java --no-profile .` to keep the disk or `sbx --ephemeral codex-java --no-profile .` for a disposable VM. To add a profile, run `sbx build codex-java -p company`, then `sbx codex-java -p company .`. Launch uses the recorded command, never builds a user recipe and won't substitute an ordinary image for a missing variant.

For managed images, `sbx` checks the selected build and the new VM's image and mount before starting the command. It won't switch to stock Bash if verification fails. Agent authentication and API access have not been verified end to end.

When standard error is a terminal, `sbx` shows launch and cleanup progress. `Reused` means you joined a running sandbox. `Detached` shows how many sessions remain. `Stopped` keeps the disk; `Removed` does not.

In disposable mode, `sbx` tries to remove the VM when you exit the agent or close Bash with `exit` or Ctrl+D. Guest files outside `/workspace`, including credentials stored there, are lost only when removal succeeds. If `sbx` reports `cannot confirm cleanup` or the launcher is killed, check `container list --all` for a leftover disposable container. Verify ownership before removing only its exact ID. Never remove a persistent `sbx-p-` disk this way.

Both modes use Apple Container's default CPU and memory, but **not its default network**. Each VM uses one [sandbox gateway](#test-the-standalone-network-helper) for outbound IPv4 TCP and UDP, with DNS at `192.168.127.1`. No host ports are published by default. Before forwarding, the host checks direct IPv4 destinations against the Mac's current interface addresses and rejects matches. This check doesn't run at connection time or guarantee the Mac is unreachable. Other reachable private networks are not isolated. If the helper fails, there's no fallback. Close remaining terminals and restart the project to get a fresh gateway.

The helper uses guest root for network setup. Interactive commands run as `sandbox` with no new privileges. Use only trusted images with `/usr/bin/setpriv`, Ubuntu-compatible Bash and coreutils (including `/usr/bin/sleep`).

### Run from a checkout

With [uv](https://docs.astral.sh/uv/) and Python 3.11+, run `uv run sbx .` from the checkout to use the Python source. This uses the same Homebrew helpers on `PATH`. If you don't use Homebrew, [install the helpers manually](#install-the-helpers) first. `uv tool install .` installs only the Python CLI; use `uv tool install --reinstall .` to refresh that copy after edits.

Run the CLI tests without launching VMs: `uv run python -m unittest discover -s tests -v`.

To test guest exit reporting and port forwarding, run `uv run --offline --frozen python -I -m unittest discover -s tests -p integration_publish.py -v` from the checkout. Have Container 1.8.0 running with its default kernel installed and `ubuntu:24.04` cached. Both tests also check for the cached init image listed below. Each creates and removes a disposable VM with a temporary workspace. One checks the guest exit status, recovery marker and cleanup; the other exchanges binary data on Mac loopback through the port monitor and relay.

To test both packaged agent downloads offline, run `uv run --offline --frozen python -I -m unittest discover -s tests -p integration_download.py -v` with the same Container prerequisites plus the cached default init image `ghcr.io/apple/containerization/vminit:0.60.1`. The test runs the download steps in a disposable VM with no network or host mounts. It substitutes local fixtures for HTTPS responses and checks CA selection, checksum failures and installation without running either agent.

## Reach a development server from the Mac

Use `--publish PORT` to make a guest TCP service available at `127.0.0.1:PORT` on the Mac. **Any local client can connect, and any process in that VM can serve the requested port.** Treat responses as untrusted. Don't send credentials just because the address is local.

```sh
sbx --publish 3000 .
sbx --ephemeral --publish 3000 --publish 5173 .
```

Start the server on guest localhost or a wildcard address. For example, open `http://127.0.0.1:3000/` on the Mac once an HTTP server is listening on guest port 3000. Use decimal ports from 1024 to 65535. There's no address or port mapping. If the port is busy, `sbx` reports the conflict and retries without replacing the existing listener. Until the port is free, you may reach a different service.

`Monitoring` means the requesting terminal is watching for the service to start, stop or restart. It doesn't mean the port is open on the Mac. Closing that terminal ends its forwarding even if other terminals keep the project running. You can add forwarding by joining the same project with `--publish`; it doesn't select a different disk. Builds never publish ports.

Forwarding uses the guest's `/usr/bin/perl` with `Socket`, `IO::Handle` and `IO::Select` (included in stock Ubuntu 24.04). If the monitor can't start, the shell may fail to launch. If the monitor fails after startup, the shell keeps running without forwarding. This relay is for development: blocked writes can time out, and a client that half-closes its connection has up to 10 seconds to receive the rest of the response.

## Keep a project sandbox

Use `sbx ubuntu .` for Bash, `sbx claude .` for Claude Code or `sbx codex .` for Codex. Project images also need writable `/tmp`.

Disks created with the old default network cannot start or accept new sessions. `sbx` won't reconfigure or delete them automatically. Use `sbx ls` to identify the disk and [follow the replacement steps below](#inspect-recover-or-discard-a-disk) only after saving any important guest data.

Open `sbx codex .` in two terminals for two processes on one disk. They share a guest home, including any credentials saved there, running services and temporary files. Each has its own terminal and exit code. Opening a new terminal doesn't reattach to a conversation. The last confirmed exit stops the VM, including background jobs. Reopen it with the same command to start a new process on the retained disk.

Switching images, profile names or project directories selects another disk, but all writers to the same workspace still share the host files, including `.git`. Use separate checkouts for independent edits.

### Inspect, recover or discard a disk

Run `sbx ls` to find a disk by image, profile and workspace. In a terminal, `-` means no profile or no notes. Under `SESSIONS`, `0` means no sessions were found and `?` means the count is uncertain. `NOTES` appears only when at least one disk has a notice.

- `update` means a different ordinary build or profile variant is recorded. A refreshed ordinary build may still lack the matching CA variant. Existing disks keep their original image and command. Reopening a disk doesn't build anything.
- `stale-trust` means the recorded profile has changed or can't be validated. New sessions are blocked, including on a running sandbox. Existing sessions aren't interrupted. Stopping alone doesn't remove old CAs.

**Before replacing a disk for either reason**, test the same image and profile shown by `sbx ls`. Replace `-p NAME` with `--no-profile` only if the disk has no profile.

1. [Review the CA profile](#check-local-ca-profiles) if the disk uses one. For a user image, build the exact selection if you haven't already: `sbx build IMAGE -p NAME`.
2. The host directory is still writable. Test the replacement with `sbx --ephemeral IMAGE -p NAME DIRECTORY`. Specify the image explicitly to override any configured default.
3. Keep the old disk until the expected agent or shell works and you've saved important guest data elsewhere. Then stop and remove the old disk as described below and repeat the launch without `--ephemeral`.

For `ID` below, use the ID shown by `sbx ls`. In a terminal, that's the first 12 lowercase hexadecimal digits after `sbx-p-` unless another disk shares those digits, even one you've removed. In that case `sbx ls` shows the required full ID. At a confirmation prompt, check the image, profile, state and workspace before typing the full ID shown there.

Piping or redirecting `sbx ls` always gives the full ID, image, `profile=NAME` or `none`, `rw`, state, session count or `unknown`, JSON-quoted workspace and any notices.

Before checking whether the sandbox exists, `sbx stop` and `sbx rm` may start Container services or install the recommended Linux kernel if missing.

- `sbx stop ID` stops only an idle sandbox and keeps its disk.
- `sbx rm ID` permanently discards a stopped guest disk, not the workspace or images. Type the full ID at the terminal prompt. These commands also work after the workspace moves or the image tag disappears.
- If the launcher was killed or a terminal was lost, the VM may still be running. An uncertain count isn't proof that the VM is idle. If an uncertain session blocks reuse, close any remaining sessions, then use `sbx stop --recover ID` only if you accept killing unobserved jobs. Recovery requires a running VM, the full ID at the terminal prompt, no live launchers and a matching marker for each uncertain session. It stops the VM but keeps the disk.

A fresh marker in guest `/tmp` indicates that `exec` reached the guest observer, not that the selected agent or shell started or finished. Jobs under the same guest user can interfere with these markers. If ownership, command delivery or a pending create, start, stop or delete cannot be verified, `sbx` blocks reuse. Confirmation cannot cancel a late request. Preserve `~/.sandbox/state` and seek operator assistance rather than removing locks, editing records or forcing deletion.

## Set local defaults

**Migrating from TOML?** Launch and build stop if `~/.sandbox/config.toml` exists, even alongside YAML. Translate `default_image` manually into the YAML format below and move the TOML file aside. Don't just rename it. `default_profile` is no longer a setting. To use a [CA profile](#check-local-ca-profiles), specify `-p NAME` or `--profile NAME` when launching or building. `sbx` never merges or deletes your files.

`~/.sandbox/config.yaml` is optional and applies across projects. You must own this regular file. Don't use symlinks or hard links. Restrict access to yourself (`chmod 600 ~/.sandbox/config.yaml`). Use UTF-8, limit the file to 64 KiB and don't include secrets. The only supported setting is `default_image`, a packaged or previously built user image name. Use a single YAML mapping without duplicate keys, tags, anchors or aliases. Quote names that YAML could interpret as numbers or booleans.

```yaml
default_image: codex
```

With this example, `sbx .` opens a persistent Codex disk and `sbx -e .` runs Codex in a disposable VM. `sbx ubuntu .` overrides the default. A missing or empty file selects managed Ubuntu. `sbx build IMAGE` always builds the named image. `sbx` doesn't read project or environment defaults.

Launch and build validate the file even with an explicit image. To bypass both files for one command, use `sbx --no-config .` or `sbx build --no-config IMAGE`. You can still specify an image, but not a CA profile. Help, `sbx images`, `sbx profiles`, `sbx ls`, `sbx stop` and `sbx rm` don't require valid defaults. You can stop or discard a disk even if its profile is missing.

## Check local CA profiles

Run `sbx profiles` to check local CA profiles without starting Container, displaying certificates or adding trust. In a terminal, `NAME`, `CERTS` and `STATUS` show each profile, its public CA count and whether it passed. An `invalid` profile shows `?` for the count. Check the warning on stderr, fix the problem and rerun the command. With no profiles, only the header appears.

If any profile is invalid, `sbx profiles` exits with status 2. When you pipe or redirect stdout, you get one name per line if all profiles pass and no output if any fail or none exist. To open a directory named `profiles`, use `sbx ./profiles` or `sbx -- profiles`.

`valid` means the local directory structure, ownership, permissions and CA certificate type passed the checks below. It doesn't check expiration, test a TLS connection or establish that a CA is trustworthy. Only use public CA certificates whose source you have verified. Never put private keys, credentials or other files in a profile.

- Put one or more `.crt` files in `~/.sandbox/profiles/company/certs/`, one PEM CA certificate per file. Replace `company` with up to 63 lowercase ASCII letters, digits or internal hyphens. Command names, `ubuntu`, `claude`, `codex` and names starting with `sbx-` are reserved.
- Start filenames with a letter or digit and use only ASCII letters, digits, dots, underscores and hyphens. Names must differ by more than case. Use regular files, not links. You must own the files and directories from `~/.sandbox` down; group and others must not have write permission.

## Inspect image definitions and build records

Run `sbx images` to check which ordinary images are present locally. For example, in an 80-column terminal:

```text
NAME    SOURCE    STATUS         SIZE  CREATED
ubuntu  packaged  built      146.5 MB  2 hours ago
claude  packaged  built        1.5 GB  45 minutes ago
codex   packaged  not built         -  -
```

`SIZE` is the size Container reports for the local `:latest` tag's Linux ARM64 variant, in decimal units. `CREATED` shows the age of the image from its configuration, not when you pulled or tagged it. `-` means the tag is absent and `?` means the value is unavailable or ambiguous. Narrow terminals and redirected output show only `NAME`, `SOURCE` and `STATUS`.

`SOURCE` is `packaged` for built-in definitions, `user` for `~/.sandbox/images/<name>/Containerfile` or `recorded` when only a build record remains. `sbx` checks local tags with `container image list --format json` without starting Container, pulling images, reading defaults or changing state.

- `built`: the local `sbx/<name>:latest` tag exists, even without a build record. This doesn't verify ownership, recipe freshness or whether the image can launch. Generation tags and CA variants don't count.
- `not built`: neither the tag nor a build record exists.
- `missing`: a build was recorded but the `:latest` tag is gone. When building or creating a new sandbox, `sbx` fails verification instead of rebuilding the image. The same applies if the recorded generation tag is gone, even when the status is `built`.
- `pending`: publication or use as a parent hasn't been confirmed, regardless of the tag.
- `unknown`: the check failed. If Container is unavailable or returns an unreadable list, `sbx` warns and still lists definitions. Errors in definitions or build records cause a nonzero exit without hiding other valid entries.

To open a directory named `images`, use `sbx ./images` or `sbx -- images`.

Use only recipes you trust. Keep credentials and keys out of the image directory. You must own the input files and each directory from `~/.sandbox` down to them. Don't allow group or other write access, links or special files. Names use 1–63 lowercase ASCII letters, digits and internal hyphens. Built-in names, `images`, `profiles`, `build`, `ls`, `shell`, `stop`, `rm` and the `sbx-` prefix are reserved.

For example, save this as `~/.sandbox/images/codex-java/Containerfile` and check that `sbx images` lists `codex-java` with source `user`:

```dockerfile
FROM sbx/codex:latest
USER root
RUN apt-get update && apt-get install -y --no-install-recommends openjdk-21-jdk \
    && rm -rf /var/lib/apt/lists/*
USER sandbox
```

Use plain ASCII and uppercase instructions. Start with a single literal `FROM` such as `ubuntu:24.04` or `sbx/<name>:latest`. The supported subset is shell `RUN` (continue as shown with an indented `&&`), `USER root` or `USER sandbox`, simple `ENV NAME=value`, `CMD ["/bin/bash"]`-style argument lists and `COPY relative/file /absolute/destination`. Each `COPY` selects one regular file inside the same image directory. No hidden paths, globs, options, external sources, parser directives, extra stages or build mounts.

## Build a local image

Builds require `sbx-builder`, `sbx-network` with its guest binary, and Apple Container **1.8.0**. `sbx` uses Apple's pinned 0.13.3 builder shim in a separate `sbx-b-…` VM, not the shared `container build` VM. The shim has full capabilities inside its VM, with no host mounts or SSH forwarding. `RUN` uses the [sandbox gateway](#test-the-standalone-network-helper), with DNS at `192.168.127.1` and no fallback to the default network. Packaged builds need HTTP access to Ubuntu repositories and HTTPS for agent downloads. Apple's host services may contact registries to resolve and fetch images. `sbx` never pushes images.

Builds take turns using one private cache per `~/.sandbox`. The builder normally stops after each build; its disk retains cache data, potentially including copied files and certificates. A killed build can leave it running. If `sbx` reports a busy or mismatched builder, don't edit `~/.sandbox/state/builder.json` or remove containers by prefix. Check the exact ID and ownership and confirm no builds are active before stopping a leftover builder.

`sbx build IMAGE --no-profile` builds or refreshes an ordinary Linux ARM64 image from a packaged or trusted user recipe. This is also the default if you omit `--no-profile`. The builder receives a private snapshot of the checked `Containerfile` and only the files named by `COPY`. These files become readable data files (`0644`), not executables. Use `sbx ./build` to open a directory named `build`.

For a user image, finish as `USER sandbox` with `HOME=/home/sandbox` and an absolute `PATH`. Inherit the parent's command or set an argument list such as `CMD ["/bin/bash", "--noprofile"]`. Use a program name or absolute path and no `ENTRYPOINT`. Keep the executable and search path outside `/workspace`. `sbx` checks the image metadata, not the contents of the image or whether the program works.

```sh
sbx build ubuntu --no-profile
sbx build claude
sbx build codex
```

Build progress goes to standard error. In a terminal, `sbx` shows elapsed time and counts completed steps out of those started so far. `REUSED` means `sbx` used a verified parent or base image, or kept the current generation after verifying identical output. Redirect standard error from `sbx build` for a numbered plain-text log. Automatic builds during launch show progress only in a terminal.

An agent build prepares `sbx/ubuntu:latest` if its status is `not built`. For the example above, `sbx build codex-java` applies the same rule to packaged parents (`ubuntu`, then `codex`) before building the extension. If a recipe starts with `FROM sbx/dev:latest` and `dev` is a user image, run `sbx build dev --no-profile` first. `sbx` never builds a user parent automatically. To update a parent, rebuild it first and then rebuild the images that use it.

After verification, the local tag is `sbx/<name>:latest`. Leave the unique generation tags and `~/.sandbox/state` in place. `sbx` retains previous generations and refuses to replace unknown or changed tags.

If an interruption leaves a `:latest` update or use of a parent image recorded as pending, `sbx` blocks builds that need that image until it can verify completion. Staging an image without a managed parent leaves no such record. Don't delete state or retag images to bypass the check.

### Build with a CA profile

[Check your profile](#check-local-ca-profiles) first. `sbx build codex -p company` (or `sbx build --profile company codex`) installs those public CAs in a **separate local image**. This works with packaged and compatible user images. It reuses the ordinary build if available. To refresh the ordinary image first, run `sbx build codex --no-profile`.

If you select `claude` or `codex` directly, `sbx build` and launch use the selected profile for the agent's HTTPS download only when they need to build its ordinary image for the first time. The download step mounts the CAs as a temporary BuildKit secret alongside Ubuntu's public roots. It verifies TLS and the pinned SHA-256 before installation. The profile stays out of the ordinary build context and image, so the same ordinary build can be reused with another profile or none.

Parent builds and user recipes never receive this secret. If you're behind a TLS proxy and an extension needs an agent parent listed as `not built`, build the agent directly with the appropriate profile first. Without a profile, downloads use only Ubuntu's roots. `sbx` doesn't import host trust or bypass verification.

The separate image needs Ubuntu's `update-ca-certificates` and OpenSSL to install and verify the certificates. Clients that ignore the system trust store may need their own setup. Rebuild the variant after changing certificates or refreshing the ordinary image. Old images and caches can still contain previous certificates.

## Install the helpers

Skip this manual installation if you [installed with Homebrew](#install-with-homebrew). With Swift 6.2 or later and Go 1.26, run these commands from a trusted checkout. Choose a trusted binary directory outside any shared workspace. Keep the two network binaries together and put `sbx-builder`, `sbx-network` and `container` on `PATH`.

```sh
mkdir -p "$HOME/.local/bin"
swift build --package-path src/builder --scratch-path dist/builder --force-resolved-versions -c release --product sbx-builder
install -m 755 dist/builder/release/sbx-builder "$HOME/.local/bin/sbx-builder"
cd src/network
go test ./...
go build -o "$HOME/.local/bin/sbx-network" .
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -o "$HOME/.local/bin/sbx-network-guest" ./guest
cd ../..
```

## Test the standalone network helper

`sbx` starts the network helper for builds and launches. To test one VM separately with a trusted Linux ARM64 image such as Ubuntu 24.04, create it with `--network none --dns 192.168.127.1 --cap-add NET_ADMIN`. Use a non-root workload: the capability lets guest root change networking. The helper needs root for TAP setup, then relays as UID/GID 65534 with no new privileges.

For a running VM, run `sbx-network /absolute/path/to/container ID` using the exact container ID. Wait for `READY` before using the network. Leave the helper running until the VM stops. It carries Ethernet over a private `container exec -i` stream, without a host listener. Before forwarding TCP connection attempts and UDP datagrams, the host checks direct IPv4 destinations against the Mac's current interface addresses. It rejects matches, loopback, link-local and the private `192.168.127.0/24` link except gateway DNS at `192.168.127.1:53`. The check happens before forwarding, not when the gateway opens a socket. It doesn't guarantee the Mac is unreachable. Other reachable networks, including private networks, are not isolated. IPv6 and fragmented packets are unsupported.

## Design background

The [original design proposal](docs/design.md) is a snapshot, not the current CLI reference. The choices in this README supersede it: persistence is the default, Python 3.11+ is required, Apple Container may contact registries, and `shell` and `--read-only` are not available.
