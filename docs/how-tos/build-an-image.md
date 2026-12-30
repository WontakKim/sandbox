# Inspect and build local images

Build a custom image when you want to add tools without changing a packaged recipe. The walkthrough below adds Java 21 to Codex while keeping Codex as the startup command. If you only need Bash, Claude Code, or Codex, [launch the packaged image](../../README.md#choose-a-command) directly instead—`sbx` can build missing packaged images automatically on first use.

Before you start, make sure you are running the [current CLI and matching helpers](install.md) on your Mac with Apple Container 1.8.0. If you run with `uv` from a trusted `sbx` checkout instead of an installed binary, replace `sbx` with `uv run --locked sbx` from the root of the `sbx` checkout.

## Check the image inventory

List your local image definitions and ordinary tags without starting Container, downloading images, or changing state:

```sh
sbx images
```

Example output:

```text
NAME    SOURCE    STATUS
ubuntu  packaged  built
claude  packaged  not built
codex   packaged  not built
```

The `SOURCE` column shows where each entry comes from:

- `packaged`: A built-in recipe shipped with `sbx`.
- `user`: A local recipe in `~/.sbx/images/`.
- `recorded`: A build record that no longer has a matching recipe.

In a wide terminal, `sbx images` also shows the Linux ARM64 image size (in decimal units) and the age recorded in its image configuration rather than its download date. In those columns, `-` means no tag exists, and `?` means the metadata is unavailable or ambiguous.

| `STATUS` | Meaning and next step |
| --- | --- |
| `built` | The `sbx/<name>:latest` tag exists. This does not prove ownership, freshness, or launchability. |
| `not built` | No ordinary tag or build record exists. Launch a packaged image to build it on first use, or build a custom image explicitly. |
| `missing` | The recorded tag is gone. Inspect your local images; `sbx` will not silently rebuild a missing recorded tag. |
| `pending` | Publication or use as a parent has not been confirmed. Do not retag images or delete state to bypass the check. |
| `unknown` | The lookup failed. Read the warning and check whether Apple Container is available. |

If any recipe or record is invalid, `sbx images` prints a diagnostic and exits nonzero, while still showing valid entries. Generation tags and host CA variants do not count toward `built`, so a missing generation can still block a launch even when `:latest` is present. For details, see [why the inventories differ](../explanations/image-generations.md#why-the-inventories-differ).

## Add Java to Codex

**Use only trusted recipes.** Builds run in a separate VM with a privileged builder, no host mounts, and no SSH forwarding. [VM network rules](../reference/configuration.md#outbound-network-rules) do not restrict builds, and the private build cache can retain copied files and certificates, so keep credentials out of the image directory.

1. **Create the image directory.** You must own every input file and each directory from `~/.sbx` down, with no links, special files, or group or other write access.

   ```sh
   mkdir -p ~/.sbx/images/codex-java
   ```

2. **Save the recipe** as `~/.sbx/images/codex-java/Containerfile`:

   ```dockerfile
   FROM sbx/codex:latest
   USER root
   RUN apt-get update \
       && apt-get install -y --no-install-recommends openjdk-21-jdk \
       && rm -rf /var/lib/apt/lists/*
   USER sandbox
   RUN javac -version 2>&1 | grep -E '^javac 21([.]|$)'
   ```

3. **Confirm that `sbx` detects the recipe.** Expect `codex-java` with source `user`.

   ```sh
   sbx images
   ```

4. **Build the image.** The final `RUN` instruction checks the compiler as `sandbox` and fails the build unless `javac -version` reports Java 21.

   ```sh
   sbx build codex-java
   ```

5. **Test the image in a disposable VM.** Choose a trusted test project without secrets, and replace `~/Projects/example` with its path. **A disposable VM still has write access to the Mac project.** Review its `.sbx/config.yaml` before launching: `-e` applies [workspace overrides](../reference/configuration.md#defaults-and-precedence), including SSH and Codex shares.

   ```sh
   sbx -e codex-java -w ~/Projects/example
   ```

   Expect Codex rather than a Bash prompt, because the image inherits the Codex startup command.

6. **Keep guest changes in a writable Snapshot.** Exit the disposable VM, then start a new Process without `-e`. This doesn’t copy changes out of the disposable VM:

   ```sh
   sbx codex-java -w ~/Projects/example
   ```

   If this Image and configuration mode already have a slot on the Workspace disk, the slot keeps its original build. [Back up every Snapshot before replacing that disk](manage-disks.md#replace-a-disk-safely).

## Choose a parent

`sbx build IMAGE` always builds the image you name, not `default_image`. It reads only `~/.sbx/config.yaml`, not the workspace file. Automatic builds during launch use the [effective host CA setting](../reference/configuration.md#host-ca-trust) from both files. Run `sbx build --help` to see the available build options.

`sbx` builds only missing **packaged** parents automatically. If a custom recipe builds on a **user** parent such as `sbx/dev:latest`, build the ordinary parent without host trust first:

```sh
sbx build dev --no-config
```

Then build the child image with the settings you intend to use at launch.

When a parent recipe changes, rebuild the parent before its children. For example, to refresh older packaged images for OpenSSH or writable tool directories, rebuild `ubuntu` first:

```sh
sbx build ubuntu
```

Then run `sbx build claude` or `sbx build codex` as needed.

## Recipe requirements

Place each custom recipe at `~/.sbx/images/NAME/Containerfile`. For `NAME`, use 1–63 lowercase ASCII letters, digits, and internal hyphens. Built-in image names, `images`, `profiles`, `build`, `ls`, `ps`, `shell`, `stop`, `rm`, and any name starting with `sbx-` are reserved.

Write the recipe in plain ASCII with uppercase instructions, starting with a single literal `FROM` line such as `ubuntu:24.04` or `sbx/<name>:latest`. Only the following instructions are supported:

| Instruction | Accepted form |
| --- | --- |
| `RUN` | A shell command. To split a command across lines, end a line with `\` and start the next line with an indented `&&` command, as in the example above. |
| `USER` | `root` or `sandbox`. The recipe must finish as `sandbox`. |
| `ENV` | A single simple assignment, such as `ENV MODE=dev`. |
| `CMD` | A JSON argument list, such as `CMD ["/bin/bash"]`. Omit `CMD` to inherit the parent image's startup command. |
| `COPY` | One regular file, such as `COPY tools/config /opt/tools/config`. The installed file receives mode `0644`. |

Only the validated recipe and the files named by its `COPY` instructions enter the build context. Hidden paths, globs, external sources, parser directives, extra build stages, and build mounts are not supported.

The built image must meet these runtime requirements:

- Linux ARM64 architecture with `HOME=/home/sandbox`, a writable `/tmp`, an absolute `PATH`, and no `ENTRYPOINT`.
- For persistent launches, a `sandbox` account in `/etc/passwd` with nonzero user and group IDs and home `/home/sandbox`. The Process runs without root privileges. Install system packages in the recipe’s `USER root` steps, not from the interactive shell.
- For [SSH agent forwarding](../reference/configuration.md#ssh-and-tool-sharing), give `sandbox` the same numeric UID and GID in every Image that shares the forwarded socket in one persistent VM. A mismatch can block launch.
- Startup executable and every `PATH` directory located outside `/workspace`.
- Ubuntu-compatible Bash, coreutils (including `/usr/bin/sleep`), and `/usr/bin/setpriv`.

Passing metadata verification does not prove that the startup program works.

## How builds use host CAs

When [host trust](../reference/configuration.md#host-ca-trust) is enabled, only the pinned Claude Code and Codex download steps receive eligible Mac root certificates as a temporary build secret, and those steps still verify TLS and SHA-256. The same applies when `sbx` automatically builds a missing packaged parent. Ubuntu and user recipes never receive this secret.

When host trust is enabled and eligible Mac root certificates are present, `sbx` builds a separate host CA variant on top of the selected image rather than its parents so those certificates are available at runtime. Installing those certificates leaves the ordinary `:latest` tag unchanged. Custom images must include `update-ca-certificates` and OpenSSL for this step, and clients that ignore the system trust store may still need separate configuration.

Because `sbx images` reports only ordinary tags, it can show `built` even when a new VM needs a host CA variant that has not been built for your custom image. **Enable host CA import in the Mac defaults before rebuilding that variant.** Enabling it only in the workspace doesn't affect `sbx build`. Substitute your image name for `codex-java`:

```sh
sbx build codex-java
```

Rebuilding creates the matching variant for new VMs without changing any existing disk.

## Build progress and interruptions

`sbx` runs one build at a time with a private cache per `~/.sbx`, using Apple's pinned 0.13.3 builder shim instead of the shared `container build` VM. Build steps reach the network through the gateway, and Apple Container may contact image registries directly. Allow DNS, HTTP for Ubuntu packages, and HTTPS for agent downloads; `sbx` never pushes images.

Build progress is written to stderr, where `REUSED` means `sbx` reused an existing verified image or an identical build output. Redirect stderr from `sbx build` if you want a numbered log. Automatic first-use builds display progress only when attached to a terminal. If a build or verification step fails, `sbx` stops the launch rather than falling back to stock Bash.

If a build is killed, its builder container can remain running. Before stopping a leftover builder, confirm its exact ID, ownership, and that no build is active. Never remove containers by prefix, edit `~/.sbx/state/builder.json`, or prune generation tags to clear an error.
