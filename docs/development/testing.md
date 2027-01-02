# Test the checkout

Run the standard Go checks for every change. Use the separate [live runner](#run-the-live-suites) when you need evidence that the signed Host, Guest and CLI work together on a Mac. Neither a cross-build nor the pull request workflow boots a VM.

## Run the standard checks

Start in a trusted checkout with the [Mac build prerequisites](../how-tos/install.md#requirements) and Ruby for the formula syntax check. The first run can download Go modules and the pinned `protoc`. Use a fresh checkout rather than overwriting an installation being used by active Workspaces. Stop on any failure.

The [Test workflow](../../.github/workflows/test.yml) selects Go from `go.mod`. Its `macos-26` job checks for ARM64, runs the root suite, builds the binaries, verifies the Host signature and checks modules and formula syntax. Run the same checks locally:

```sh
test "$(uname -m)" = arm64
umask 022
make test-go build
go vet -mod=readonly ./...
go mod verify
go mod tidy -diff
ruby -c Formula/sbx.rb
```

Expect passing tests, no vet diagnostics or module diff, verified dependencies and `Syntax OK`. `make test-go` regenerates bindings before testing. To bypass Go's test cache, run `make test-go GO_TEST_FLAGS=-count=1`. `make build` doesn't assemble system disks.

On **Linux ARM64** with Go, Make, Git, curl and `shasum`, the `ubuntu-24.04-arm` job builds the Guest and exercises Linux-specific code natively:

```sh
export CGO_ENABLED=0
make guest
go test -mod=readonly ./cmd/guest/... ./proto/... ./scripts/release
go vet -mod=readonly ./cmd/guest/... ./proto/... ./scripts/release
```

Expect `build/sbx-guest`, passing tests and no vet diagnostics. Linux alone doesn't exercise macOS filesystem, trust or virtualization APIs.

## Check a local Homebrew build

Only for the reviewed [local HEAD installation](../how-tos/install.md#build-with-homebrew): `brew test` can persistently enable Homebrew developer mode. If acceptable, run `brew test --HEAD local/sbx/sbx`. The [formula test](../../Formula/sbx.rb) checks the installed layout, version, help and builtin inventory through the CLI with a private home and a project outside the installation. It doesn't boot a VM.

## Run the live suites

**Opt in only on an Apple silicon Mac with virtualization, local signing, APFS temporary space and public download access.** The runner creates real VMs, opens loopback ports, interrupts test processes and exercises forced stops and recovery. Local clients can reach forwarded listeners. Builder tests contact public registries, package servers and agent download sites. Use a regular account on a trusted machine. Don't run other live suites concurrently.

After the standard checks, run from the checkout root:

```sh
make test-live
```

Alternatively, `make test-live SYSTEM_INPUTS=/absolute/path/to/resources` uses the same [staged resources](../how-tos/install.md#run-from-a-checkout) as `make system-image`. **It doesn't make the live tests offline.** No installed CLI, existing system disks or personal agent credentials are required.

The [runner](../../scripts/test-live.sh) builds fresh binaries and system images, signs the Host and `vm_live` test executables and runs four suites in order with a private home:

| Suite | Evidence |
| --- | --- |
| [VM](../../integration/vm) | Boot, runtime, image attachment and recovery on Virtualization.framework. |
| [Preparation](../../integration/prepare) | Preparing and reusing filesystem data in a separate VM. |
| [CLI](../../integration/cli) | Foreground commands, sharing, isolation, loss, stop, recovery, network policy, file and agent grants, trust and revocation. |
| [Builder](../../integration/builder) | Public builtin and workspace builds plus controlled agent download success and failure cases. |

Expect passes without skips, `Private Hosts exited.` and a zero exit status. This doesn't establish agent sign-in, behavior on every VPN or performance under host disk exhaustion. For a manual check, [assemble the system images](../how-tos/install.md#run-from-a-checkout) and [use two terminals](../tutorials/two-terminals.md) in a separate disposable project.

### If a live test fails

Stop before retrying. Setup failures can occur before any suite runs. If the runner reports a retained directory, keep it private and intact, including the suite logs and stderr. A detached Host may still own a disk. Don't delete files or infer ownership from a process name. Check the reported test paths, binaries and [recovery principles](../how-tos/recover-a-workspace.md); your normal `sbx ls` uses a different home. Seek operator help if ownership or shutdown is uncertain.
