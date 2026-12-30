"""Opt-in, offline exercise of the packaged download RUNs in an isolated Apple VM."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from sbx.image.definitions import load_definition
from test_definitions import AGENT_PINS, download_command


# Inert files with the same archive layout as the agent releases. Never run them.
FIXTURES = r'''
set -e
mkdir -p /run/secrets /etc/ssl/certs /fixture/bin /fixture/codex-path
printf public > /etc/ssl/certs/ca-certificates.crt
printf public > /etc/ssl/certs/root
printf fixture > /fixture/claude
cp /fixture/claude /fixture/bin/codex
touch /fixture/codex-path/rg
tar -czf /fixture/codex -C /fixture bin codex-path
mkdir -p /fixture/release/pi
cp /fixture/claude /fixture/release/pi/pi
cp /fixture/claude /fixture/release/pi/package.json
tar -czf /fixture/pi -C /fixture/release pi
sha256sum /fixture/claude /fixture/codex /fixture/pi
'''

# Model the HTTPS peer at the curl boundary. Read the effective trust inputs,
# not the recipe variables. Keep the real checksum and installation commands.
DOWNLOAD = r'''
set -e
agent=$1
issuer=$2
rm -rf /opt/codex /opt/pi /tmp/claude /tmp/codex.tar.gz /tmp/pi.tar.gz /usr/local/bin/"$agent" /run/secrets/sbx-download-ca
if [ "$3" = host-root ]; then printf host-root > /run/secrets/sbx-download-ca; fi
curl() {
    options=$(getopt -u -o fsSLo: -l fail,silent,show-error,location,proto:,cacert:,capath:,output: -- "$@") || return 2
    set -- $options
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
    trust=$(cat "$cert") || return 3
    public=$(cat "$roots/root") || return 3
    printf 'curl %s %s %s %s %s %s\n' "$*" "$protocols" "$fail" "$follow" "$trust" "$public"
    if [ "$issuer" != "$trust" ] && [ "$issuer" != "$public" ]; then
        printf 'untrusted\n'
        return 60
    fi
    cp /fixture/"$agent" "$output" && printf 'downloaded\n'
}
install() { printf 'install\n'; command install "$@"; }
tar() { printf 'install\n'; command tar "$@"; }
set +e
'''


class DownloadIntegrationTests(unittest.TestCase):
    def container(self, *args):
        return subprocess.run([self.executable, *args], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=30)

    def inspect(self):
        result = self.container("inspect", self.name)
        if (result.returncode == 1 and not result.stdout
                and result.stderr == f"Error: container not found: {self.name}\n"):
            return None
        result.check_returncode()
        vm, = json.loads(result.stdout)
        self.assertEqual(vm["id"], self.name)
        self.assertEqual(vm["configuration"]["id"], self.name)
        self.assertEqual(vm["configuration"]["labels"], {"sbx.instance": self.nonce})
        return vm

    def remove_vm(self):
        if self.inspect() is not None:
            self.container("delete", "--force", self.name).check_returncode()
            self.assertIsNone(self.inspect())

    def guest(self, script, *args, user="0:0"):
        return self.container("exec", "--user", user, self.name, "/usr/bin/env", "-i", "PATH=/usr/bin:/bin",
                              "/bin/sh", "-c", script, "download", *args)

    def setUp(self):
        self.executable = shutil.which("container")
        self.assertIsNotNone(self.executable, "install Apple Container 1.8.0")
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, clear=True, HOME=home, CFFIXED_USER_HOME=home,
                                     PATH="/usr/bin:/bin", TMPDIR=home))
        self.assertTrue(self.container("--version").stdout.startswith("container CLI version 1.8.0 "))
        status = json.loads(self.container("system", "status", "--format", "json").stdout)
        self.assertEqual(status["status"], "running")
        self.assertTrue((Path(status["paths"]["appRoot"]) / "kernels/default.kernel-arm64").is_file())
        init = "ghcr.io/apple/containerization/vminit:0.60.1"
        images = self.container("image", "inspect", "ubuntu:24.04", init)
        images.check_returncode()
        ubuntu, = json.loads(images.stdout)  # Container omits its infrastructure images.
        self.assertTrue(any(v["platform"]["architecture"] == "arm64" for v in ubuntu["variants"]))
        self.name, self.nonce = "sbx-" + uuid4().hex, uuid4().hex
        self.assertIsNone(self.inspect())
        self.addCleanup(self.remove_vm)
        self.container("create", "--name", self.name, "--label", f"sbx.instance={self.nonce}", "--network", "none",
                       "--platform", "linux/arm64", "--init-image", init, "--entrypoint", "/usr/bin/sleep",
                       "ubuntu:24.04", "180").check_returncode()
        config = self.inspect()["configuration"]
        self.assertEqual(config["networks"], [])
        self.assertEqual(config["mounts"], [])
        self.assertFalse(config["ssh"])
        self.container("start", self.name).check_returncode()
        self.assertEqual(self.inspect()["status"]["networks"], [])

    def test_agent_downloads(self):
        fixtures = self.guest(FIXTURES)
        self.assertEqual(fixtures.returncode, 0, fixtures.stderr)
        hashes = {Path(path).name: digest for digest, path in map(str.split, fixtures.stdout.splitlines())}
        cases = (
            ("public", "public", "success"),
            ("host-root", "host-root", "success"),
            ("host-root", "public", "success"),
            ("public", "host-root", "untrusted"),
            ("public", "public", "corrupt"),
            ("host-root", "host-root", "corrupt"),
        )
        for agent, (url, pin) in AGENT_PINS.items():
            command = download_command(load_definition(agent).recipe)
            for secret, issuer, outcome in cases:
                with self.subTest(agent=agent, secret=secret, issuer=issuer, outcome=outcome):
                    # Use the original release digest to reject the same benign download.
                    run = command if outcome == "corrupt" else command.replace(pin, hashes[agent])
                    result = self.guest(DOWNLOAD + run, agent, issuer, secret)
                    lines = result.stdout.splitlines()
                    self.assertEqual([line for line in lines if line.startswith("curl ")],
                                     [f"curl {url} =https --fail --location {secret} public"], result.stderr)
                    self.assertIn("untrusted" if outcome == "untrusted" else "downloaded", lines)
                    target = f"/usr/local/bin/{agent}"
                    if outcome == "success":
                        self.assertEqual(result.returncode, 0, result.stderr)
                        installed = self.guest('test "$(id -u)" -ne 0 && test -x "$1" && cat "$1"',
                                               target, user="65534:65534")
                        self.assertEqual(installed.returncode, 0, installed.stderr)
                        self.assertEqual(installed.stdout, "fixture")
                        if agent == "pi":
                            assets = self.guest('cat "$(dirname "$(readlink -f "$1")")/package.json"',
                                                target, user="65534:65534")
                            self.assertEqual(assets.returncode, 0, assets.stderr)
                            self.assertEqual(assets.stdout, "fixture")
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertNotIn("install", lines)
                        self.assertEqual(self.guest('test ! -e "$1"', target).returncode, 0)
