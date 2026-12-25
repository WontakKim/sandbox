# Test the checkout

Run the standard checks to verify the CLI, network helper, and builder without launching VMs. Use the optional integration suites only when you need to exercise Apple Container itself.

## Run the standard checks

From the trusted checkout root on an Apple Silicon Mac, use `uv`, Python 3.14, Go 1.26, and Xcode 26 or later with Swift 6.2 or later. The first run may download tools and dependencies. You don't need a Homebrew installation of `sbx`.

These commands match the [pull request workflow](../../.github/workflows/test.yml):

```sh
uv run --locked --python 3.14 python -m unittest discover -s tests -v
go -C src/network test -mod=readonly ./...
go -C src/network vet -mod=readonly ./...
swift test --package-path src/builder --force-resolved-versions -c release
```

Run each command and check its exit status. Expect the Python, Go, and Swift suites to pass and `go vet` to report no diagnostics.

Use `uv run` for the Python suite. Some tests start `sbx` by name, so importing the checkout's Python package alone doesn't guarantee the subprocess runs the same version. The packaging test runs `uv build --offline`. If it reports a missing build dependency, check that the required version is in the `uv` cache.

To try the CLI outside the tests, [install the matching helpers](../how-tos/install.md#install-matching-helpers) and use a separate writable project. Never give a guest write access to the launcher or test checkout.

## Check a local Homebrew build

Use this check only for the [local Homebrew installation](../../README.md#installation). `brew test` can persistently enable Homebrew developer mode, so future updates may track Homebrew's `main` instead of stable releases. If that change is acceptable, run `brew test --HEAD local/sbx/sbx`. Homebrew can reject mismatched dependency versions before the formula test runs.

The formula test checks the installed CLI and helper layout using a simulated image inventory. It doesn't launch a guest.

## Test with disposable VMs

**These suites create and remove real VMs.** Run the Python checks first to prepare the environment. Have Apple Container 1.8.0 running with its default kernel installed. Cache both `ubuntu:24.04` and `ghcr.io/apple/containerization/vminit:0.60.1` before running the suites.

```sh
uv run --offline --frozen python -I -m unittest discover -s tests -p integration_publish.py -v
uv run --offline --frozen python -I -m unittest discover -s tests -p integration_download.py -v
```

- `integration_publish.py` checks guest exit reporting and a binary round trip through a Mac loopback port.
- `integration_download.py` uses local HTTPS fixtures in a VM without networking or host mounts. It checks trust selection, checksum failures, and installation without running an agent.

If a prerequisite check fails, fix the reported prerequisite before retrying. A failure before VM startup doesn't test guest behavior.

## Test the standalone network helper

Ordinary `sbx` launches start the gateway automatically. Use this diagnostic only with a separate, trusted Linux ARM64 test VM, never a managed project disk. The two-argument invocation below **doesn't apply `config.yaml` rules**. The [built-in exclusions](../reference/configuration.md#built-in-exclusions) still apply.

1. [Install the network helpers](../how-tos/install.md#install-matching-helpers). Keep `sbx-network-guest` beside the actual `sbx-network` executable. If `sbx-network` is a symlink, use the directory of its resolved target, not the directory containing the link.
2. Create a test VM with `--network none --dns 192.168.127.1 --cap-add NET_ADMIN`. Use a non-root workload. Guest root can change the network configuration.
3. With the VM running, replace `/absolute/path/to/container` with the Container executable and `ID` with the exact test VM ID. Run `sbx-network /absolute/path/to/container ID` on the Mac.
4. Wait for `READY` before testing guest connections. Leave the helper running until you stop the test VM.

The guest helper sets up TAP as root, then relays frames as UID/GID 65534 over a private `container exec -i` stream. `READY` indicates that the gateway has started, not that a particular destination is reachable.
