# What the guest can access

The VM separates Linux processes from macOS. It doesn't isolate the project directory you choose. At `/workspace` the guest sees the original Mac files, including `.git`, project settings, and any credentials stored there.

**Choose a project directory without secrets.** Keep the launcher checkout, its environment, and the helper binaries outside the writable workspace. Otherwise a guest could change code that runs on your Mac.

## Files and credentials

Where a file lives determines which changes reach the Mac and what survives cleanup.

| Location | Effect of a guest change |
| --- | --- |
| `/workspace/notes.txt` | Edits and deletions affect the Mac immediately, even with `-e`. |
| `/home/sandbox/notes.txt` | An ordinary guest file survives a persistent VM stop. Removing the guest disk removes that copy. |
| A shared home file or directory | This is a live host mount, not a copy. Discarding a guest doesn't roll back changes to writable mounts. |

By default, `sbx` mounts the Mac's `~/.ssh/known_hosts` and [selected tool files](../reference/configuration.md#ssh-and-tool-sharing) read-only when present. Tool selection follows the verified executable. For example, a custom image running `/opt/tools/claude` uses the Claude defaults regardless of the image name.

Read-only prevents writes through the mount, not copying or disclosure. In-place edits can reach a running guest. Replacing a file can change its identity and block the next launch.

By default, the guest can receive your Mac's global Git name and email. `sbx` reads those fields without following includes. They identify the commit author but don't authenticate you. Set [`git.user`](../reference/configuration.md#git-identity) to supply a different name and email without reading the Mac's Git configuration.

The guest doesn't inherit your entire shell environment, but it can read, print, and save [variables you pass](../reference/configuration.md#session-variables).

These permissions are off by default:

- [SSH agent forwarding](../reference/configuration.md#ssh-and-tool-sharing) exposes the entire agent. The guest can request signatures from any key the agent makes available, not just a key for this project.
- Sharing [Claude settings](../reference/configuration.md#ssh-and-tool-sharing) mounts the entire `~/.claude/settings.json` file read-only. The guest can read secrets in the file, and hooks can run commands.
- Sharing [Claude project history](../reference/configuration.md#claude-project-history) gives the guest read-write access to the project's entire history directory, not just one conversation. Guest edits and deletions affect the Mac and survive disk removal.

## Network and trust

Each VM starts without Apple Container's default network. A guest helper sends traffic over a private `container exec` stream to a gateway on the Mac. A gateway startup failure stops the launch instead of falling back to the default network.

Three separate decisions affect an outbound HTTPS request:

1. **Name lookup.** With `network.default: deny`, allow `192.168.127.1` to use gateway DNS. A successful lookup doesn't grant access to the addresses it returns.
2. **Connection.** The gateway filters IPv4 TCP and UDP by [exact destination address](../reference/configuration.md#outbound-network-rules). It [checks the Mac's interface addresses](../reference/configuration.md#built-in-exclusions) before forwarding TCP SYN packets and UDP datagrams, not when opening a socket. This doesn't guarantee the Mac is unreachable. Other reachable private networks are allowed by default.
3. **Certificate verification.** [Host CA trust](../reference/configuration.md#host-ca-trust) adds eligible public roots to a separate guest image variant. It can't fix DNS failures or refused connections. Clients that use their own trust stores may need separate configuration.

Session policies don't restrict image builds, including first-use builds. Only the [packaged agent download steps](../how-tos/build-an-image.md#how-builds-use-host-cas) receive eligible roots as a temporary build secret.

Inbound access is separate. No port opens on the Mac by default. [Publishing a port](../../README.md#reach-a-development-server-from-your-mac) exposes a listening guest service on Mac loopback to any local client. `Monitoring` means the launcher is watching for a service, not that the port is open.

## Disposable guests and host defaults

`-e` changes the guest disk's lifetime. It doesn't disable sharing. `--no-config` skips home shares, Git defaults, host trust, and configured settings **including outbound rules**. The gateway's [built-in exclusions](../reference/configuration.md#built-in-exclusions) still apply. Neither option makes the project read-only.

Before changing a running project, check [when each setting takes effect](../reference/setting-lifetimes.md).
