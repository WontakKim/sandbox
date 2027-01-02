# Use one Workspace from two terminals

Open two shells in one project, check which files they share and see what disappears when a Container ends.

## Before you start

[Build and check `sbx`](../how-tos/install.md). Use two Mac terminals, A and B, with the same installation on `PATH`. In both, enter the same new, empty project directory outside the installation, checkout and `~/.sbx`. Keep the directory and settings unchanged during the exercise.

**The guest can change your real project files.** Choose **R** for a [restricted run](../explanations/host-access.md#project-trust) at each trust prompt. This skips automatic shares and both YAML files, including outbound restrictions. It still allows network access and can build Ubuntu. Don't grant ongoing trust for the exercise. If the project is already trusted or a launch reports a [conflict](../reference/setting-lifetimes.md#running-workspace), use a fresh project instead of stopping other people's work.

## 1. Open the first shell

In A on the Mac:

```sh
sbx shell --image ubuntu
```

In A in the guest, run:

```sh
pwd
id -un
marker=$(mktemp "$HOME/demo.XXXXXXXX")
printf '%s\n' "$marker"
cd /tmp
```

Expect `/workspace`, `sandbox` and a path under `/home/sandbox`. Copy that path and keep A open.

## 2. Join from another terminal

In B on the Mac, run `sbx ls`. Find `running`, one Process and your project path. Then run:

```sh
sbx shell --image ubuntu
```

In B in the guest, run `pwd` and `ls MARKER`, replacing `MARKER` with the full path from A. Expect `/workspace`, not `/tmp`, and the file you made in A. You have separate working directories but share the guest home. Run `exit` in B. A is still open.

## 3. Try an isolated shell

In B on the Mac, run:

```sh
sbx shell --image ubuntu -i
```

In B in the guest, run `ls MARKER` with the same path. Expect a missing-file error. This Container has a fresh guest home. It still shares `/workspace` and guest `localhost` with A.

If you have another Mac prompt, run `sbx ps` there while both shells are open. Expect two `running` rows with the same Workspace ID, different Process IDs and `ISOLATED` values `no` and `yes`.

## 4. Reopen the project

Run `exit` in A. That ends the shared Container, even though B keeps the Workspace open. Run `exit` in B too. After cleanup, run `sbx ls` on the Mac. The project row should be gone.

Repeat step 1's launch in A, **without recreating the marker**. Run `ls MARKER` with the original path. Expect a missing-file error. Run `exit` to finish.

See [how Processes share a Workspace](../explanations/workspace-lifecycle.md) for the lifetime of logins and background jobs, or [build an Image](../how-tos/build-an-image.md) for tools you need again.
