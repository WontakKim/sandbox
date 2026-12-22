# sbx

Open disposable Ubuntu Bash with `sbx .`, or keep a project sandbox with `sbx ubuntu .`, `sbx claude .` or `sbx codex .`. Each runs in a Linux ARM64 VM on an Apple Silicon Mac and starts in the directory shared at `/workspace`.

**The directory is writable, not a copy.** Changes and deletions affect your Mac immediately and survive exit. Choose a project directory without secrets. `sbx` doesn't automatically share your environment, credentials or SSH agent, but files inside the selected directory are accessible to the guest. `sbx` refuses to share `~/.sandbox`, anything inside it or any directory that contains it (including your home), even before first use. `~/.sandbox` must not be a symlink.

## Run

Use macOS 26 or later, [uv](https://docs.astral.sh/uv/) with Python 3.11+, and [Apple Container](https://github.com/apple/container/releases) on your `PATH` (tested with 1.8.0). The first launch may start Container services, install the recommended Linux kernel if missing, and download images. These downloads need internet access; Container keeps its cache and services after you exit.

Concurrent launches take turns checking and preparing Container, not running shells. Leave `~/.sandbox/state/startup.lock` in place, even between runs. You must own `~/.sandbox` and be the only user who can write to it. `sbx` creates `state` (`0700`) and its lock file (`0600`) if missing and refuses links or unsafe permissions instead of changing them.

From this checkout, run `uv run sbx .` or install `sbx` with `uv tool install .`. After local source changes, refresh the installed copy with `uv tool install --reinstall .`. To run `sbx` from any terminal, make sure the executable directory shown by `uv tool dir --bin` is on your `PATH`. Pass one relative or absolute directory:

```sh
sbx .
sbx ./src
sbx ~/Projects/example
```

With just a directory, `sbx` currently opens disposable Bash in stock Ubuntu 24.04. Request it explicitly with `sbx --ephemeral .` or `sbx . --ephemeral`. Escape command names used as directories, for example `sbx ./ls` or `sbx -- ls`.

With an image name, `sbx` [keeps a project sandbox](#keep-a-project-sandbox) unless you specify `--ephemeral`. First use builds missing packaged images, including any required parent, so the [build requirements](#build-a-local-image) apply. Each disposable example starts a separate VM as the non-root `sandbox` user:

```sh
sbx --ephemeral ubuntu .   # Bash with the packaged tools
sbx claude --ephemeral .   # Claude Code
sbx codex . --ephemeral    # Codex
```

For a [trusted user image](#inspect-image-definitions-and-build-records), build it explicitly first. For example, run `sbx build codex-java --no-profile`, then `sbx --ephemeral codex-java .`. Launch uses the recorded command from the ordinary build, not a new or edited recipe. Rebuild after changes. Profile variants are currently build-only.

The launcher checks the selected build and the new VM's image and mount before starting the command. It won't switch to stock Bash if verification fails. Sign in to agents inside the guest.

In disposable mode, exit the agent or close Bash with `exit` or Ctrl+D to remove the VM. Guest files outside `/workspace`, including guest-local logins, are lost. If killed, check `container list --all` for a leftover disposable container before removing only its exact ID. Never remove a persistent `sbx-p-` disk this way.

Both modes use Apple Container's default CPU, memory and networking. Guest internet access depends on the host and Container network. Run the CLI tests without launching VMs: `uv run python -m unittest discover -s tests -v`.

## Keep a project sandbox

`sbx IMAGE DIRECTORY` starts a persistent sandbox. Choose `ubuntu` for Bash, `claude` for Claude Code or `codex` for Codex. For a previously built user image, run `sbx codex-java .` with your own image name. Use only trusted images with Ubuntu-compatible Bash, coreutils (including `/usr/bin/sleep`) and writable `/tmp`. **A persistent disk can retain credentials, installed tools and other guest files.**

Open `sbx codex .` in two terminals for two processes on one disk. They share a guest home, running services and temporary files, but each has its own terminal and exit code. Opening a new terminal doesn't reattach to a conversation. The last confirmed exit stops the VM, including background jobs. Reopen it with the same command to start a new process on the retained disk. Switching images or project directories selects another disk, but all writers to the same workspace still share the host files, including `.git`.

### Inspect, recover or discard a disk

Run `sbx ls` for the exact ID, image, profile (`none`), access (`rw`), state, session count and workspace. Use `sbx ./ls` or `sbx -- ls` for a directory named `ls`. An `update` means a different build is recorded. Existing disks keep their original image and command. To switch builds, deliberately discard the old disk and run the launch command again.

- `sbx stop ID` stops only an idle sandbox and keeps its disk.
- `sbx rm ID` permanently discards a stopped guest disk, not the workspace or images. Type the full ID at the terminal prompt. These commands also work after the workspace moves or the image tag disappears.
- An `unknown` count can mean a lost terminal or launcher. `sbx stop --recover ID` can stop a running sandbox only after all launchers are gone and every uncertain command is known to have started. Type the full ID only if unobserved jobs may be killed. This keeps the disk.

Session tracking relies on fresh per-session markers in guest `/tmp`. Jobs under the same guest user can interfere with these markers. A marker alone never confirms an exit. If ownership, command delivery or a pending create, start, stop or delete cannot be verified, `sbx` blocks reuse. Confirmation cannot cancel a late request. Preserve `~/.sandbox/state` and seek operator assistance rather than removing locks, editing records or forcing deletion.

## Check local CA profiles

`sbx profiles` validates local profiles and prints one name per line, without starting Container, displaying certificates or adding trust. No profiles means no output. If any profile is invalid, fix the reported problem and rerun the command. To open a directory named `profiles`, use `sbx ./profiles` or `sbx -- profiles`.

Only use public CA certificates whose source you have verified. A successful check does not establish that a CA is trustworthy. Never put private keys, credentials or other files in a profile.

- Put one or more `.crt` files in `~/.sandbox/profiles/company/certs/`, one PEM CA certificate per file. Replace `company` with up to 63 lowercase ASCII letters, digits or internal hyphens. Command names, `ubuntu`, `claude`, `codex` and names starting with `sbx-` are reserved.
- Start filenames with a letter or digit and use only ASCII letters, digits, dots, underscores and hyphens. Names must differ by more than case. Use regular files, not links. You must own the files and directories from `~/.sandbox` down; group and others must not have write permission.

## Inspect image definitions and build records

`sbx images` checks `packaged` definitions (`ubuntu`, `claude`, `codex`) and `user` definitions in `~/.sandbox/images/<name>/Containerfile`. Invalid definitions produce diagnostics and a nonzero exit; valid entries still appear. To open a directory named `images`, use `sbx ./images` or `sbx -- images`.

`recorded <name>` means `sbx` recorded a published ordinary build, even if you later removed its definition. `pending <name>` means publication hasn't been confirmed. Neither tells you whether the image is still available or matches the current recipe. This offline check doesn't call Apple Container, read launch defaults or update state.

Use only recipes you trust. Keep credentials and keys out of the image directory. You must own the input files and each directory from `~/.sandbox` down to them. Don't allow group or other write access, links or special files. Names use 1–63 lowercase ASCII letters, digits and internal hyphens. Built-in names, `images`, `profiles`, `build`, `ls`, `shell`, `stop`, `rm` and the `sbx-` prefix are reserved.

For example, save this as `~/.sandbox/images/codex-java/Containerfile` and check for `user codex-java` in `sbx images`:

```dockerfile
FROM sbx/codex:latest
USER root
RUN apt-get update && apt-get install -y --no-install-recommends openjdk-21-jdk \
    && rm -rf /var/lib/apt/lists/*
USER sandbox
```

Use plain ASCII and uppercase instructions. Start with a single literal `FROM` such as `ubuntu:24.04` or `sbx/<name>:latest`. The supported subset is shell `RUN` (continue as shown with an indented `&&`), `USER root` or `USER sandbox`, simple `ENV NAME=value`, `CMD ["/bin/bash"]`-style argument lists and `COPY relative/file /absolute/destination`. Each `COPY` selects one regular file inside the same image directory. No hidden paths, globs, options, external sources, parser directives, extra stages or build mounts.

## Build a local image

For packaged builds, the builder needs working DNS, HTTP access to Ubuntu package repositories (`ports.ubuntu.com`) and HTTPS access for agent downloads. If you see `Temporary failure resolving 'ports.ubuntu.com'`, check the builder's DNS. A CA profile won't fix this error. Apple Container may contact registries during resolution. `sbx` never pushes images.

`sbx build IMAGE [--no-profile]` builds or refreshes an ordinary Linux ARM64 image from a packaged or trusted user recipe. The builder receives a private snapshot of the checked `Containerfile` and only the files named by `COPY`. These files become readable data files (`0644`), not executables. Builds don't change what `sbx .` launches. Use `sbx ./build` to open a directory named `build`.

For a user image, finish as `USER sandbox` with `HOME=/home/sandbox` and an absolute `PATH`. Inherit the parent's command or set an argument list such as `CMD ["/bin/bash", "--noprofile"]`. Use a program name or absolute path and no `ENTRYPOINT`. Keep the executable and search path outside `/workspace`. `sbx` checks the image metadata, not the contents of the image or whether the program works.

```sh
sbx build ubuntu --no-profile
sbx build claude
sbx build codex
```

An agent build prepares `sbx/ubuntu:latest` if missing. For the example above, `sbx build codex-java` prepares missing packaged parents (`ubuntu`, then `codex`) before building the extension. If a recipe starts with `FROM sbx/dev:latest` and `dev` is a user image, run `sbx build dev --no-profile` first. `sbx` never builds a user parent automatically. To update a parent, rebuild it first and then rebuild the images that use it.

After verification, the local tag is `sbx/<name>:latest`. Leave the unique generation tags and `~/.sandbox/state` in place. `sbx` retains previous generations and refuses to replace unknown or changed tags.

If an interruption leaves a `:latest` update or use of a parent image recorded as pending, `sbx` blocks builds that need that image until it can verify completion. Staging an image without a managed parent leaves no such record. Don't delete state or retag images to bypass the check.

### Build with a CA profile

[Check your profile](#check-local-ca-profiles) first. `sbx build codex -p company` (or `sbx build --profile company codex`) adds those public CAs to a **separate local image**. This works with packaged and compatible user images. It uses the current ordinary build, preparing it only if missing. To refresh the ordinary image first, run `sbx build codex --no-profile`. The profile never changes `sbx/codex:latest` or its parents.

The final layer needs Ubuntu's `update-ca-certificates` and OpenSSL to install and verify the certificates. It can't help earlier downloads or clients that ignore the system trust store. Rebuild the variant after changing certificates or refreshing the ordinary image. Old images and caches can still contain previous certificates.
