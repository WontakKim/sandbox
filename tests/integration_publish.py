"""Opt-in Apple VM checks of guest receipts, the port monitor and the TCP relay."""

import errno
import shlex
import socket
import time
from uuid import uuid4

from integration_network import Terminal, WorkspaceTestCase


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


class PublishIntegrationTests(WorkspaceTestCase):
    def test_guest_receipt(self):
        script = '[[ -t 0 && -t 1 && $PWD == /workspace ]] && test "$(id -u)" -ne 0 && exit 37'
        Terminal(self, "ubuntu", "--", "-c", script).finish(37, timeout=180)
        self.verify(0)
        self.assertFalse(list(self.state.glob("operations/exit-*.json")))


class ListenerIntegrationTests(WorkspaceTestCase):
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

    def test_guest_listener_restart_and_binary_half_close(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            address = probe.getsockname()
        shell = Terminal(self, "-f", address[1]).shell()
        run = self.verify(1)
        for bind in ("127.0.0.1", "0.0.0.0"):
            nonce = uuid4().hex
            command = shlex.join(["/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "/usr/bin/perl", "-e",
                                  SERVICE.replace("\n", " "), bind, str(address[1]), nonce])
            shell.command(f"{command} </dev/null & service=$!")
            with self.connect(address) as client, client.makefile("rb") as response:
                self.assertEqual(response.read(len(nonce)), nonce.encode())
                data = bytes(range(256)) * 512
                client.sendall(data)
                client.shutdown(socket.SHUT_WR)
                self.assertEqual(response.read(len(data) + 1), data[::-1])
            shell.command('wait "$service"')
            self.wait_for_release(address)
            self.assertEqual(self.verify(1), run)
        shell.exit()
        self.verify(0)
