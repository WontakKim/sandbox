# Only the disposable Builder runs this driver. Never execute the payloads.
set -eu
test "$0" = /download.sh
test "$(uname -s)" = Linux
exec 3>/download.trace
rm /usr/bin/curl
mkdir -p /run/secrets /fixture/bin /fixture/codex-path /fixture/package/pi
cd /fixture
printf public > /etc/ssl/certs/ca-certificates.crt
printf public > /etc/ssl/certs/root
printf claude > claude
printf codex > bin/codex
touch codex-path/rg
printf pi > package/pi/pi
printf '{}' > package/pi/package.json
tar --mtime=@0 -czf codex bin codex-path
tar --mtime=@0 -czf pi -C package pi

# Model the peer against curl's effective trust inputs, not the recipe's variables.
curl() (
    set -efu
    options=$(getopt -u -o fsSLo: -l fail,silent,show-error,location,proto:,cacert:,capath:,output: -- "$@") || exit 2
    set -- $options
    fail= follow= protocols= cert= roots= output=
    while [ "$1" != -- ]; do
        case "$1" in
            -f|--fail) fail=--fail ;;
            -L|--location) follow=--location ;;
            --proto) protocols=$2; shift ;;
            --cacert) cert=$2; shift ;;
            --capath) roots=$2; shift ;;
            -o|--output) output=$2; shift ;;
        esac
        shift
    done
    shift
    trust=$(cat "$cert") || exit 3
    public=$(cat "$roots/root") || exit 3
    printf ' curl %s %s %s %s %s %s' "$*" "$protocols" "$fail" "$follow" "$trust" "$public" >&3
    if [ "$issuer" != "$trust" ] && [ "$issuer" != "$public" ]; then
        printf ' untrusted' >&3
        exit 60
    fi
    if [ "$scenario" = http-error ] && [ -n "$fail" ]; then
        printf ' http-error' >&3
        exit 22
    fi
    cp "/fixture/$agent" "$output" && printf ' downloaded' >&3
)

sha256sum() {
    if command sha256sum "$@"; then
        printf ' verified' >&3
    else
        status=$?
        printf ' mismatch' >&3
        return "$status"
    fi
}

# Only the first attempt matters, even for a multi-file installation.
trace_install() {
    if [ ! -e /fixture/attempted ]; then
        printf ' install' >&3
        : > /fixture/attempted
    fi
    command "$@"
}

install() { trace_install install "$@"; }
tar() { trace_install tar "$@"; }

prepare() {
    agent=$1
    target=/usr/local/bin/$agent
    digest=$(command sha256sum "$agent")
    sed "s/$2/${digest%% *}/g" release > matched
}

observe() {
    bundle=$1 issuer=$2 scenario=$3
    rm -rf /opt/codex /opt/pi
    rm -f /tmp/claude /tmp/codex.tar.gz /tmp/pi.tar.gz "$target" /run/secrets/sbx-download-ca /fixture/attempted
    if [ "$bundle" = custom ]; then printf custom > /run/secrets/sbx-download-ca; fi
    # The same well-formed payload must fail against the unmodified release pin.
    body=matched
    if [ "$scenario" = corrupt ]; then body=release; fi
    printf '%s/%s/%s/%s' "$agent" "$bundle" "$issuer" "$scenario" >&3
    if (cd / && set +eu && . "/fixture/$body") >/dev/null 2>&1; then
        printf ' success' >&3
    else
        printf ' failure' >&3
    fi
    if [ -e "$target" ] || [ -L "$target" ]; then
        setpriv --reuid=sandbox --regid=sandbox --init-groups /bin/sh -ec '
            test "$(id -u)" -ne 0
            test -x "$1"
            printf %s "$2" | cmp -s - "$1"
            printf " executable"
            if [ "$2" = pi ]; then
                printf "{}" | cmp -s - "$(dirname "$(readlink -f "$1")")/package.json"
                printf " package.json"
            fi
        ' check "$target" "$agent" >&3 || printf ' inaccessible' >&3
    fi
    printf '\n' >&3
}
