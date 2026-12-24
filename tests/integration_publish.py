"""Opt-in Apple VM checks of guest receipts, the port monitor and the TCP relay."""

import errno
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from sbx.runtime.container import Instance, cleanup_disposable
from sbx.session import client
from sbx.session.publish import publish_ports


# Send a greeting before reading and a binary reply only after client EOF.
SERVICE = r'''
use IO::Socket::INET;
alarm 20;
my ($address, $port, $nonce) = @ARGV;
my $server = IO::Socket::INET->new(LocalAddr=>$address, LocalPort=>$port, Listen=>1, ReuseAddr=>1) or die $!;
my $client = $server->accept or die $!;
$client->autoflush(1);
print $client $nonce;
my $request = do { local $/; <$client> };
print $client scalar reverse($request);
'''


class PublishIntegrationTests(unittest.TestCase):
    def connect(self, address):
        deadline = time.monotonic() + 8
        while True:
            try:
                return socket.create_connection(address, timeout=5)
            except ConnectionRefusedError:
                if time.monotonic() >= deadline:
                    self.fail(f"no listener appeared at {address}")
                time.sleep(0.05)

    def wait_for_release(self, address):
        deadline = time.monotonic() + 5
        while True:
            try:
                with socket.socket() as probe:
                    probe.bind(address)
                return
            except OSError as error:
                if error.errno != errno.EADDRINUSE or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def start_vm(self):
        executable = shutil.which("container")
        self.assertIsNotNone(executable, "install Apple Container 1.8.0")
        container = Path(executable).absolute()
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home, workspace = root / "home", root / "workspace"
        home.mkdir()
        workspace.mkdir()
        self.enterContext(patch.dict(os.environ, clear=True, HOME=str(home), CFFIXED_USER_HOME=str(home),
                                     PATH="/usr/bin:/bin", TMPDIR=str(home)))
        self.assertTrue(subprocess.check_output([container, "--version"]).startswith(b"container CLI version 1.8.0 "))
        status = json.loads(subprocess.check_output([container, "system", "status", "--format", "json"]))
        self.assertEqual(status["status"], "running")
        self.assertTrue((Path(status["paths"]["appRoot"]) / "kernels/default.kernel-arm64").exists())
        init = "ghcr.io/apple/containerization/vminit:0.60.1"
        images = subprocess.check_output([container, "image", "inspect", "ubuntu:24.04", init])
        ubuntu, = json.loads(images)  # Container omits its infrastructure images.
        self.assertTrue(any(variant["platform"]["architecture"] == "arm64" for variant in ubuntu["variants"]))
        vm = Instance("sbx-" + uuid4().hex, uuid4().hex, workspace, None)
        self.assertIsNone(vm.inspect(container))
        self.addCleanup(self.remove_vm, container, vm)
        vm.create(container)
        subprocess.run([container, "start", vm.name], stdin=subprocess.DEVNULL, check=True)
        self.assertEqual(vm.inspect(container, for_launch=True), "running")
        return container, vm

    def test_guest_receipt(self):
        container, vm = self.start_vm()
        nonce = uuid4().hex
        command = ["/bin/sh", "-c", "exit 37"]
        instance = {"id": vm.name, "generation": {"identity": {"command": command}}}
        spawn = subprocess.Popen

        # The test runner may have no terminal. Only drop the interactive exec flags.
        def noninteractive(args, **options):
            if args[1:3] == ["exec", "-it"]:
                args = [*args[:2], *args[3:]]
                options["stdin"] = subprocess.DEVNULL
            return spawn(args, **options)

        with patch("subprocess.Popen", noninteractive):
            status = client.run_guest(container, instance, nonce, (None, os.get_blocking(0)), [])
        self.assertEqual(status, 37)
        client.verify_started(container, vm.name, [nonce])
        client.remove_receipt(container, vm.name, nonce)
        client.observe(container, vm.name, '[[ ! -e $1 && ! -L $1 ]]', "cleanup", f"/tmp/result-{nonce}")
        with self.assertRaises(SystemExit):
            client.verify_started(container, vm.name, [nonce])

        # Recovery needs proof of delivery even if the observer never published an exit status.
        pending = uuid4().hex
        client.observe(container, vm.name, '/bin/mkdir -m 700 -- "$1"', "marker", f"/tmp/result-{pending}")
        client.verify_started(container, vm.name, [pending])

    def test_guest_listener_restart_and_binary_half_close(self):
        container, vm = self.start_vm()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            address = probe.getsockname()
        with publish_ports(container, vm.name, [address[1]]):
            for bind in ("127.0.0.1", "0.0.0.0"):
                nonce = uuid4().hex
                command = [container, "exec", "--workdir", "/", "--user", "65534:65534", vm.name,
                           "/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "/usr/bin/perl", "-e", SERVICE,
                           bind, str(address[1]), nonce]
                with subprocess.Popen(command, stdin=subprocess.DEVNULL) as service:
                    try:
                        with self.connect(address) as client, client.makefile("rb") as response:
                            self.assertEqual(response.read(len(nonce)), nonce.encode())
                            data = bytes(range(256)) * 512
                            client.sendall(data)
                            client.shutdown(socket.SHUT_WR)
                            self.assertEqual(response.read(len(data) + 1), data[::-1])
                        self.assertEqual(service.wait(timeout=5), 0)
                    finally:
                        service.kill()
                self.wait_for_release(address)

    def remove_vm(self, container, vm):
        self.assertTrue(cleanup_disposable(container, vm))
        self.assertIsNone(vm.inspect(container))
