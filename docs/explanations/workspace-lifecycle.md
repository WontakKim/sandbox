# How Processes share a Workspace

Open two Ubuntu shells in the same project. Both start in `/workspace`, even if you changed directories in the first shell. They can reach each other’s servers on guest `localhost`. By default they also share a guest home, but only while their Environment is alive.

| What you choose | What you share |
| --- | --- |
| **Workspace** — the resolved Mac directory selected with `-w` or the current directory | One Linux VM and runtime disk for the active run. All Environments share the project, kernel, `localhost`, [network policy and ports](../reference/setting-lifetimes.md#running-workspace). |
| **Image** — the software and startup command | A verified [build](image-generations.md), not a running shell or a saved home. Different Workspaces can use the same Image without sharing guest writes. |
| **Environment** — the running instance of an Image | Processes in it share a writable filesystem, including guest files and saved logins. Different Images get separate Environments. `-i` creates a fresh one even for the same Image. |
| **Process** — one foreground command started by `sbx` | Each launch has its own terminal I/O, working directory, [arguments and variables](../reference/setting-lifetimes.md#new-process), exit status and descendants. It doesn’t reattach to a previous Process. |

## Choose what to share

A symlink to the same project resolves to the same Workspace. `sbx` checks the actual directory’s identity, not just its path. Replacing the directory can block a join. Different Workspaces have separate VMs, kernels and guest loopback interfaces. They can still reach the same Mac files through overlapping projects or shared mounts.

Suppose you keep `sbx claude` open. In another Mac terminal in that project:

- `sbx shell claude` opens Bash as `sandbox` in the shared Claude Environment, with the same guest files and applicable Claude mounts. It doesn’t open a root shell or a management shell.
- `sbx codex` uses its own Environment. If Codex needs new mounts, [review the request](../reference/setting-lifetimes.md#review-changes-to-a-running-workspace) before restarting. Restarting ends **all** Processes in the Workspace.
- `sbx claude -i` creates an isolated Claude Environment. Later launches never join it. You get a separate writable filesystem and guest home, not a separate VM, project copy, or network. [Shared Mac paths](host-access.md#files-and-credentials), including any enabled writable history, still point to the originals.

Reusing an Environment requires the same Image build, configuration mode, trust and applicable access. `--isolated` doesn’t bypass these checks. **Don’t use Environments in one Workspace for mutually untrusted jobs.** A peer can edit code you run or connect to a service listening only on guest loopback.

## Concurrent launches and exits

`sbx` serializes Workspace changes. For a new run it clones a [prepared disk](image-generations.md#how-a-new-workspace-gets-its-images) and verifies the VM and guest inventory. A join uses the running VM and its existing disk. A build or cache change doesn’t replace a running filesystem.

**Keep a server’s owning Process open while you need the server.** When the foreground command exits, `sbx` cleans up its descendants, including background jobs. Other Processes keep running. On normal cleanup:

1. The last Process in an Environment exits. `sbx` discards that Environment’s guest writes, even if another Environment keeps the Workspace running.
2. The last Environment ends. `sbx` stops and removes the VM, verifies disk detachment and removes the runtime disk. The next launch starts a new run.

**Guest cleanup doesn’t undo Mac writes.** Edits to `.git`, `node_modules` or `.venv` under `/workspace` survive. Files in an unmounted guest home or `/tmp` do not. Declare tools you need again in a [Containerfile](../how-tos/build-an-image.md). Save outputs you intend to keep to a trusted writable mount before exiting.

## Why an exit can be uncertain

Each Mac launcher holds a private lock, called a lease, for its Process. A monitor checks ownership and guest status. `sbx` uses the guest exit status, not the terminal connection’s return code. A child holding output open doesn’t keep the foreground command alive. A cleanup failure can turn a successful command into a nonzero launcher exit.

Verified launcher loss or terminal hangup can trigger cleanup of that Process and its descendants without ending a live peer. Silence, end of input or a broken monitor connection alone doesn’t prove loss. A timed-out request can still take effect. `sbx` can block reuse or shutdown rather than repeat an uncertain operation or delete an unverified disk. [Check recovery](../how-tos/recover-a-workspace.md) if a run remains listed.

To see the normal lifecycle in practice, [open two terminals on one project](../tutorials/two-terminals.md).
