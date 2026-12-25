# What the guest can access

The VM separates Linux processes from macOS. It doesn't isolate the project directory you choose. The guest sees the original Mac files at `/workspace`, including `.git`, project settings, and any credentials stored there.

**Use a separate project directory without secrets.** Keep the launcher checkout, its environment, and the helper binaries outside the writable workspace. Otherwise a guest could change code that runs on your Mac.

## Files and credentials

The lifetime of a file depends on where you save it:

| Location | What survives |
| --- | --- |
| `/workspace/notes.txt` | The file is on the Mac. Guest edits and deletions take effect immediately, even with `-e`. |
| `/home/sandbox/notes.txt` | An ordinary guest file survives a persistent VM stop. Removing the guest disk removes that copy. |
| A shared home file or directory | The guest sees a live host mount. Discarding a guest doesn't roll back host changes. |

By default the guest can read `~/.ssh/known_hosts` and [selected tool files](../../README.md#control-ssh-and-tool-sharing) from the Mac when present. Tool selection follows the verified executable. For example, a custom image that runs `/opt/tools/claude` uses the Claude defaults regardless of the image name.

Read-only prevents writes through the mount, not copying or disclosure. In-place edits can reach a running guest. Replacing a file can change its identity and block the next launch.

Your [Git name and email](../../README.md#choose-a-git-identity) identify commits. They don't authenticate you. The following permissions are off by default:

- [SSH agent forwarding](../../README.md#control-ssh-and-tool-sharing) exposes the entire agent. The guest can request signatures from any key the agent makes available, not just a key for this project.
- Sharing [Claude settings](../../README.md#control-ssh-and-tool-sharing) mounts the entire `~/.claude/settings.json` file read-only. The guest can read secrets in the file, and hooks can run commands.
- Sharing [Claude project history](../../README.md#share-claude-project-history) gives the guest read-write access to the project's entire history directory, not just one conversation. Guest edits and deletions affect the Mac and survive disk removal.

## Network and trust

Each VM starts without Apple Container's default network. A guest helper sends traffic over a private `container exec` stream to a gateway on the Mac. If the gateway fails to start, the launch stops instead of falling back to the default network.

Three separate decisions affect an outbound HTTPS request:

1. **Name lookup.** With `network.default: deny`, allow `192.168.127.1` to use gateway DNS on port 53. A successful lookup doesn't grant access to the addresses it returns.
2. **Connection.** The gateway filters IPv4 TCP and UDP by [exact destination address](../../README.md#restrict-outbound-traffic). It checks direct destinations against the Mac's interface addresses before forwarding, not when opening the socket. This isn't a guarantee that the Mac is unreachable. Other reachable private networks are allowed by default.
3. **Certificate verification.** [Host CA trust](../../README.md#control-host-ca-trust) adds eligible public roots to a separate guest image variant. It can't fix DNS failures or refused connections. Clients that use their own trust stores may ignore the added roots.

Session policies don't restrict image builds, including first-use builds. Only the packaged agent download steps receive eligible roots as a temporary build secret.

Inbound access is separate. No port opens on the Mac by default. [Publishing a port](../../README.md#reach-a-development-server-from-the-mac) exposes a listening guest service on Mac loopback to any local client. `Monitoring` means the launcher is watching for a service, not that the port is open.

## Disposable guests and host defaults

`-e` changes the guest disk's lifetime. It doesn't disable sharing. `--no-config` skips home shares, Git defaults, host trust, and configured settings **including outbound rules**. The gateway's [built-in exclusions](../../README.md#test-the-standalone-network-helper) still apply. Neither option makes the project read-only.

Before changing a running project, check [when each setting takes effect](../reference/setting-lifetimes.md).
