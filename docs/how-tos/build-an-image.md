# Inspect and build local images

Build a custom image to add tools without changing a packaged recipe. This example adds Java 21 to Codex and keeps Codex as the startup command. If you only need Bash, Claude Code, or Codex, [launch the packaged image](../../README.md#choose-a-command) directly. Missing packaged images can build on first use.

Use the [current CLI and matching helpers](install.md) on your Mac with Apple Container 1.8.0. When running from source, use `uv run --locked sbx` in place of `sbx` from the trusted checkout root.

## Check the image inventory

Run `sbx images`. It checks definitions and ordinary local tags without starting Container, downloading images, or changing state. For example:

```text
NAME    SOURCE    STATUS
ubuntu  packaged  built
claude  packaged  not built
codex   packaged  not built
```

`packaged` identifies a built-in recipe, `user` a local recipe, and `recorded` a build record without a recipe. A wide terminal also shows the Linux ARM64 image size in decimal units and the age from its configuration, not the download date. `-` means no tag and `?` means unavailable or ambiguous metadata.

| `STATUS` | What to do |
| --- | --- |
| `built` | The `sbx/<name>:latest` tag exists. Don't assume that proves ownership, freshness, or launchability. |
| `not built` | No ordinary tag or record exists. Launch a packaged image or explicitly build a custom one. |
| `missing` | The recorded tag is gone. Check the local images. `sbx` won't silently rebuild a missing recorded tag. |
| `pending` | Publication or use as a parent hasn't been confirmed. Don't retag images or delete state to bypass the check. |
| `unknown` | The lookup failed. Read the warning and check Container availability. |

Invalid recipes or records can cause a nonzero exit without hiding other valid entries. Generation tags and host CA variants don't count toward `built`. A missing generation can block a launch even when `:latest` exists. See [why the inventories differ](../explanations/image-generations.md#why-the-inventories-differ).

## Add Java to Codex

**Use only trusted recipes.** Builds run in a separate VM with a privileged builder, no host mounts, and no SSH forwarding. The private cache can retain copied files and certificates. Keep credentials out of the image directory. [Session network rules](../reference/configuration.md#outbound-network-rules) don't restrict builds.

1. Create `~/.sandbox/images/codex-java/`. You must own the inputs and each directory from `~/.sandbox` down. Don't allow links, special files, or group or other write access.
2. Save this recipe as `Containerfile` in that directory:

   ```dockerfile
   FROM sbx/codex:latest
   USER root
   RUN apt-get update && apt-get install -y --no-install-recommends openjdk-21-jdk \
       && rm -rf /var/lib/apt/lists/*
   USER sandbox
   RUN javac -version 2>&1 | grep -E '^javac 21([.]|$)'
   ```

3. Run `sbx images`. Expect `codex-java` with source `user`. Run `sbx build codex-java`. The last `RUN` checks the compiler as `sandbox`. It fails unless `javac -version` reports Java 21.
4. Use a test project without secrets. **A disposable VM can still change the Mac project.** `-e` also keeps the configured [SSH and Codex shares](../reference/configuration.md#ssh-and-tool-sharing). Review them before launching. Replace `~/Projects/example` with the test project's path and run `sbx -e codex-java ~/Projects/example`. Expect Codex, not a Bash prompt: the image inherits the Codex command.
5. To keep a disk, exit and run `sbx codex-java ~/Projects/example` without `-e`. If you already have a disk for this image and project, it keeps its original build. [Test the new build and back up guest files before replacing that disk](manage-disks.md#replace-a-disk-safely).

## Choose a parent

Run `sbx build --help` for the build options. `sbx build IMAGE` always builds the named image, not `default_image`. Only missing packaged parents build automatically. For a user parent such as `sbx/dev:latest`, run `sbx build dev --no-config` first to build the ordinary parent without host trust. Build the child with the settings you intend to use at launch.

Rebuild parents before children after recipe changes. For example, to refresh older packaged images for OpenSSH or writable tool directories, run `sbx build ubuntu` first, then `sbx build claude` or `sbx build codex` as needed.

## Recipe requirements

Use `~/.sandbox/images/NAME/Containerfile`. Choose 1–63 lowercase ASCII letters, digits, and internal hyphens for `NAME`. Built-in names, `images`, `profiles`, `build`, `ls`, `shell`, `stop`, `rm`, and the `sbx-` prefix are reserved.

Use plain ASCII and uppercase instructions. Start with one literal `FROM`, such as `ubuntu:24.04` or `sbx/<name>:latest`. The supported subset is:

| Instruction | Accepted form |
| --- | --- |
| `RUN` | Shell command. Continue a line with a trailing `\` and an indented `&&` command as above. |
| `USER` | `root` or `sandbox`. Finish as `sandbox`. |
| `ENV` | A single simple assignment, such as `ENV MODE=dev`. |
| `CMD` | An argument list such as `CMD ["/bin/bash"]`. Omit it to inherit the parent's command. |
| `COPY` | One regular file, as in `COPY tools/config /opt/tools/config`. The installed file has mode `0644`. |

Only the validated recipe and selected files from its directory enter the build context. Hidden paths, globs, external sources, parser directives, extra stages, and build mounts aren't supported.

The result must be a Linux ARM64 image with `HOME=/home/sandbox`, writable `/tmp`, an absolute `PATH`, and no `ENTRYPOINT`. Keep the executable and search path outside `/workspace`. Supply Ubuntu-compatible Bash, coreutils (including `/usr/bin/sleep`), and `/usr/bin/setpriv`. Metadata checks don't prove the program works.

## How builds use host CAs

With [host trust](../reference/configuration.md#host-ca-trust) enabled, only the pinned Claude Code and Codex download steps receive eligible roots as a temporary build secret. They still verify TLS and SHA-256. This also applies when building a missing packaged parent. Ubuntu and user recipes don't receive this secret.

A separate variant adds certificates to the selected image, not its parents. Installing those certificates doesn't change the ordinary `:latest` tag. Custom images need `update-ca-certificates` and OpenSSL for this step. Clients that ignore the system trust store may need separate configuration.

If a new VM needs a host CA variant that hasn't been built for your custom image, `sbx images` can still show `built` for the ordinary tag. Rerun `sbx build codex-java` with the intended launch settings, substituting your image name for `codex-java`. This doesn't update an existing disk.

## Build progress and interruptions

The builder runs one build at a time and shares a private cache per `~/.sandbox`. It uses Apple's pinned 0.13.3 builder shim, not the shared `container build` VM. Build steps use the gateway. Apple Container may contact registries. Allow DNS, HTTP for Ubuntu packages, and HTTPS for agent downloads. `sbx` doesn't push images.

Progress goes to stderr. `REUSED` means a verified image or identical output was reused. Redirect stderr from `sbx build` for a numbered log. Automatic builds show progress only in a terminal. If a build or verification fails, the launch stops instead of falling back to stock Bash.

A killed build may leave its builder running. Check the exact ID, ownership, and active builds before stopping one. Never remove containers by prefix, edit `~/.sandbox/state/builder.json`, or prune generation tags to clear an error.
