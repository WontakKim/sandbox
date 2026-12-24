import asyncio
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from pathlib import Path
import socket
import struct
import subprocess
import threading

from ..diagnostics import write_diagnostic


# Linux prints each 32-bit address word in native byte order. Only guest
# loopback and wildcard LISTEN sockets can be reached via guest localhost.
WATCH = r'''
shift;
$| = 1;
while (sysread(STDIN, my $query, 1)) {
    my %live;
    for my $file (qw(/proc/net/tcp6 /proc/net/tcp)) {
        next unless -e $file;
        open my $table, '<', $file or die;
        while (<$table>) {
            next unless /^\s*\d+: (\w+):(\w{4}) \S+ 0A /;
            my ($address, $port) = ($1, hex($2));
            $live{$port} = 4 if $address =~ /^(00000000|0100007F)$/;
            $live{$port} = 6 if $address =~ /^0{24}(00000000|01000000)$/;
        }
    }
    print map({ $live{$_} || 0 } @ARGV), "\n";
}
'''


# Keep at most one block per direction. A slow reader must not block the
# other direction or strand a second guest process after the exec ends.
RELAY = r'''
use Socket;
use IO::Handle;
use IO::Select;
my (undef, $family, $port) = @ARGV;
alarm 5;
my $ipv4 = $family == 4;
socket(my $server, $ipv4 ? AF_INET : AF_INET6, SOCK_STREAM, 0) or die;
connect($server, $ipv4 ? pack_sockaddr_in($port, inet_aton('127.0.0.1'))
                       : Socket::pack_sockaddr_in6($port, Socket::inet_pton(AF_INET6, '::1'))) or die;
syswrite(STDOUT, "OK\n") == 3 or die;
alarm 0;
my @source = (\*STDIN, $server);
my @target = ($server, \*STDOUT);
$_->blocking(0) for @target;
my $read = IO::Select->new(@source);
my $write = IO::Select->new();
my @data;
my $remaining = 0;
# A blocked write can mask exec EOF. Bound stalls, not idle connections.
while (my ($readable, $writable) = IO::Select->select($read, $write, undef, $write->count ? 2 : undef)) {
    for my $input (@$readable) {
        my $i = $input == $server ? 1 : 0;
        if (!$i && !$remaining) {
            my $header = '';
            while (length($header) < 2) {
                sysread(STDIN, $header, 2 - length($header), length($header)) or exit;
            }
            $remaining = unpack('n', $header);
            if (!$remaining) {
                shutdown($server, 1);
                alarm 10;
                next;
            }
        }
        my $size = sysread($input, $data[$i], $i ? 16384 : $remaining) or exit;
        $remaining -= $size unless $i;
        $read->remove($input);
        $write->add($target[$i]);
    }
    for my $output (@$writable) {
        my $i = $output == $server ? 0 : 1;
        my $size = syswrite($output, $data[$i]) or exit;
        substr($data[$i], 0, $size, '');
        next if length $data[$i];
        $write->remove($output);
        $read->add($source[$i]);
    }
}
'''


@asynccontextmanager
async def guest_stream(container: Path, name: str, script: str, *args: str):
    command = [container, "exec", "-i", "--workdir", "/", "--user", "65534:65534", name,
               "/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "/usr/bin/setpriv", "--no-new-privs", "--",
               "/usr/bin/perl", "-e", script, *args]
    host, guest = socket.socketpair()
    with host, guest, subprocess.Popen(command, stdin=guest, stdout=guest, stderr=subprocess.DEVNULL,
                                       start_new_session=True) as client:
        guest.close()
        try:
            reader, writer = await asyncio.open_connection(sock=host)
            try:
                yield reader, writer
            finally:
                writer.transport.abort()
        finally:
            client.kill()


async def copy(source: asyncio.StreamReader, target: asyncio.StreamWriter, *, upload: bool = False) -> None:
    try:
        while True:
            data = await source.read(32768)
            # A zero-length upload frame half-closes TCP. Exec EOF instead
            # ends the relay even if the guest service still holds its socket.
            if upload:
                target.write(len(data).to_bytes(2, "big"))
            target.write(data)
            await target.drain()
            if not data:
                return
    except OSError:
        target.transport.abort()


async def relay(container: Path, name: str, family: str, port: int, clients: set, reader, writer) -> None:
    task = asyncio.current_task()
    clients.add(task)
    try:
        async with guest_stream(container, name, RELAY, "relay", family, str(port)) as (incoming, outgoing):
            async with asyncio.timeout(5):
                if await incoming.readexactly(3) != b"OK\n":
                    raise OSError("invalid guest relay response")
            async with asyncio.TaskGroup() as streams:
                upload = streams.create_task(copy(reader, outgoing, upload=True))
                await copy(incoming, writer)
                upload.cancel()
            writer.close()
            await writer.wait_closed()
    except (OSError, asyncio.IncompleteReadError):
        write_diagnostic(f"sbx: cannot relay 127.0.0.1:{port}", is_warning=True)
    finally:
        clients.remove(task)
        # An interrupted connection must not keep the port reserved in TIME_WAIT.
        if not writer.is_closing():
            writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        writer.transport.abort()


async def read_report(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, count: int) -> str:
    # One family byte per requested port, never a guest-supplied port number.
    # Allow one extra byte in the read to detect trailing output already buffered.
    async with asyncio.timeout(3):
        writer.write(b"?")
        await writer.drain()
        reply = bytearray()
        while len(reply) < count + 1:
            chunk = await reader.read(count + 2 - len(reply))
            if not chunk:
                raise OSError("guest monitor stopped")
            reply.extend(chunk)
    if len(reply) != count + 1 or not reply.endswith(b"\n") or reply[:-1].strip(b"046"):
        raise OSError("invalid guest listener report")
    return reply[:-1].decode()


async def serve(container: Path, name: str, ports: list[int]) -> None:
    listeners = {}
    warned = set()
    try:
        async with guest_stream(container, name, WATCH, "watch", *map(str, ports)) as (reader, writer):
            while True:
                reply = await read_report(reader, writer, len(ports))
                for port, state in zip(ports, reply):
                    if port in listeners:
                        family, server, clients = listeners[port]
                        if family == state:
                            continue
                        server.close()
                        for task in clients:
                            task.cancel()
                        del listeners[port]
                    if state != "0":
                        clients = set()
                        try:
                            # On macOS SO_REUSEADDR could shadow an existing wildcard listener.
                            server = await asyncio.start_server(
                                partial(relay, container, name, state, port, clients), "127.0.0.1", port, reuse_address=False,
                            )
                            listeners[port] = state, server, clients
                        except OSError as error:
                            if port not in warned:
                                write_diagnostic(f"sbx: cannot publish 127.0.0.1:{port}: {error}",
                                                 is_warning=True, start_new_line=True)
                                warned.add(port)
                await asyncio.sleep(0.5)
    finally:
        for _, server, _ in listeners.values():
            server.close()


@contextmanager
def publish_ports(
    container: Path, name: str, ports: list[int], *, on_monitoring: Callable[[list[int]], None] | None = None,
):
    if not ports:
        yield
        return
    ports = list(dict.fromkeys(ports))
    stopped = Future()

    async def watch() -> None:
        # asyncio.run cancels and drains every relay when either side leaves.
        monitor = asyncio.create_task(serve(container, name, ports))
        await asyncio.wait((monitor, asyncio.wrap_future(stopped)), return_when=asyncio.FIRST_COMPLETED)
        if monitor.done():
            monitor.result()

    def run() -> None:
        try:
            asyncio.run(watch())
        except OSError:
            write_diagnostic(f"sbx: cannot publish ports for {name}", is_warning=True, start_new_line=True)

    worker = threading.Thread(target=run)
    try:
        try:
            worker.start()
        finally:
            if on_monitoring:
                on_monitoring(ports if worker.is_alive() else [])
        yield
    finally:
        stopped.set_result(None)
        if worker.ident is not None:
            worker.join()
