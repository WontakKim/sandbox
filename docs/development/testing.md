# Test the checkout

Run the standard checks to test the CLI, network helpers, Workspace guest, builder, and runtime without launching VMs. The pull request workflow doesn’t exercise a live Workspace. Run the opt-in integration suites separately when you need to test Apple Container itself.

## Run the standard checks

Run these checks from the root of a trusted checkout on an Apple Silicon Mac using `uv`, Python 3.14, Go 1.26, and Xcode 26 or later with Swift 6.2 or later. The first run may download tools and dependencies. You don't need a Homebrew installation of `sbx`.

On every pull request, [Test](../../.github/workflows/test.yml) runs the Python and Go suites on Ubuntu, checks the Go targets with `go vet`, builds the Linux guest tools and checks the formula’s Ruby syntax. [Swift](../../.github/workflows/swift.yml) runs on macOS for changes to `src/builder/` or the Swift workflow itself. Linux doesn’t exercise case-insensitive filesystem behavior or macOS-specific APIs. Run the following checks on your Mac before releasing. Stop if a check fails:

1. **Run the Python CLI test suite:**

   ```sh
   uv run --locked --python 3.14 \
     python -m unittest discover -s tests -v
   ```

2. **Run the Go network helper tests:**

   ```sh
   go -C src/network test -mod=readonly ./...
   ```

3. **Run `go vet` on the network helper.** Expect no diagnostics:

   ```sh
   go -C src/network vet -mod=readonly ./...
   ```

4. **Test and check the Workspace guest.** Run the native Go tests and vet both the native and Linux ARM64 code:

   ```sh
   go -C src/guest test -mod=readonly ./...
   go -C src/guest vet -mod=readonly ./...
   CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go -C src/guest vet -mod=readonly ./...
   ```

5. **Build and check the four Linux ARM64 tools.** The script downloads and verifies pinned containerd and `runc` artifacts. Use a fresh directory outside `PATH`:

   ```sh
   guest_tools=$(mktemp -d)
   bash src/guest/build.sh "$guest_tools"
   test -x "$guest_tools/sbx-guest" &&
     test -x "$guest_tools/containerd" &&
     test -x "$guest_tools/containerd-shim-runc-v2" &&
     test -x "$guest_tools/runc"
   ```

6. **Run the Swift tests for `sbx-builder` and `sbx-runtime`:**

   ```sh
   swift test \
     --package-path src/builder \
     --force-resolved-versions \
     -c release
   ```

Expect the Python, Go, and Swift suites to pass with zero errors.

Always run the Python suite through `uv run`: some tests invoke `sbx` by name, so importing the checkout's Python package alone doesn't guarantee subprocesses run the same version. The packaging test runs `uv build --offline`; if it reports a missing build dependency, confirm that the required version is in your `uv` cache.

To test the CLI interactively outside these suites, [install the matching helpers](../how-tos/install.md#install-matching-helpers) and point `sbx` at a separate writable project. Never give a guest write access to the checkout.

## Check a local Homebrew build

Use this check only for the [local Homebrew installation](../../README.md#installation). **Running `brew test` can persistently enable Homebrew developer mode**, so future updates may track Homebrew's `main` branch instead of stable releases. Homebrew can also reject mismatched dependency versions before the formula test runs.

If that change is acceptable, run:

```sh
brew test --HEAD local/sbx/sbx
```

The formula test verifies the installed CLI and helper layout using a simulated image inventory. It doesn't launch a guest VM.

## Test with disposable VMs

**These opt-in checks create and remove real VMs.** Run the standard Python checks first. Have Apple Container 1.8.0 running with its default kernel installed and both `ubuntu:24.04` and `ghcr.io/apple/containerization/vminit:0.60.1` cached for Linux ARM64. Run each check separately from the checkout root.

1. **Port forwarding.** Any local Mac client can reach the test listener on loopback. The test restarts the guest listener and checks a binary reply after the client closes its sending side. Keep the `-k` filter: the same file also contains a [persistent CLI check](#test-cli-networking-with-real-vms) with different prerequisites.

   ```sh
   uv run --offline --frozen \
     python -I -B -m unittest discover -s tests -p integration_publish.py \
     -k ListenerIntegrationTests -v -f
   ```

2. **Download trust and checksums.** A VM without networking or host mounts uses local fixtures in place of `curl` downloads. The check exercises trust selection, checksum failures, and installation without running an agent.

   ```sh
   uv run --offline --frozen \
     python -I -B -m unittest discover -s tests -p integration_download.py -v -f
   ```

Expect `OK` for each check. Stop if a prerequisite fails. A failure before VM startup doesn't test guest behavior.

## Test CLI networking with real VMs

Use these opt-in checks for the foreground CLI and Workspace lifecycle. **They create real VMs, interrupt test launchers, confirm restarts and forced stops, and permanently remove test disks.** Run on a trusted Mac. Local clients can reach test listeners on Mac loopback, and guest processes can reach the Mac ports granted to them.

### Prepare the Workspace checks

Both the persistent exit check in `integration_publish.py` and the suite in `integration_network.py` require the following:

- Run the standard Python and Go checks above. Use a regular, non-root account with Apple Container 1.8.0 running and its default kernel installed. [Check the VM init image](../how-tos/install.md#check-the-vm-init-image): `ghcr.io/apple/containerization/vminit:0.60.1` must be selected and cached for `linux/arm64`.
- Have a completed, trusted [managed Ubuntu build](../how-tos/build-an-image.md#check-the-image-inventory). The runner reads `~/.sbx/state/image-ubuntu.json` from your account and verifies `sbx/ubuntu:latest` and its recorded generation. A `built` status or stock `ubuntu:24.04` alone isn’t enough. Don’t rebuild, retag, prune images, or change Container services during the run.
- [Build the matching helpers](../how-tos/install.md#install-matching-helpers) from this checkout. The runner requires **you** to own the directory containing the resolved `sbx-runtime`, with mode **`0700`**. You must also own the four regular files beside it: `sbx-guest`, `containerd`, `containerd-shim-runc-v2` and `runc`. Use the private checkout layout, not a shared installation. Keep executable `sbx-network-guest` beside the resolved `sbx-network`. Put only the Mac helpers on your `PATH`.
- Allow space for the private test disk, Snapshots and temporary image exports. [Check the helper paths](../how-tos/install.md#check-the-installation) before running the commands below in the same shell.

Each test uses a temporary `HOME`, a new writable Workspace and only synthetic data for any additional shares. It doesn’t mount the checkout or use your `sbx` defaults. The runner still inspects the real Apple Container inventory. It uses guarded `container` and `sbx-runtime` commands and stages private, non-executable copies of the four Linux tools beside the runtime guard.

Configured test launches use an outbound deny policy. **`--no-config` skips that policy** in both disposable and persistent tests. The `uv --offline` option doesn’t restrict guest networking.

### Run the Workspace checks

1. **Foreground exit.** This check launches a persistent Ubuntu Process through the checkout’s CLI in a pseudoterminal. It checks that stdin and stdout are terminals, the command runs as a non-root user in `/workspace`, and the CLI returns the guest’s exit status `37`. It then checks for a stopped VM and no leftover exit record.

   ```sh
   uv run --offline --frozen \
     python -I -B -m unittest discover -s tests -p integration_publish.py \
     -k PublishIntegrationTests -v -f
   ```

2. **Networking and lifecycle.** Run the full suite for `-f`, `-r`, [project port approvals](../reference/configuration.md#project-port-requests), and [changes to a running VM](../reference/setting-lifetimes.md#review-changes-to-a-running-vm):

   ```sh
   uv run --offline --frozen \
     python -I -B -m unittest discover -s tests -p integration_network.py -v -f
   ```

Expect `OK` for each command. If a prerequisite or cleanup check fails, stop before running another suite.

### What the networking suite checks

Bash receives separate arguments after `--` in disposable and shared VMs. A restart must change the VM run ID without changing the disk ID, device or inode. Stopping the VM must detach the disk. Only confirmed `sbx rm` deletes it.

- **Mount changes:** The guest builds a small Debian package and installs it with `dpkg` under its own home without root or downloads. This checks persistence of user files and package records, not system-wide `apt` installs. Its command, package record, and a guest-only file must survive adding, removing, and restoring file and directory shares, changing access modes, and switching sources. The suite checks live mount options in `/proc/self/mountinfo` and writes through to the Mac only when permitted.
- **Shared restart:** With two Processes open, continuing with current settings or declining a restart must leave a new project share and reverse port unavailable. Confirming applies both to one new Process.
- **Conflicting targets:** An occupied target can prevent startup after the old Processes end. The suite also checks that `sbx` rejects a target aliased by a guest link. Reopening without those shares must leave the guest file and link intact.
- **Configuration modes:** Switching from configured Ubuntu (`off`) to `--no-config` (`bare`) requires a confirmed restart without a continue option. Both slots keep distinct guest home files on one disk across reopens. `sbx ls` must show one Workspace total. `sbx ls ID` must attribute those Processes only to the active slot.
- **Launcher loss with a peer:** The runner kills one of its two launchers. The surviving shell must still work in the same VM after the other Process and its background child are gone.
- **[Recovery](../how-tos/recover-a-workspace.md) after the last launcher exits:** The runner terminates its launcher and waits for cleanup. It exercises confirmed `sbx stop --force ID` only if the monitors have exited with a verified lost owner still recorded. It also checks that a held disk lock blocks another launch before attachment and that reopening preserves a guest file.

With no network settings in the Mac file, the suite checks that `default: deny` in the workspace blocks TCP connections to gateway DNS. Adding a rule to allow the gateway takes effect only after a confirmed restart. The test sends no DNS query.

The suite also checks host mounts with synthetic files. Opening a read-only share for writing must fail with a read-only filesystem error (`EROFS`), not just a permissions error.

- **[Additional host paths](../reference/configuration.md#additional-host-paths):** Approve a workspace `share` list, join the VM, and write through to a Mac directory. After the VM stops, replace the read-only file and approve it again. The guest must see the new contents and retain a guest-only copy of the original on the same disk.
- **Workspace settings:** A disposable `--no-config` launch starts with no `.sbx` directory. A persistent launch reads Git-tracked settings through a join, restart, and reopen. The guest must be able to write source files but not create, edit, delete, rename, or replace settings. After a Mac edit, a second shell in the same VM must receive the new merged environment and Git identity without changing the first shell's defaults or dirtying the tracked file.
- **Linked `known_hosts` file:** Retargeting the link requires explicit review, even if the new file has identical contents. Replacing a link to reach the same file also requires review.
- **Linked skill:** A separate disposable Ubuntu VM mounts a skill selected by `sbx` without running Claude. Links inside the skill resolve in the guest: they can reach the writable workspace but not an unshared Mac file.

### If Workspace cleanup fails

If either Workspace check reports `cleanup not confirmed`, **keep the reported temporary directory intact and private**. The runner checks the test disk and VM identities before cleanup. Don’t bypass the guards or guess ownership from a name or creation time.

- **Persistent disk:** Keep the helpers and use the original checkout and Python environment. Don’t run `uv` with the temporary `HOME` or use a system-wide `sbx`. From the checkout root, set `test_root` to the reported absolute path. Its `home` holds the test state; `bin` contains guards, identity records and private guest tools. With the default `uv` environment, run:

  ```sh
  test_root='/absolute/path/to/reported-directory'
  env -i HOME="$test_root/home" CFFIXED_USER_HOME="$test_root/home" \
    PATH="$test_root/bin:/usr/bin:/bin" TMPDIR="$test_root" \
    .venv/bin/python -I -B .venv/bin/sbx ls
  ```

  Match the Workspace to `$test_root/workspace` and verify the disk ID in that row. For [disk management](../how-tos/manage-disks.md#decide-what-to-do), repeat the same command with only `ls` replaced by the appropriate subcommand and arguments. If a guard refuses or ownership remains uncertain, preserve the directory and seek operator assistance.

- **Disposable VM (`-e` or the skill test):** It won't appear in `sbx ls`. [Check the disposable guest](../how-tos/manage-disks.md#check-a-disposable-guest) in Apple Container. Confirm the exact ID, ownership, and mount from `<reported-directory>/workspace` before taking action.

## Test the standalone network helper

Ordinary `sbx` launches start the network gateway automatically. Use this diagnostic only with a separate, trusted Linux ARM64 test VM—never with a managed project disk. The two-argument invocation below **doesn't apply `config.yaml` rules**, though [built-in exclusions](../reference/configuration.md#built-in-exclusions) still apply.

1. **[Install the network helpers](../how-tos/install.md#install-matching-helpers)** and keep `sbx-network-guest` beside the actual `sbx-network` executable. If `sbx-network` is a symlink, place `sbx-network-guest` in the directory of its resolved target, not the directory containing the link.

2. **Create and start a test VM** with `--network none --dns 192.168.127.1 --cap-add NET_ADMIN`. Run a non-root workload inside it, because guest root can change the network configuration.

3. **On the Mac**, start the helper against the running VM. Replace `/absolute/path/to/container` with the Container executable path and `ID` with the exact test VM ID:

   ```sh
   sbx-network /absolute/path/to/container ID
   ```

4. **Wait for `READY`** before testing guest connections, and leave the helper running until you stop the test VM.

The guest helper configures TAP as root, then relays frames as UID/GID 65534 over a private `container exec -i` stream. `READY` confirms that the gateway has started, not that a particular destination is reachable.
