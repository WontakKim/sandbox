#!/bin/bash
set -euo pipefail

if [[ $# != 1 && $# != 3 || $1 != /* ]]; then
  printf 'usage: bash build.sh ABSOLUTE_DESTINATION [CONTAINERD_ARCHIVE RUNC_BINARY]\n' >&2
  exit 2
fi
destination=$1
stage=$(mktemp -d "${TMPDIR:-/tmp}/sbx-guest.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
mkdir "$stage/archive" "$stage/binary" "$stage/tools"

if [[ $# == 3 ]]; then
  archive=$2
  runtime=$3
else
  archive=$stage/archive/containerd.tar.gz
  runtime=$stage/binary/runc.arm64
  curl -qfsSL --proto '=https' --max-time 300 --output "$archive" \
    https://github.com/containerd/containerd/releases/download/v2.2.10/containerd-static-2.2.10-linux-arm64.tar.gz
  curl -qfsSL --proto '=https' --max-time 120 --output "$runtime" \
    https://github.com/opencontainers/runc/releases/download/v1.6.1/runc.arm64
fi
printf '%s  %s\n' \
  6070f675c85cc24434d8e27979e6dba28650a5ebe3173573cf45256477496986 "$archive" \
  ee5749fa3e7478e8579c4c74db8d83f1a3636ce89f9527a83b573b468ab6eca5 "$runtime" | shasum -a 256 -c -
tar -xzf "$archive" -C "$stage/tools" bin/containerd bin/containerd-shim-runc-v2
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go -C "$(dirname "$0")" build \
  -mod=readonly -trimpath -buildvcs=false -o "$stage/sbx-guest" .
mkdir -p "$destination"
install -m 0755 "$stage/sbx-guest" "$stage/tools/bin/containerd" "$stage/tools/bin/containerd-shim-runc-v2" "$destination/"
install -m 0755 "$runtime" "$destination/runc"
