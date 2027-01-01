#!/bin/sh
set -eu

# Generators run on the build machine even when cross-compiling the Guest.
unset GOOS GOARCH
version=4.33.5
case "$(uname -sm)" in
    'Darwin arm64') platform=osx-aarch_64; checksum=bb621b25a3dd7a1d0f431196f9249143f3992eb51d47891d5aaf935f5b583096 ;;
    'Linux x86_64') platform=linux-x86_64; checksum=e8d496f7dacade5bf42a11f4fbeb61e9bdfddd494fd292f5f1881ddc169e69cf ;;
    'Linux aarch64') platform=linux-aarch_64; checksum=f5b75fc64531cc68201a955c496ddc1079be73e9d2acf3b39f275ba01545862f ;;
    *) printf 'Unsupported protoc build platform: %s\n' "$(uname -sm)" >&2; exit 1 ;;
esac

tools=proto/.build
mkdir -p "$tools"
if [ ! -f "$tools/protoc" ]; then
    download=$(mktemp -d "$tools/download.XXXXXXXX")
    trap 'rm -rf "$download"' EXIT
    curl -qfsS "https://repo.maven.apache.org/maven2/com/google/protobuf/protoc/$version/protoc-$version-$platform.exe" -o "$download/protoc"
    mv "$download/protoc" "$tools/protoc"
fi
if ! printf '%s  %s\n' "$checksum" "$tools/protoc" | shasum -a 256 -c -; then
    printf 'Invalid protoc checksum. Remove %s/protoc and retry.\n' "$tools" >&2
    exit 1
fi
chmod +x "$tools/protoc"
go build -mod=readonly -o "$tools/" google.golang.org/protobuf/cmd/protoc-gen-go google.golang.org/grpc/cmd/protoc-gen-go-grpc
"$tools/protoc" --plugin="protoc-gen-go=$tools/protoc-gen-go" --plugin="protoc-gen-go-grpc=$tools/protoc-gen-go-grpc" \
    --go_out=paths=source_relative:. --go-grpc_out=paths=source_relative:. proto/*.proto proto/*/*.proto
