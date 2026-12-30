from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from enum import Enum, auto
import fcntl
import hmac
import os
from pathlib import Path
import re
import secrets
import select
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

from ..state import check_private_file, get_entry_info, get_private_root, open_state_root, state_directory, state_lock


@dataclass(frozen=True)
class Scope:
    vm_id: str
    generation: str

    def __post_init__(self) -> None:
        if (not re.fullmatch(r"sbx-p-[0-9a-f]{32}", self.vm_id)
                or not re.fullmatch(r"sbx-r-[0-9a-f]{32}", self.generation)):
            raise ValueError("invalid VM identity or generation")


class Ownership(Enum):
    LIVE = auto()
    LOST = auto()
    UNKNOWN = auto()


def _name(process_id: str) -> str:
    if not isinstance(process_id, str) or not re.fullmatch(r"[0-9a-f]{32}", process_id):
        raise ValueError("invalid process ID")
    return f"owner-{process_id}.lease"


def _binding(scope: Scope, process_id: str) -> bytes:
    return f"{scope.vm_id}/{scope.generation}/{process_id}/".encode()


def _proof(fd: int, token: bytes, terminal: bytes) -> dict:
    info = os.fstat(fd)
    return {"device": info.st_dev, "inode": info.st_ino, "token": token.decode(), "terminal": terminal.decode()}


def _terminal_id(fd: int) -> bytes:
    return _terminal_identity(os.fstat(fd))


def _terminal_identity(info: os.stat_result) -> bytes:
    return f"{info.st_dev}:{info.st_ino}:{info.st_rdev}".encode()


def terminal_name(identity: str) -> str | None:
    if not identity:
        return None
    for directory in ("/dev", "/dev/pts"):
        try:
            with os.scandir(directory) as devices:
                for device in devices:
                    if directory == "/dev" and not device.name.startswith("tty"):
                        continue
                    if directory == "/dev/pts" and not device.name.isdecimal():
                        continue
                    try:
                        info = device.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISCHR(info.st_mode) and _terminal_identity(info).decode() == identity:
                        return device.name
        except OSError:
            continue
    return "?"


@contextmanager
def _lease(state: int, scope: Scope, process_id: str, terminal: int | None = None) -> Iterator[dict]:
    if terminal is not None and (not os.isatty(terminal) or Path(os.ttyname(terminal)).name == "ptmx"):
        raise OSError("expected a host terminal slave")
    identity = _terminal_id(terminal) if terminal is not None else b""
    name = _name(process_id)
    with state_directory(state, "operations", create=True) as operations:
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=operations)
        with os.fdopen(fd, "wb") as lease, ExitStack() as rollback:
            @rollback.callback
            def remove_unpublished() -> None:
                if os.path.samestat(os.fstat(fd), os.lstat(name, dir_fd=operations)):
                    os.unlink(name, dir_fd=operations)

            check_private_file(fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            token = secrets.token_hex(32).encode()
            lease.write(_binding(scope, process_id) + token + identity)
            lease.flush()
            os.fsync(fd)
            os.fsync(operations)
            proof = _proof(fd, token, identity)
            rollback.pop_all()
            yield proof


@contextmanager
def _open(operations: int, scope: Scope, process_id: str) -> Iterator[tuple[int, dict]]:
    fd = os.open(_name(process_id), os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=operations)
    with os.fdopen(fd, "rb") as lease:
        check_private_file(fd)
        prefix = _binding(scope, process_id)
        if lease.read(len(prefix)) != prefix:
            raise OSError("foreground lease belongs to another process or VM")
        token = lease.read(64)
        terminal = lease.read(64)
        # Python 3.11 can report a negative st_dev for a Darwin PTY slave.
        if (not re.fullmatch(rb"[0-9a-f]{64}", token)
                or not re.fullmatch(rb"((?:\d{1,20}|-[1-9]\d{0,18}):\d{1,20}:\d{1,20})?", terminal)):
            raise OSError("invalid foreground lease")
        yield fd, _proof(fd, token, terminal)


def _is_held(fd: int) -> bool:
    # Probes share the lock so they cannot mistake each other for its exclusive owner.
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    return False


def check_lease(state: int, scope: Scope, process_id: str, proof: dict) -> Ownership:
    """Check only the CLI lease. A held lease does not rule out terminal loss or guest exit."""
    try:
        with state_directory(state, "operations") as operations, _open(operations, scope, process_id) as (fd, current):
            if current != proof:
                return Ownership.UNKNOWN
            return Ownership.LIVE if _is_held(fd) else Ownership.LOST
    except (OSError, ValueError):
        return Ownership.UNKNOWN


def discard(state: int, scope: Scope, process_id: str, proof: dict) -> None:
    """Remove a verified process lease under the caller's stable lock after cleanup."""
    with state_directory(state, "operations") as operations, _open(operations, scope, process_id) as (_, current):
        if current != proof:
            raise OSError("foreground lease changed")
        os.unlink(_name(process_id), dir_fd=operations)
        os.fsync(operations)


def _connect(client: socket.socket, scope: Scope) -> None:
    endpoint = get_private_root() / "state/operations" / f"{scope.generation}.sock"
    with open_state_root() as state, state_directory(state, "operations") as operations:
        info = os.stat(endpoint.name, dir_fd=operations, follow_symlinks=False)
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
            raise OSError("expected a private foreground socket")
    # Darwin's sockaddr_un has 104 bytes including NUL. Do not change a multithreaded CLI's cwd.
    if len(os.fsencode(endpoint)) < 104:
        client.connect(str(endpoint))
        return
    root = tempfile.gettempdir()
    with tempfile.TemporaryDirectory(dir=root if len(os.fsencode(root)) < 85 else "/tmp") as directory:
        alias = Path(directory) / "s"
        alias.symlink_to(endpoint)
        client.connect(str(alias))


def _running(state: int, name: str) -> bool:
    try:
        with state_directory(state, "locks") as locks:
            fd = os.open(f"{name}.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=locks)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb"):
        check_private_file(fd)
        return _is_held(fd)


def _has_endpoint(state: int, generation: str) -> bool:
    try:
        with state_directory(state, "operations") as operations:
            return get_entry_info(f"{generation}.sock", dir_fd=operations) is not None
    except FileNotFoundError:
        return False


def check_retired(state: int, scope: Scope, *, wait: bool = False) -> None:
    deadline = time.monotonic() + 5 if wait else None
    generation = scope.generation
    while (_running(state, f"watch-{generation}") or _running(state, f"reap-{generation}")
           or _has_endpoint(state, generation)):
        if deadline is None or time.monotonic() >= deadline:
            raise SystemExit(f"sbx: monitor cleanup incomplete for {scope.vm_id}; retry sbx stop {scope.vm_id}")
        time.sleep(0.02)


def _spawn(entrypoint: Path, scope: Scope, role: str, path: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-I", "-B", entrypoint, role, scope.vm_id, scope.generation],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={"HOME": str(Path.home()), "PATH": path}, cwd="/", start_new_session=True,
    )


@contextmanager
def foreground(
    state: int, scope: Scope, process_id: str, *, entrypoint: Path,
    terminal: int | None = None, executables: tuple[Path, ...] = (),
) -> Iterator[dict]:
    """Arm before admission under the workspace lock. Use trusted, installed helper paths only.

    Save the private proof with the process ID before releasing the lock or opening the guest gate.
    Keep this context in the CLI through foreground I/O. Exiting releases but does not delete the lease.
    """
    if not entrypoint.is_absolute() or any(
        not tool.is_absolute() or os.pathsep in str(tool.parent) for tool in executables
    ):
        raise ValueError("expected absolute foreground helper paths without search path separators")
    with _lease(state, scope, process_id, terminal) as proof, ExitStack() as rollback, ExitStack() as resources:
        rollback.callback(discard, state, scope, process_id, proof)
        watcher = None
        if not _running(state, f"watch-{scope.generation}"):
            if _running(state, f"reap-{scope.generation}"):
                raise OSError("cannot verify foreground watcher")
            path = os.pathsep.join([*(str(tool.parent) for tool in executables), "/usr/bin", "/bin"])
            watcher = _spawn(entrypoint, scope, "watch", path)
            threading.Thread(target=watcher.wait, daemon=True).start()
        deadline = time.monotonic() + 5
        while True:
            try:
                client = resources.enter_context(_register(scope, process_id, proof, terminal))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                if (watcher and watcher.poll() is not None) or time.monotonic() >= deadline:
                    raise OSError("cannot start foreground monitor") from None
                time.sleep(0.02)
        if not all(_running(state, f"{role}-{scope.generation}") for role in ("watch", "reap")):
            raise OSError("cannot verify foreground supervision")
        if terminal is not None:
            monitor = os.dup(terminal)
            resources.callback(os.close, monitor)
            directory = os.dup(state)
            resources.callback(os.close, directory)
            stopped = threading.Event()
            worker = threading.Thread(target=_restore_monitor, daemon=True, args=(
                stopped, client, directory, scope, process_id, proof, monitor,
            ))
            worker.start()
            resources.callback(worker.join)
            resources.callback(stopped.set)
        else:
            client.close()
        rollback.pop_all()
        yield proof


def _restore_monitor(
    stopped: threading.Event, client: socket.socket, state: int, scope: Scope, process_id: str, proof: dict, terminal: int,
) -> None:
    # Monitor EOF prompts fresh authentication, never a lease release or an I/O restart.
    while True:
        with client:
            poll = select.poll()
            poll.register(client, select.POLLIN | select.POLLHUP)
            while not poll.poll(100):
                if stopped.is_set():
                    return
        while not stopped.wait(0.1):
            if check_lease(state, scope, process_id, proof) is not Ownership.LIVE:
                return
            try:
                client = _register(scope, process_id, proof, terminal)
                break
            except OSError:
                continue
        else:
            return


def _receive(peer: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        part = peer.recv(size - len(data))
        if not part:
            raise OSError("incomplete foreground registration")
        data.extend(part)
    return bytes(data)


def _signature(proof: dict, role: bytes, challenge: bytes) -> bytes:
    return hmac.digest(proof["token"].encode(), role + challenge, "sha256")


def _register(scope: Scope, process_id: str, proof: dict, terminal: int | None) -> socket.socket:
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(2)
        _connect(client, scope)
        nonce = secrets.token_bytes(32)
        client.sendall(process_id.encode() + nonce)
        challenge = _binding(scope, process_id) + nonce + _receive(client, 32)
        if not hmac.compare_digest(_receive(client, 32), _signature(proof, b"reaper", challenge)):
            raise OSError("cannot authenticate foreground monitor")
        client.sendall(_signature(proof, b"owner", challenge))
        if terminal is not None:
            socket.send_fds(client, [b"T"], [terminal])
        if _receive(client, 1) != b"Y":
            raise OSError("foreground monitor refused registration")
        return client.dup()


class _Terminals:
    def __init__(self, scope: Scope):
        self.scope = scope
        self.lock = threading.Lock()
        self.monitors = {}

    def register(self, peer: socket.socket, process_id: str, proof: dict) -> None:
        data, fds, flags, _ = socket.recv_fds(peer, 1, 1)
        try:
            if data != b"T" or flags & socket.MSG_CTRUNC or len(fds) != 1:
                raise OSError("expected a single terminal descriptor")
            fd = fds[0]
            os.set_inheritable(fd, False)
            if _terminal_id(fd).decode() != proof["terminal"]:
                raise OSError("terminal changed during registration")
            with self.lock:
                if process_id in self.monitors:
                    raise OSError("terminal already registered")
                self.monitors[process_id] = (proof, peer.dup(), fds.pop())
        finally:
            for fd in fds:
                os.close(fd)

    def release_retired(self, operations: int) -> None:
        with self.lock:
            for process_id in list(self.monitors):
                if get_entry_info(_name(process_id), dir_fd=operations) is None:
                    _, peer, fd = self.monitors.pop(process_id)
                    peer.close()
                    os.close(fd)

    def observe(self, state: int, process_id: str, proof: dict) -> Ownership:
        owner = check_lease(state, self.scope, process_id, proof)
        if owner is not Ownership.LIVE or not proof["terminal"]:
            return owner
        with self.lock:
            current, _, fd = self.monitors.get(process_id, (None, None, None))
            if current != proof:
                return Ownership.UNKNOWN
            poll = select.poll()
            poll.register(fd, select.POLLHUP)
            events = poll.poll(0)
            if not events:
                return Ownership.LIVE
            return Ownership.LOST if events[0][1] & select.POLLHUP else Ownership.UNKNOWN


def _listen(server: socket.socket, operations: int, scope: Scope, terminals: _Terminals) -> None:
    while True:
        peer, _ = server.accept()
        with peer:
            peer.settimeout(1)
            try:
                process_id = _receive(peer, 32).decode("ascii")
                nonce = secrets.token_bytes(32)
                challenge = _binding(scope, process_id) + _receive(peer, 32) + nonce
                with _open(operations, scope, process_id) as (fd, proof):
                    peer.sendall(nonce + _signature(proof, b"reaper", challenge))
                    if not hmac.compare_digest(_receive(peer, 32), _signature(proof, b"owner", challenge)):
                        continue
                    if _is_held(fd):
                        if proof["terminal"]:
                            terminals.register(peer, process_id, proof)
                        peer.sendall(b"Y")
            except (OSError, ValueError):
                # A refused or interrupted registration never changes another owner's lease.
                continue


Observe = Callable[[int, str, dict], Ownership]


def serve(reconcile: Callable[[Scope, Observe], bool]) -> None:
    """Run the private watcher or Reaper from the trusted isolated helper.

    Each reconciliation takes the workspace lock, validates the generation and polls guest exit
    independently of I/O. Observe each durable process under that lock. LOST includes PTY hangup;
    UNKNOWN is never permission to retire or reuse resources. Return False once finished or stale.
    A replacement starts with the same scope, not a replay of an interrupted operation.
    """
    role, vm, generation = sys.argv[1:]
    scope = Scope(vm, generation)
    if role == "watch":
        with state_lock(f"watch-{generation}", wait=False):
            # Wait for our exact child, not a saved PID. Bound crash recovery, not foreground duration.
            for _ in range(4):
                child = _spawn(Path(sys.argv[0]), scope, "reap", os.environ["PATH"])
                if child.wait() == 0:
                    return
            raise SystemExit(1)
    if role != "reap":
        raise SystemExit("expected a private foreground monitor invocation")
    with (state_lock(f"reap-{generation}", wait=False) as state,
          state_directory(state, "operations", create=True) as directory, socket.socket(socket.AF_UNIX) as server):
        endpoint = f"{generation}.sock"
        previous = get_entry_info(endpoint, dir_fd=directory)
        if previous and stat.S_ISSOCK(previous.st_mode) and previous.st_uid == os.geteuid():
            os.unlink(endpoint, dir_fd=directory)
        os.fchdir(directory)
        try:
            server.bind(endpoint)
        finally:
            os.chdir("/")
        bound = os.lstat(endpoint, dir_fd=directory)
        server.listen()
        terminals = _Terminals(scope)
        threading.Thread(target=_listen, args=(server, directory, scope, terminals), daemon=True).start()

        try:
            while reconcile(scope, terminals.observe):
                terminals.release_retired(directory)
                time.sleep(0.2)
        finally:
            if os.path.samestat(bound, os.lstat(endpoint, dir_fd=directory)):
                os.unlink(endpoint, dir_fd=directory)
