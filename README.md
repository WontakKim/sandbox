# sbx

Open an interactive Bash shell in a fresh Ubuntu 24.04 ARM64 VM on an Apple Silicon Mac. Each invocation shares exactly one directory at `/workspace`, where the shell starts.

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

Disposable Bash sessions are currently the default. To request one explicitly, run `sbx --ephemeral .` or `sbx . --ephemeral`.

Type `exit` or press Ctrl+D to remove the VM and return to your terminal. Files outside `/workspace` in the VM are disposable. Each session uses Apple Container's default CPU, memory and networking. Guest internet access depends on the host and Container network. If a session is forcibly killed, check `container list --all` for a leftover `sbx-` session before removing only its exact ID.

Run the CLI tests without launching VMs: `uv run python -m unittest discover -s tests -v`.

## Check local CA profiles

`sbx profiles` validates local profiles and prints one name per line, without starting Container, displaying certificates or adding trust. No profiles means no output. If any profile is invalid, fix the reported problem and rerun the command. To open a directory named `profiles`, use `sbx ./profiles` or `sbx -- profiles`.

Only use public CA certificates whose source you have verified. A successful check does not establish that a CA is trustworthy. Never put private keys, credentials or other files in a profile.

- Put one or more `.crt` files in `~/.sandbox/profiles/company/certs/`, one PEM CA certificate per file. Replace `company` with up to 63 lowercase ASCII letters, digits or internal hyphens. Command names, `ubuntu`, `claude`, `codex` and names starting with `sbx-` are reserved.
- Start filenames with a letter or digit and use only ASCII letters, digits, dots, underscores and hyphens. Names must differ by more than case. Use regular files, not links. You must own the files and directories from `~/.sandbox` down; group and others must not have write permission.

## Inspect image definitions

Run `sbx images` to check the `packaged` definitions (`ubuntu`, `claude`, `codex`) and your `user` definitions in `~/.sandbox/images/<name>/Containerfile`. Invalid entries produce diagnostics and a nonzero exit; valid entries still appear. This checks definitions, not built images. It doesn't call Apple Container, read launch defaults or search the project. To open a directory named `images`, use `sbx ./images` or `sbx -- images`.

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

The builder needs working DNS, HTTP access to Ubuntu package repositories (`ports.ubuntu.com`) and HTTPS access for agent downloads. If you see `Temporary failure resolving 'ports.ubuntu.com'`, check the builder's DNS. A CA profile won't fix this error. Apple Container may contact registries during resolution. `sbx` never pushes images.

`sbx build IMAGE [--no-profile]` builds or refreshes an ordinary Linux ARM64 image from its packaged recipe. Only `ubuntu`, `claude` and `codex` are supported. These builds don't change what `sbx .` launches. Use `sbx ./build` to open a directory named `build`.

```sh
sbx build ubuntu --no-profile
sbx build claude
sbx build codex
```

An agent build prepares `sbx/ubuntu:latest` if missing. To update an existing parent, rebuild `ubuntu` first, then rebuild each agent you need.

After verification, the local tag is `sbx/<name>:latest`. Leave the unique generation tags and `~/.sandbox/state` in place. `sbx` retains previous generations and refuses to replace unknown or changed tags.

If an interruption leaves a `:latest` update or use of a parent image recorded as pending, `sbx` blocks builds that need that image until it can verify completion. Staging an image without a managed parent leaves no such record. Don't delete state or retag images to bypass the check.
