# Inspect and build local images

Define tools in a Containerfile when you need them again after an Environment ends. Put the recipe in **`.sbx/Containerfile` for one project** or **`~/.sbx/images/NAME/Containerfile` for several projects**. If you only need Bash, Claude Code, Codex or Pi, [launch a builtin Image](../../README.md#choose-a-command) directly.

Use the [current CLI and matching helpers](install.md) with Apple Container 1.8.0, APFS storage and the [VM init image](install.md#check-the-vm-init-image). Run the examples on your Mac from a trusted project without secrets. From the `sbx` checkout, substitute `uv run --locked sbx` and pass `-w ~/Projects/example` before any `--` separator for launches, shells and project builds. Replace the example path with your project’s path. `sbx images` inspects the current directory only for a project recipe.

**Review the recipe, parent and copied files before building or launching.** The privileged builder runs in a separate VM. It gets captured inputs, not your live project, home, SSH agent or tool logins. The Image and private build cache can retain copied files. Keep secrets out. Workspace [outbound rules](../reference/configuration.md#outbound-network-rules) don’t restrict builds, including automatic builds. Allow DNS, HTTP for Ubuntu packages and HTTPS for agent downloads. Apple Container may also contact registries directly.

## Check the image inventory

List definitions and ordinary builds without starting Container, downloading Images or launching the project:

```sh
sbx images
sbx images --format json
```

`SOURCE` is `builtin` for `ubuntu`, `claude`, `codex` and `pi`; `global` for named local Images; and `workspace` for the current project’s `.sbx/Containerfile`. The `workspace` label isn’t a name you pass to `sbx`. JSON returns an array with `image`, `source` and `status`.

| `STATUS` | Meaning and next step |
| --- | --- |
| `not built` | No local tag or build record. Launch a builtin or workspace Image to build it automatically, or build a global Image explicitly. |
| `ready` | The ordinary tag and immutable build match the record. Where a recipe is available, its checked inputs match. This doesn’t verify a host CA variant, disk cache or working application. |
| `outdated` | Inputs changed. Launch to refresh a builtin or workspace build. Rebuild a global Image explicitly to apply its edits. |
| `building` | A build is in progress. Check again after it finishes. |
| `unknown` | `sbx` couldn’t verify the build. Check diagnostics, local Container availability, the recipe and managed tags. |

A wide terminal can also show the Linux ARM64 size and the age from the image configuration, not the download date. `-` means no tag and `?` means unavailable metadata. Check the command’s exit status and warnings: invalid entries can produce partial results, and an unavailable tag lookup can leave `unknown` rows. See [why the inventories differ](../explanations/image-generations.md#why-the-inventories-differ).

## Define the project environment

1. In the project root, create `.sbx` if needed. You must own the project directory, `.sbx`, and the recipe and input paths below it. Don’t give group or others write access. Use regular files without symbolic or hard links.

2. Save this recipe as `.sbx/Containerfile`. It adds Ruby to Ubuntu and inherits Bash as the default command.

   ```dockerfile
   FROM sbx/ubuntu:latest
   USER root
   RUN apt-get update \
       && apt-get install -y --no-install-recommends ruby \
       && rm -rf /var/lib/apt/lists/*
   USER sandbox
   RUN ruby --version
   ```

3. **Optional:** build and prepare the cache without opening a shell. `sbx build` requires the selected project’s Containerfile. Use `sbx build -w ~/Projects/example` from another directory.

   ```sh
   sbx build
   ```

4. Review [host access](../explanations/host-access.md) and `.sbx/config.yaml` first. **The guest can change your original project files.** Run the following from your project:

   ```sh
   sbx shell -- -c 'ruby --version'
   ```

   Expect Ruby’s version. Both `sbx shell` and `sbx` select the recipe ahead of either `default_image` and build it when needed. An explicit Image such as `sbx ubuntu` bypasses the project recipe, not its access settings. An invalid selected recipe or failed build stops launch rather than falling back to Ubuntu.

**`COPY` sources are relative to the directory containing the Containerfile.** For example, create a non-secret file at `.sbx/tools/config` on your Mac. This alternative `.sbx/Containerfile` installs it in Ubuntu:

```dockerfile
FROM sbx/ubuntu:latest
COPY tools/config /opt/tools/config
```

The `COPY` instruction reads `.sbx/tools/config`, **not** `tools/config` in the project root. Only named files enter the build context alongside the recipe. Changing a copied file can trigger an automatic rebuild. Editing unrelated project source doesn’t. See [when changes take effect](../explanations/image-generations.md#a-rebuild-in-practice).

## Share an image between projects

Global Images require an explicit build. A launch uses the verified published build, not your edits to the recipe. A global build can remain available even without its original definition. Rebuild intentionally after changing inputs.

### Add Java to Codex

1. Create the directory on your Mac. You must own each directory from `~/.sbx` down and each input file. Use no links or group or other write access.

   ```sh
   mkdir -p ~/.sbx/images/codex-java
   ```

2. Save the recipe as `~/.sbx/images/codex-java/Containerfile`:

   ```dockerfile
   FROM sbx/codex:latest
   USER root
   RUN apt-get update \
       && apt-get install -y --no-install-recommends openjdk-21-jdk \
       && rm -rf /var/lib/apt/lists/*
   USER sandbox
   RUN javac -version 2>&1 | grep -E '^javac 21([.]|$)'
   ```

3. Run `sbx images`. Look for `codex-java` with source `global`. Build the Image and prepare its cache:

   ```sh
   sbx build codex-java
   ```

4. Check the project and its access settings before launching. **A shell in this Image can see its applicable Codex shares**, and the project stays writable. Substitute your project path:

   ```sh
   sbx shell codex-java -w ~/Projects/example -- -c 'javac -version'
   ```

   Expect Java 21. Run `sbx codex-java -w ~/Projects/example` to start Codex instead. Other projects can select the same Image without sharing its writable guest home.

## Choose a parent

`sbx build IMAGE` builds the named builtin or global Image. `sbx build` without a name builds the workspace recipe, **even with `--no-config`**. Explicit builds ignore `default_image` and workspace YAML. They use Mac settings for host CA trust unless you pass `--no-config`. Automatic builds during launch use the [effective setting](../reference/configuration.md#host-ca-trust) from both files.

`sbx` resolves managed parents to verified generations and automatically builds builtin parents when needed. If a recipe uses `FROM sbx/dev:latest` and `dev` is global, build the parent explicitly first, for example `sbx build dev --no-config`. When updating a global parent, build it before its children. A child uses the ordinary parent build, not its host CA variant.

## Recipe requirements

For global names, use 1–63 lowercase ASCII letters, digits and internal hyphens. Builtin names, `images`, `build`, `cache`, `ls`, `ps`, `shell`, `stop`, `workspace`, names starting with `sbx-` and `workspace-` followed by exactly 48 lowercase hexadecimal digits are reserved.

Use plain ASCII and uppercase instructions. Start with a single literal `FROM` line such as `FROM ubuntu:24.04` or `FROM sbx/ubuntu:latest`. Only these additional instructions are supported:

| Instruction | Accepted form |
| --- | --- |
| `RUN` | A shell command. For a continuation, end the line with a space and `\`, then start the next line with an indented `&&` command. |
| `USER` | `root` or `sandbox`. Finish as `sandbox`. |
| `ENV` | A single simple assignment, such as `ENV MODE=dev`. |
| `CMD` | A JSON list of simple arguments, such as `CMD ["/bin/bash"]`. Omit it to inherit the parent command. |
| `COPY` | One regular file and an absolute destination. The captured file gets mode `0644`. No hidden paths, `..`, globs, directories or external sources. |

Don’t copy the recipe or its ignore file. Parser directives, extra build stages and build mounts aren’t supported in custom recipes.

Use a Linux ARM64 Image with no `ENTRYPOINT`, `HOME=/home/sandbox`, an absolute `PATH` and a writable `/tmp`. Provide a `sandbox` account in `/etc/passwd` with nonzero user and group IDs and home `/home/sandbox`. Use the same numeric IDs in Images sharing the [forwarded SSH socket](../reference/configuration.md#ssh-and-tool-sharing). Keep the command executable and `PATH` directories outside `/workspace`. Provide `/bin/bash` for `sbx shell` and variable injection. Git defaults also use `/usr/bin/mktemp` and `/bin/rm`. Metadata verification doesn’t prove that the application works.

## How builds use host CAs

When [host trust](../reference/configuration.md#host-ca-trust) is enabled, only the pinned Claude Code, Codex and Pi download steps can receive eligible Mac roots as a temporary build secret. They still check TLS and SHA-256. The same applies when building a builtin parent. Ubuntu and custom recipes don’t receive this secret.

With eligible roots, `sbx` builds a separate variant of the selected Image for runtime trust. Custom Images need `update-ca-certificates` and OpenSSL for this step. The ordinary tag stays unchanged. For a global Image, enable `trust_host_cas` in **Mac defaults** and run `sbx build IMAGE` to supply a missing variant. Enabling it only in the project doesn’t affect the explicit build.

## Build progress and interruptions

`sbx` serializes builds under `~/.sbx` and uses a private builder cache. Explicit build progress goes to stderr; `REUSED` can mean a verified build or identical output. Automatic build progress appears only when stderr is a terminal. An Image build and disk preparation can fail separately. If the build succeeded but preparation failed, fix the reported problem and retry a launch in a new Workspace run. `sbx` can prepare the cache again from the verified Image. Repeating an explicit build requests another build.

If a build is interrupted, its builder VM can remain running. Don’t stop anything without confirming exact identity, ownership and that no build is active. Never remove containers by prefix, edit state or prune managed tags to clear an error.
