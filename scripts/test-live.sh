#!/bin/bash
set -euo pipefail
umask 077

if [[ $(uname -sm) != 'Darwin arm64' ]]; then
    printf 'Live tests require an Apple silicon Mac.\n' >&2
    exit 1
fi

# Keep socket paths short and test projects outside the installation.
root=$(mktemp -d /private/tmp/sbx.XXXXXXXX)
printf 'Live test directory: %s\n' "$root"
bin=$root/bin
trap 'rm -rf "$root"' EXIT
mkdir "$bin" "$root/home"

linux_build() {
    GOOS=linux GOARCH=arm64 CGO_ENABLED=0 go build -mod=readonly -trimpath -o "$1" "$2"
}

linux_build "$root/sbx-guest" ./cmd/guest
make system-image GUEST="$root/sbx-guest" SYSTEM_DIR="$bin/system"
linux_build "$root/workload" ./integration/vm/testdata
linux_build "$root/marker" ./integration/prepare/testdata
linux_build "$bin/probe" ./integration/cli/testdata
CGO_ENABLED=0 go build -mod=readonly -trimpath -o "$bin/sbx" ./cmd/cli
CGO_ENABLED=1 go build -mod=readonly -trimpath -o "$bin/sbx-host" ./cmd/host

sign() {
    codesign -f -s - --entitlements signing/virtualization.entitlements "$1"
    codesign --verify --strict "$1"
}

sign "$bin/sbx-host"
suites=(vm prepare cli builder)
for suite in "${suites[@]}"; do
    CGO_ENABLED=1 go test -mod=readonly -tags=vm_live -c -o "$bin/$suite.test" "./integration/$suite"
    sign "$bin/$suite.test"
done
shasum -a 256 "$root/sbx-guest" "$bin/sbx" "$bin/sbx-host" "$bin/system/"*

# Keep failed runs for diagnosis. A detached Host may still own a disk.
trap 'printf "Live test failed. Retained %s for inspection.\n" "$root" >&2' EXIT
for suite in "${suites[@]}"; do
    env -i HOME="$root/home" TMPDIR="$root" PATH=/usr/bin:/bin:/usr/sbin:/sbin \
        SBX_TEST_SYSTEM="$bin/system" SBX_TEST_WORKLOAD="$root/workload" SBX_TEST_MARKER="$root/marker" \
        "$bin/$suite.test" -test.v -test.timeout=25m 2>"$root/$suite.stderr" | tee "$root/$suite.log"
    if ! grep -q '^--- PASS:' "$root/$suite.log" || grep -q -- '--- SKIP:' "$root/$suite.log"; then
        printf 'Not all tests ran in integration/%s.\n' "$suite" >&2
        exit 1
    fi
done

codesign --verify --strict "$bin/sbx-host"
status=0
holders=$(/usr/sbin/lsof -nP -t "$bin/sbx-host" 2>&1) || status=$?
if [[ $status != 1 || -n $holders ]]; then
    printf 'Could not confirm all private Hosts exited.\n' >&2
    exit 1
fi
printf 'Private Hosts exited.\n'
trap - EXIT
rm -rf "$root"
