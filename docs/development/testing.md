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

## Test agent downloads with a real VM

**This opt-in check creates and removes a real VM.** Run the standard Python checks first. Have Apple Container 1.8.0 running with its default kernel installed and both `ubuntu:24.04` and `ghcr.io/apple/containerization/vminit:0.60.1` cached for Linux ARM64. From the checkout root, run:

```sh
uv run --offline --frozen \
  python -I -B -m unittest discover -s tests -p integration_download.py -v -f
```

Expect `OK`. A VM without networking or host mounts uses local fixtures instead of live downloads for Claude Code, Codex and Pi. This checks trust selection, checksum failure and installation steps, not real agent execution or sign-in. A setup failure before VM startup doesn’t test guest behavior.

## Test CLI networking with real VMs

Use these opt-in checks for the foreground CLI and Workspace lifecycle. **They create real preparation and Workspace VMs, interrupt test launchers, confirm restarts and forced stops, and remove test runtime disks.** Run on a trusted Mac. Local clients can reach test listeners on Mac loopback, and guest processes can reach the Mac ports granted to them.

### Prepare the Workspace checks

Both `integration_publish.py` and `integration_network.py` require the following:

- Run the standard Python and Go checks above. Use a regular, non-root account with Apple Container 1.8.0 running and its default kernel installed. [Check the VM init image](../how-tos/install.md#check-the-vm-init-image): `ghcr.io/apple/containerization/vminit:0.60.1` must be selected and cached for `linux/arm64`.
- Have a completed [managed Ubuntu build](../how-tos/build-an-image.md#check-the-image-inventory) matching this checkout’s builtin recipe. The runner reads `~/.sbx/state/images/image-ubuntu.json` from your account and verifies `sbx/ubuntu:latest` and its recorded generation. Stock `ubuntu:24.04` alone isn’t enough. If you need to build Ubuntu, review the [build requirements](../how-tos/build-an-image.md) first. Don’t rebuild, retag, prune Images or change Container services during the run.
- [Build the matching helpers](../how-tos/install.md#install-matching-helpers) from this checkout. The runner requires **you** to own the directory containing the resolved `sbx-runtime`, with mode **`0700`**. You must also own the four regular files beside it: `sbx-guest`, `containerd`, `containerd-shim-runc-v2` and `runc`. Use the private checkout layout, not a shared installation. Keep executable `sbx-network-guest` beside the resolved `sbx-network`. Put only the Mac helpers on your `PATH`.
- Use APFS for temporary test storage. Allow space for private prepared caches, runtime clones and temporary Image exports. [Check the helper paths](../how-tos/install.md#check-the-installation) before running the commands below in the same shell.

Each test uses a temporary `HOME`, a new writable Workspace and only synthetic data for any additional shares. It doesn’t mount the checkout or use your `sbx` defaults. The runner still inspects the real Apple Container inventory. It uses guarded `container` and `sbx-runtime` commands and stages private, non-executable copies of the four Linux tools beside the runtime guard.

The runner starts with `trust_host_cas: false` and outbound deny in its temporary Mac defaults. Some tests change the policy. **`--no-config` skips configured restrictions.** The `uv --offline` option doesn’t restrict guest networking.

### Run the Workspace checks

1. **Foreground exit and port forwarding.** Both test classes in `integration_publish.py` use the guarded Workspace runner. One checks a non-root terminal in `/workspace`, guest exit status `37` and cleanup. The other restarts a guest listener and checks a binary reply after the client closes its sending side.

   ```sh
   uv run --offline --frozen \
     python -I -B -m unittest discover -s tests -p integration_publish.py -v -f
   ```

2. **Networking and lifecycle.** Run the full suite for `-f`, `-r`, [project port approvals](../reference/configuration.md#project-port-requests), and [changes to a running Workspace](../reference/setting-lifetimes.md#review-changes-to-a-running-workspace):

   ```sh
   uv run --offline --frozen \
     python -I -B -m unittest discover -s tests -p integration_network.py -v -f
   ```

Expect `OK` for each command. If a prerequisite or cleanup check fails, stop before running another suite.

### What the networking suite checks

The suite exercises the checkout CLI and checks the following behavior:

- **Shared and isolated shells:** Bash receives separate arguments after `--`. A shared shell sees its peer’s guest home and `/tmp`. An isolated shell can change the same project files and connect over guest `localhost`, but doesn’t share guest-only writes. Inventory distinguishes both Environments.
- **Restarts and exits:** A confirmed restart starts a new run. Guest files, links and a package installed under the guest home don’t survive. Switching to `--no-config` requires a restart without a continue option. The suite checks that final exit and forced shutdown discard guest changes and that forwarding ends with the Workspace.
- **Host access:** The tests use synthetic files to check read-only mounts, approved writes to the Mac and approval of replaced files and links between runs. A skill selected for Claude is tested as a read-only share in Ubuntu, not by running Claude. Links inside it resolve in the guest.
- **Workspace settings:** The guest can read but not change the top-level `.sbx` files, even without configuration. A Mac edit can update the next Process’s Git identity and variables without changing the first Process’s defaults.
- **Network and share review:** With two Processes open, canceling or continuing doesn’t grant new access. A confirmed restart can grant a project mount and reverse port to the new run. The suite checks gateway DNS reachability under outbound deny and after an allow rule, without issuing a DNS query.
- **Launcher loss and [recovery](../how-tos/recover-a-workspace.md):** The runner checks that a live peer survives another launcher’s loss and cleanup of its descendants. While the test holds the disk lock, another launch must fail without disturbing the active run. The runner then terminates the last launcher and checks cleanup. If the lost launcher remains recorded, it attempts recovery with confirmation. A fresh run must not see the previous guest file.

### If Workspace cleanup fails

If a Workspace check reports `cleanup not confirmed`, **keep the reported temporary directory intact and private**. Don’t bypass guards or infer ownership from a name or creation time. The harness checks both prepared-disk staging and the test Workspace. Don’t attach or delete disks yourself.

Keep the original helpers, checkout and Python environment. Don’t run `uv` with the temporary `HOME` or use a system-wide `sbx`. From the checkout root, set `test_root` to the reported absolute path. Its `home` holds the test state; `bin` contains the guards, identity records and private guest tools. With the default `uv` environment, inspect the guarded inventory:

```sh
test_root='/absolute/path/to/reported-directory'
env -i HOME="$test_root/home" CFFIXED_USER_HOME="$test_root/home" \
  PATH="$test_root/bin:/usr/bin:/bin" TMPDIR="$test_root" \
  .venv/bin/python -I -B .venv/bin/sbx ls
```

Match the Workspace to `$test_root/workspace` and verify the ID. For [Workspace recovery](../how-tos/recover-a-workspace.md), keep the same guarded invocation and replace only `ls` with the appropriate subcommand and arguments. An empty Workspace list doesn’t confirm preparation VM cleanup. If a guard refuses, staging remains or ownership is uncertain, preserve the directory and seek operator assistance.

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
