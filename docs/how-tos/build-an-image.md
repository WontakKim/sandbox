# Inspect and build local images

Use a Containerfile for software you need after a Container ends. Start with a [complete installation](install.md) and work on the Mac in a project outside it.

**Review the recipe, parent and copied files before building or trusting the project.** A build can run commands as root in a separate VM, contact external servers and retain copied data in Image layers. Keep credentials out. The Builder doesn't mount your live project, forward your SSH agent or inherit Workspace network limits or port grants. It permits outbound access subject to [built-in exclusions](../reference/configuration.md#built-in-exclusions).

| Source | Where it comes from | How to use it |
| --- | --- | --- |
| `builtin` | [Included recipes](../../images/container/builtin) for `ubuntu`, `claude`, `codex` and `pi` | `sbx run --image claude` builds as needed. `sbx build claude` requests a rebuild. |
| `workspace` | `.sbx/Containerfile` in the selected project | A trusted configured launch without `--image` selects it before any default. `sbx build` rebuilds it explicitly. |
| `global` | `~/.sbx/images/global/NAME/Containerfile` on your Mac | Run `sbx build NAME` first. Launches use the published Image, not edits to its recipe. |

## Check the image inventory

```sh
sbx images
sbx images --format json
```

Listing doesn't build or launch anything. It checks the **current directory** for the workspace Image and doesn't prompt for trust. `workspace` / `current` identifies that project in the table, not a special `--image` selector.

| `STATUS` | Meaning and next step |
| --- | --- |
| `available` | Recipe found, no packed build shown. Build a global Image before selecting it. |
| `built` | A packed Image is present without a matching current prepared root. Launch to prepare it. |
| `ready` | A matching prepared root is present. This doesn't test the application. |
| `outdated` | Captured inputs or the managed parent differ from the recorded build. Launch a builtin or workspace Image to refresh it; rebuild a global Image explicitly. |
| `unavailable; check project trust and .sbx/Containerfile` | The current project or its recipe couldn't be verified. Check the directory, trust and inputs. |

A `warning` / `inventory` row means results are incomplete even if the command succeeded. Check definitions, storage and permissions. `PACKED` and `UNPACKED` are [logical sizes](manage-disks.md#budget-disk-space), not space you can reclaim. `-` means no size shown. JSON is an array with `source`, `name`, `status` and optional `packed_bytes` and `unpacked_bytes`.

## Define the project Image

1. Create `.sbx` in the project root if needed. You must own the project, `.sbx`, input directories and files. Don't grant group or other writes. Use exact spelling and no links.
2. Save this as `.sbx/Containerfile`. It installs Ruby and inherits Ubuntu's Bash command:

   ```dockerfile
   FROM sbx/ubuntu:latest
   USER root
   RUN apt-get update && \
       apt-get install -y --no-install-recommends ruby
   USER sandbox
   RUN ruby --version
   ```

3. **Optional:** Run `sbx build` from the project, or `sbx build -w ~/Projects/example` with your actual path. Review the [trust and access decisions](../explanations/host-access.md#project-trust) before confirming. Expect a `Built workspace/…` message, not a prepared disk or running shell.
4. Review both YAML files. **Launch gives the guest write access to the project.** Run `sbx exec -- ruby --version` from the project. Expect Ruby's version. Without step 3, the launch can build the Image first. A failed selection or build doesn't fall back to another Image.

### Copy a file

For this alternative recipe, create `.sbx/tools/config` on your Mac with non-secret text. Save the following as `.sbx/Containerfile`:

```dockerfile
FROM sbx/ubuntu:latest
COPY tools/config /opt/tools/config
```

`COPY` starts at the directory containing the recipe, **not the project root**. `sbx exec -- cat /opt/tools/config` should print the captured text. Editing that input can trigger a rebuild. Editing unrelated source doesn't. See [when changes take effect](../explanations/image-generations.md#a-rebuild-in-practice).

## Share an image between projects

For example, add Java to Codex. Choose an unused name. Run `sbx images` first to initialize private storage. Then create the recipe directory on the Mac:

```sh
mkdir -p -m 700 ~/.sbx/images/global/codex-java
```

Keep directories and files under your ownership without group or other write access. Save this as `~/.sbx/images/global/codex-java/Containerfile`:

```dockerfile
FROM sbx/codex:latest
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends openjdk-21-jdk
USER sandbox
RUN javac -version
```

Run `sbx build codex-java`. Expect `Built global/codex-java.` Review project access before running `sbx exec --image codex-java -- javac -version`. Expect Java 21. `sbx run --image codex-java` starts Codex. **Both commands can receive Codex shares.** Rebuild explicitly after changing global inputs. A valid published global Image can still launch without its recipe.

## Choose a parent

Use `FROM sbx/ubuntu:latest` for the builtin development user and tools. `sbx/NAME:latest` resolves to a verified local parent. Builtin parents build as needed. Build a global parent explicitly before building its children. A literal public base such as `ubuntu:24.04` must be adapted to satisfy the [runtime requirements](#recipe-requirements); it isn't the builtin Image.

- **Workspace build:** `sbx build` requires project trust and the selected project's recipe even with `sbx build --no-config`. There's no restricted build choice. Enabled host CA access can need approval.
- **Named build:** `sbx build ubuntu` or `sbx build codex-java` selects only that builtin or global recipe. It doesn't require project trust or consult the project, even if `-w` is supplied.
- **Both explicit forms** request a new build, ignore project YAML and `default_image`, and validate Mac YAML for the host CA setting unless `--no-config` skips it. They don't prepare a runtime filesystem. Automatic builds during launch use the launch's effective settings.

## Recipe requirements

Global names use 1–63 lowercase ASCII letters, digits or internal hyphens. Avoid builtin names, command names (`images`, `build`, `cache`, `ls`, `ps`, `shell`, `stop`, `run`, `exec`, `trust`) and the reserved `sbx-` prefix.

Use plain ASCII and uppercase instructions with one space after each instruction name. Start with one literal `FROM`. The recipe limit is **1 MiB**. The entire captured context, including the recipe and distinct copied files, is limited to **64 MiB**. No parser directives, additional stages, `ADD`, build mounts or heredocs in custom recipes.

| Instruction | Accepted form |
| --- | --- |
| `RUN` | A shell command starting with a letter, digit, `_` or `/`. Don't use `<<`. Backslashes are allowed only for line continuations as described below. |
| `USER` | `root` or `sandbox`. Finish as `sandbox`. |
| `ENV` | One assignment such as `ENV MODE=dev`. Start the name with a letter or `_`, followed by zero or more letters, digits or `_`. The unquoted value must be nonempty and contain only letters, digits or characters from `_./:-`. |
| `CMD` | A nonempty JSON array such as `CMD ["/bin/bash"]`. Each argument must be a nonempty double-quoted string containing only letters, digits or characters from `_./-`. Inside the array, spaces are allowed only after commas. Omit `CMD` to inherit the parent command. |
| `COPY` | One relative regular file to an absolute destination. Use simple path components without hidden names, `..`, spaces, globs, directories as sources or external references. Don't copy `Containerfile` or `Containerfile.dockerignore`. The Host stages copied files as `0644`. |

To continue a `RUN` on another line, end the line with a space followed by `\` and no trailing whitespace. Indent the next line with spaces or tabs. The command after the break must also start with a letter, digit, `_` or `/`. Put `&&` on one side of each break:

- **Before the break (Ruby example):** End with a space followed by `&& \`. The next command's first word may contain only letters, digits or characters from `_./-`. It must not match a build instruction, regardless of case.
- **After the break (Java example):** Start the indented line with `&&`, one space and the next command.

In the finished Image, the first `CMD` argument must be a bare executable name or an absolute path to one. The filename must start with a letter, digit or `_`. Don't use a leading `//`, a `..` path component or a trailing `/` in the executable path.

The Linux ARM64 Image must have no `ENTRYPOINT`, a nonempty command, `HOME=/home/sandbox`, an absolute search path and a unique `sandbox` account in `/etc/passwd` with nonzero UID and GID and home `/home/sandbox`. Keep the default executable and `PATH` directories outside `/workspace`. Supply `/bin/bash` for `sbx shell`. Verification doesn't prove the command will work.

## How builds use host CAs

With [host CA trust](../reference/configuration.md#host-ca-trust) enabled, eligible public roots can reach the builtin Claude, Codex and Pi download steps as a temporary build secret, including when building those parents. The downloads still check TLS and SHA-256. Custom recipes and builtin Ubuntu don't receive this secret. Runtime CA access is separate.

## Build progress and interruptions

`sbx build` reports progress on stderr. Builds run one at a time per user, so you may see `Waiting for builder` before work starts. Redirect stderr or set `TERM=dumb` for plain lines.

On a capable terminal, one line shows the current stage and elapsed time. During `Building image`, you may also see a count such as `7 steps done`. It counts completed BuildKit operations observed for that Image, including cache hits, not Containerfile instructions or a percentage. The summary shows stage durations and distinguishes a reused parent from a new build. Wait for `Built` to confirm publication.

`sbx run` shows automatic build progress with or without guest arguments. `sbx shell` shows it only without guest arguments. Both require all three streams to be terminals and `TERM` to be nonempty and neither `dumb` nor `unknown`. `sbx exec` skips the display. Skipping progress doesn't skip a required build, a prompt or a warning.

`image build failed; check the Containerfile and access to its dependencies` indicates a failed solve. Check package and registry availability and the recipe. A failed solve doesn't replace a good published Image. If `sbx` reports an index replacement with unconfirmed disk sync or a cleanup failure, check `sbx images` before trying again: the new Image may already be present.

Preparation can fail independently. Check [space and cache status](manage-disks.md#inspect-and-prune-prepared-caches) before retrying a launch. Don't edit the store, remove disks by hand or assume a repeated explicit build will only unpack the previous result.
