# Test the checkout

Run the standard checks to verify the CLI, network helper, builder, and disk helper without launching VMs. Use the optional integration suites only when you need to exercise Apple Container itself.

## Run the standard checks

Run these checks from the root of a trusted checkout on an Apple Silicon Mac using `uv`, Python 3.14, Go 1.26, and Xcode 26 or later with Swift 6.2 or later. The first run may download tools and dependencies. You don't need a Homebrew installation of `sbx`.

The steps below match the [pull request workflow](../../.github/workflows/test.yml). Run each command separately, check its exit status, and stop if a check fails:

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

4. **Run the Swift tests for `sbx-builder` and `sbx-runtime`:**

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

**These suites create and remove real VMs.** Before running them:

- Run the Python standard checks first to prepare the environment.
- Have Apple Container 1.8.0 running with its default kernel installed.
- Cache both `ubuntu:24.04` and `ghcr.io/apple/containerization/vminit:0.60.1`.

Run each suite separately and stop if a prerequisite check fails:

1. **Port forwarding and exit reporting.** Checks guest exit reporting and a binary round trip through a Mac loopback port:

   ```sh
   uv run --offline --frozen \
     python -I -m unittest discover \
     -s tests -p integration_publish.py -v
   ```

2. **HTTPS downloads and trust selection.** Uses local HTTPS fixtures in a VM without networking or host mounts to verify trust selection, checksum failures, and installation without running an agent:

   ```sh
   uv run --offline --frozen \
     python -I -m unittest discover \
     -s tests -p integration_download.py -v
   ```

If a prerequisite check fails, fix the reported prerequisite before retrying. A failure before VM startup doesn't test guest behavior.

## Test CLI networking with real VMs

Use this opt-in suite to check persistent disks, `-f`, `-r`, [project port approvals](../reference/configuration.md#project-port-requests), and [changes to a running VM](../reference/setting-lifetimes.md#review-changes-to-a-running-vm). It also checks that Bash receives separate arguments after `--` in disposable and shared VMs. The suite drives the checkout's `sbx` in terminals, including confirmed restarts, forced stops, and permanent removal of test disks.

When a persistent sandbox restarts, the VM must have a fresh run ID while the sandbox ID and the disk file’s device and inode stay the same. The suite checks that stopping the VM detaches the disk and that confirmed `sbx rm` deletes it.

- **Mount changes:** The guest builds and installs a small Debian package under its own home without root or downloads. Its command, package record, and a guest-only file must survive adding, removing, and restoring file and directory shares, changing access modes, and switching sources. The suite checks the live mount options in `/proc/self/mountinfo` and writes through to the Mac only when permitted.
- **Shared restart:** With two sessions open, continuing with current settings or declining a restart must leave a new project share and reverse port unavailable. Confirming applies both to one new session.
- **Conflicting targets:** An occupied target can prevent startup after the old sessions end. The suite also checks that `sbx` rejects a target aliased by a guest link. Reopening without those shares must leave the guest file and link intact.
- **[Recovery](../how-tos/recover-a-session.md):** The suite interrupts its own launcher and confirms `sbx stop --recover` before reopening the disk. It checks that an uncertain session or a held disk lock blocks another launch. The runner intercepts VM changes during those attempts so it never tests exclusion by attaching the disk twice.

With no network settings in the Mac file, the suite checks that `default: deny` in the workspace blocks TCP connections to gateway DNS. Adding a rule to allow the gateway takes effect only after a confirmed restart. The test sends no DNS query.

The suite also checks host mounts with synthetic files. Opening a read-only share for writing must fail with a read-only filesystem error (`EROFS`), not just a permissions error.

- **[Additional host paths](../reference/configuration.md#additional-host-paths):** Approve a workspace `share` list, join the VM, and write through to a Mac directory. After the VM stops, replace the read-only file and approve it again. The guest must see the new contents and retain a guest-only copy of the original on the same disk.
- **Workspace settings:** A disposable `--no-config` launch starts with no `.sbx` directory. A persistent launch reads Git-tracked settings through a join, restart, and reopen. The guest must be able to write source files but not create, edit, delete, rename, or replace settings. After a Mac edit, a second shell in the same VM must receive the new merged environment and Git identity without changing the first shell's defaults or dirtying the tracked file.
- **Linked `known_hosts` file:** Retargeting the link requires explicit review, even if the new file has identical contents. Replacing a link to reach the same file also requires review.
- **Linked skill:** A separate disposable Ubuntu VM mounts a skill selected by `sbx` without running Claude. Links inside the skill resolve in the guest: they can reach the writable workspace but not an unshared Mac file.

**Use a trusted Mac and image.** Other local clients can reach the test listeners on Mac loopback. Guest processes can reach the granted Mac ports. Each test uses a private home and a new writable workspace. Configured CLI launches deny outbound traffic by default. The `--no-config` test skips that policy and only checks local files. The skill test runs without a network gateway. The suite doesn't mount the checkout or use your Mac `sbx` defaults.

Before running the suite:

- Run the standard Python and Go checks above. Use a regular user account with Apple Container 1.8.0 running and its default kernel installed. [Check the VM init image](../how-tos/install.md#check-the-vm-init-image): the suite requires `ghcr.io/apple/containerization/vminit:0.60.1` selected and cached for `linux/arm64`.
- Have a trusted [managed Ubuntu build](../how-tos/build-an-image.md#check-the-image-inventory) available. The suite reads only `~/.sbx/state/image-ubuntu.json` from your `sbx` state, then verifies `sbx/ubuntu:latest` and its recorded generation in isolation. A `built` status alone isn't enough. Don't rebuild, retag, prune images, or change Container services during the run.
- Keep the temporary home on the same APFS volume as Apple Container’s image snapshots. Allow disk space for the private test root and temporary archives of the image and stopped filesystem.
- Build `sbx-runtime` and both network helpers from the trusted checkout. Don’t reuse older binaries from `PATH`. Run each command separately from the checkout root and stop on error:

```sh
helpers=$(mktemp -d)
swift build --package-path src/builder --force-resolved-versions -c release --product sbx-runtime
cp src/builder/.build/release/sbx-runtime "$helpers/"
go -C src/network build -mod=readonly -o "$helpers/sbx-network" .
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 \
  go -C src/network build -mod=readonly -o "$helpers/sbx-network-guest" ./guest
```

Run the suite in the same shell:

```sh
PATH="$helpers:$PATH" uv run --offline --frozen \
  python -I -B -m unittest discover -s tests -p integration_network.py -v -f
```

Expect `OK` after the test VMs and their disks are gone. If cleanup can't be confirmed, keep the reported temporary directory. Never remove a VM by guessing from its name or creation time.

- **Persistent disk:** Keep the helpers and use the suite's checkout and Python environment. Don't run `uv` with the temporary `HOME` or use a system-wide `sbx`. From the checkout root, set `test_root` to the reported absolute path. Its `home` holds the ownership record; its `bin` contains the guarded `container` command and links to the helpers. With the default `uv` environment, run:

  ```sh
  test_root='/absolute/path/to/reported-directory'
  env -i HOME="$test_root/home" CFFIXED_USER_HOME="$test_root/home" \
    PATH="$test_root/bin:/usr/bin:/bin" TMPDIR="$test_root" \
    .venv/bin/python -I -B .venv/bin/sbx ls
  ```

  Match the workspace to `$test_root/workspace` and verify the disk ID. For [disk management](../how-tos/manage-disks.md#decide-what-to-do), repeat the same command with only `ls` replaced by the appropriate subcommand and arguments.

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
