# How Processes share a Workspace

Open two Ubuntu shells in the same project. Both start in `/workspace`, even if you changed directories in the first shell. They can reach each other's servers on guest `localhost`. Compatible commands also share a guest home while their Container is alive.

| Scope | What it means for your commands |
| --- | --- |
| **Workspace** | The real project path and directory identity select one active Host and runtime VM. Every Container shares the project, Linux kernel, guest network, ports and outbound rules. |
| **Image** | A verified [filesystem and default command](image-generations.md), not a saved shell. The same Image can serve many projects without sharing guest writes. |
| **Container** | Commands in it share a writable filesystem, home, `/tmp` and process namespace. Different Containers have separate guest writes and process, mount, IPC and hostname namespaces. |
| **Process** | One foreground command with its own arguments, variables, working directory, streams or terminal, exit status and descendant cleanup. A new launch never reconnects to an old terminal. |

## Choose what to share

A symlink to the same directory selects the same Workspace. A different project has a separate VM, kernel and guest loopback. Replacing or moving the project changes its identity. Keep projects separate: overlapping writable paths can block launch, and approved Mac shares can still connect otherwise separate projects.

With `sbx run --image claude` open, in another Mac terminal in that project:

- `sbx shell --image claude` opens Bash in the compatible Claude Container, including its temporary files and applicable tool mounts.
- `sbx run --image codex` can use a different Image in the same VM without replacing Claude's filesystem.
- `sbx shell --image claude -i` creates a fresh Container that later launches won't join. You still share `/workspace`, applicable Mac mounts and guest `localhost`.

Reuse requires a healthy shared Container in this run with matching Image manifest, trust mode, CA settings and approved mounts and agent access. Different names alone aren't an isolation boundary. Changes to [Workspace-wide settings](../reference/setting-lifetimes.md#running-workspace) can prevent a launch entirely, including an isolated one.

**Don't use Containers in one Workspace for mutually untrusted jobs.** A peer can edit code you run, read shared credentials or connect to a service listening only on guest loopback.

## Concurrent launches and exits

Keep a server's owning command open. Each command runs in its own Linux control group. When the foreground command exits, the Guest cleans up remaining descendants, including background jobs, without ending unrelated commands.

1. After the last command using a Container finishes, its writable layer and unmounted home are discarded. Another Container can keep the VM running without preserving those files.
2. When no Processes or pending launches remain, the Host shuts down the VM and releases the network, temporary runtime disk and Image clones. There's no idle period to reattach. The next run of the same project uses the same Workspace ID but starts fresh.

Mac writes, trust, packed Images and reusable caches outlive the run. Save intended outputs on a trusted writable mount and [declare tools in a Containerfile](../how-tos/build-an-image.md) rather than relying on guest installs.

## Why an exit can be uncertain

Once the CLI receives both the start notification and a confirmed result, it normally returns the guest exit code or 128 plus the terminating signal number. The Host can recover the result even if it missed the start notification. In that case the CLI reports `start notification lost` with the guest code or signal on stderr. It returns `1` even if the guest command succeeded.

A launch or transport error isn't necessarily a guest exit. Losing the CLI can trigger cleanup of its command while a peer keeps running. A timeout doesn't prove the command never started or that a disk detached. The Host checks recorded outcomes rather than replaying uncertain commands. [Inspect the Workspace before retrying](../how-tos/recover-a-workspace.md) and check for changes the command already made.

[Try the two-terminal walkthrough](../tutorials/two-terminals.md).
