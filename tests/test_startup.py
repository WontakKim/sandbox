from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tty
import unittest
from unittest.mock import patch

from sbx.state import state_lock
from workspace_runtime import install_guest_tools
from test_sbx import install_launch_helpers


CONTAINER = """
import json
import os
from pathlib import Path
import signal
import sys

if sys.argv[1:] == ["host-cas"] and Path(sys.argv[0]).name == "sbx-builder":
    sys.exit(0)
root = Path(__file__).parent
(root / "called").touch()
kernel = root / "kernels/default.kernel-arm64"
is_system = sys.argv[1] == "system"
action = sys.argv[2] if is_system else sys.argv[1]
if is_system or sys.argv[1:3] == ["exec", "-it"]:
    if not is_system and (root / "early-eof").is_fifo():
        # Only the attach process owns this writer. The kernel closes it on exit.
        lifetime = os.open(root / "early-eof", os.O_WRONLY | os.O_NONBLOCK)
    print(action, file=sys.stderr, flush=True)
    sys.stdin.readline()
if not is_system:
    sys.path.insert(0, tests)
    from workspace_runtime import Container
    name = Path(sys.argv[0]).name
    if sys.argv[1:4] == ["exec", "-it", "--user"]:
        if os.isatty(0):
            import secrets
            child = secrets.token_hex(16)
            for line in sys.stdin:
                if line.strip() == "exit":
                    break
                print("attach", os.getppid(), child, line.strip(), flush=True)
        if not (root / "early-eof").exists():
            (Path.home() / sys.argv[-1]).write_text(str(37 if (root / "nonzero").exists() else 0))
        if (root / "hold-stream").exists():
            import time
            time.sleep(30)
        sys.exit(9)
    runtime = Container()
    if action in ("workspace-prepare", "workspace-release"):
        def permit():
            print("ready", flush=True)
            if sys.stdin.buffer.read() != b"invoke\\n":
                sys.exit(1)

        sys.stdout.buffer.write(runtime.exchange(sys.argv, sys.stdin.buffer.readline(), permit))
        sys.exit(0)
    upload = name == "sbx-runtime" or sys.argv[1:3] == ["exec", "-i"]
    options = {"input": sys.stdin.buffer.read()} if upload else {"cwd": Path.cwd()}
    running = root / "running"
    if action == "workspace-invoke" and running.is_dir():
        def observe(operation, reply):
            if operation != "status" or reply["state"] != "running":
                return reply
            parent = os.getppid()
            if 1 < parent == os.getsid(0) == os.getpgrp():
                # The synchronous helper pins its Reaper's process group against PID reuse.
                (running / f"reaper-{parent}").touch()
                interrupt = root / f"interrupt-reaper-{parent}"
                if interrupt.exists() and os.getppid() == parent:
                    os.kill(parent, signal.SIGKILL)
                    interrupt.unlink()
            else:
                (running / "cli").touch()
            return reply
        runtime.mutate = observe
    result = runtime(["/fake/" + name, *sys.argv[1:]], **options)
    sys.stdout.buffer.write(result.stdout or b"")
    sys.stderr.buffer.write(result.stderr or b"")
    sys.exit(result.returncode)
if action == "status":
    if not kernel.parent.exists():
        print('{"status":"not running"}')
        sys.exit(1)
    print(json.dumps({"status": "running", "paths": {"appRoot": str(root)}}))
elif action in ("start", "kernel"):
    kernel.parent.mkdir(exist_ok=True)
    kernel.touch()
"""


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.private = self.home / ".sbx"
        self.state = self.private / "state"
        self.lock = self.state / "locks" / "startup.lock"
        executable = self.root / "container"
        executable.write_text(f"#!{sys.executable} -I\ntests = {str(Path(__file__).parent)!r}\n" + CONTAINER)
        executable.chmod(0o755)
        (self.root / "sbx-builder").symlink_to(executable)
        (self.root / "sbx-runtime").symlink_to(executable)
        install_launch_helpers(self.root)
        install_guest_tools(self.root)

    def launch(self, project, *options, terminal=None):
        workspace = self.root / project
        workspace.mkdir()
        process = self.enterContext(subprocess.Popen(
            [shutil.which("sbx"), "-w", ".", *options], cwd=workspace,
            env={"HOME": str(self.home), "PATH": str(self.root), "TMPDIR": str(self.root)},
            stdin=subprocess.PIPE if terminal is None else terminal,
            stdout=subprocess.DEVNULL if terminal is None else terminal, stderr=subprocess.PIPE, text=True,
        ))
        self.addCleanup(process.kill)
        return process

    def assert_unsafe_state(self):
        process = self.launch("project")
        _, error = process.communicate(timeout=5)
        self.assertNotEqual(process.returncode, 0, error)
        self.assertIn(".sbx", error)
        self.assertNotIn("Traceback", error)
        self.assertFalse((self.root / "called").exists())
        return error

    def test_lock_names_cannot_escape_state(self):
        with patch.dict(os.environ, HOME=str(self.home)):
            with self.assertRaises(ValueError), state_lock("../outside"):
                self.fail("lock escaped state")
        self.assertFalse((self.private / "outside.lock").exists())
        self.assertFalse((self.state / "outside.lock").exists())

    def test_lock_is_private_and_keeps_the_state_root_pinned(self):
        with patch.dict(os.environ, HOME=str(self.home)), state_lock("startup") as state:
            self.assertTrue(os.path.samefile(self.state, state))
            self.assertEqual(stat.S_IMODE(self.lock.parent.stat().st_mode), 0o700)
            with self.lock.open() as contender, self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_replaced_lock_directory_cannot_grant_a_stale_lock(self):
        flock = fcntl.flock

        def replace_directory(fd, operation):
            self.lock.parent.rename(self.home / "retired")
            self.lock.parent.mkdir(mode=0o700)
            self.lock.touch(mode=0o600)
            flock(fd, operation)

        with patch.dict(os.environ, HOME=str(self.home)), patch.object(fcntl, "flock", replace_directory):
            with self.assertRaises(SystemExit), state_lock("startup"):
                self.fail("accepted a lock from a retired directory")

    def test_lock_directory_cannot_be_redirected_or_exposed(self):
        self.create_state_directory()
        target = self.root / "other"
        self.lock.parent.rename(target)
        self.lock.parent.symlink_to(target)
        with patch.dict(os.environ, HOME=str(self.home)):
            with self.assertRaises(SystemExit), state_lock("startup"):
                self.fail("followed a symlink to acquire the lock")
            self.assertEqual(list(target.iterdir()), [])
            self.lock.parent.unlink()
            self.lock.parent.mkdir(mode=0o755)
            self.lock.parent.chmod(0o755)
            with self.assertRaises(SystemExit), state_lock("startup"):
                self.fail("locked in an exposed directory")

    def test_rejects_symlinked_state_directory(self):
        self.private.mkdir(mode=0o700)
        target = self.root / "other"
        target.mkdir(mode=0o700)
        self.state.symlink_to(target)
        self.assert_unsafe_state()
        self.assertEqual(list(target.iterdir()), [])

    def test_rejects_writable_root_without_changing_it(self):
        self.private.mkdir()
        self.private.chmod(0o770)
        self.assert_unsafe_state()
        self.assertEqual(stat.S_IMODE(self.private.stat().st_mode), 0o770)
        self.assertFalse(self.state.exists())

    def create_state_directory(self):
        self.private.mkdir(mode=0o700)
        self.state.mkdir(mode=0o700)
        self.lock.parent.mkdir(mode=0o700)

    def test_rejects_exposed_state_without_changing_it(self):
        self.create_state_directory()
        self.state.chmod(0o750)
        self.assert_unsafe_state()
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o750)
        self.assertFalse(self.lock.exists())

    def test_rejects_non_directory_state(self):
        self.private.mkdir(mode=0o700)
        self.state.touch(mode=0o600)
        self.assert_unsafe_state()

    def test_rejects_symlinked_lock(self):
        self.create_state_directory()
        target = self.root / "other"
        target.touch(mode=0o600)
        self.lock.symlink_to(target)
        self.assert_unsafe_state()
        self.assertTrue(self.lock.is_symlink())

    def test_rejects_exposed_lock_without_changing_it(self):
        self.create_state_directory()
        self.lock.write_text("untouched")
        self.lock.chmod(0o640)
        self.assert_unsafe_state()
        self.assertEqual(stat.S_IMODE(self.lock.stat().st_mode), 0o640)
        self.assertEqual(self.lock.read_text(), "untouched")

    def test_rejects_hard_linked_lock(self):
        self.create_state_directory()
        target = self.root / "other"
        target.touch(mode=0o600)
        self.lock.hardlink_to(target)
        self.assert_unsafe_state()
        self.assertTrue(self.lock.samefile(target))

    def test_rejects_fifo_instead_of_lock(self):
        self.create_state_directory()
        os.mkfifo(self.lock, 0o600)
        self.assertIn("regular file", self.assert_unsafe_state())
        self.assertTrue(self.lock.is_fifo())

    def expect_action(self, process, action, master=None):
        # First use invokes a fresh CLI process per build, verification and VM operation.
        deadline = time.monotonic() + (40 if action == "exec" else 5)
        while True:
            timeout = deadline - time.monotonic()
            self.assertTrue(timeout > 0 and select.select([process.stderr], [], [], timeout)[0], f"waiting for {action}")
            observed = process.stderr.readline().strip()
            if action != "exec" or observed != "status":
                self.assertEqual(observed, action)
                return
            if master is None:
                self.proceed(process)
            else:
                os.write(master, b"\n")

    def assert_waiting(self, process):
        if select.select([process.stderr], [], [], 0.2)[0]:
            self.fail(f"competing launcher did not wait: {process.stderr.readline()!r}")

    def proceed(self, process):
        process.stdin.write("\n")
        process.stdin.flush()

    def ready_guest(self, master=None, slave=None):
        (self.root / "kernels").mkdir()
        (self.root / "kernels/default.kernel-arm64").touch()
        guest = self.launch("sample", "--no-config", terminal=slave)
        self.expect_action(guest, "exec", master)
        self.wait_until(lambda: self.guest_calls("release"))
        return guest

    def guest_calls(self, action):
        return [event for line in (self.home / "calls").read_text().splitlines()
                if (event := json.loads(line))[0] == action]

    def wait_until(self, observed):
        deadline = time.monotonic() + 40
        while not observed():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)

    def wait_for_retirement(self):
        self.wait_until(lambda: not list(self.state.glob("workspaces/project-*.json")))
        seed, = self.guest_calls("seed-workspace-create")
        runtime, = self.guest_calls("workspace-create")
        runs = [seed[1]["run"]["id"], runtime[1]["run"]["id"]]
        self.assertNotEqual(*runs)
        for action in ("stop", "delete"):
            self.assertEqual(self.guest_calls(action), [[action, name] for name in runs])
        self.assertFalse(list(self.state.glob("operations/*.lease")))

    def test_real_watcher_cleans_cli_loss_and_retires_the_vm(self):
        (self.root / "early-eof").touch()
        guest = self.ready_guest()
        guest.kill()
        guest.communicate(timeout=10)
        self.wait_for_retirement()
        actions = [json.loads(line)[0] for line in (self.home / "calls").read_text().splitlines()]
        self.assertEqual([a for a in actions if a in ("clean", "retire", "shutdown", "stop")],
                         ["shutdown", "stop", "clean", "retire", "shutdown", "stop"])
        self.assertFalse(list(self.home.glob(".sbx/runtime/*/disk.ext4")))
        self.assertFalse(list(self.state.glob("operations/*.sock")))

    def test_live_cli_exits_on_primary_status_without_waiting_for_client_streams(self):
        (self.root / "nonzero").touch()
        (self.root / "hold-stream").touch()
        guest = self.ready_guest()
        self.proceed(guest)
        self.assertEqual(guest.wait(timeout=25), 37)
        self.wait_for_retirement()
        self.assertEqual(len(self.guest_calls("clean")), 1)
        self.assertFalse(list(self.state.glob("operations/exit-*")))

    def test_foreground_io_survives_reaper_replacement(self):
        retirement = self.enterContext(ExitStack())
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        tty.setraw(slave)
        (self.root / "nonzero").touch()
        guest = self.ready_guest(master, slave)
        retirement.callback(self.wait_for_retirement)

        def exchange():
            challenge = secrets.token_hex(16)
            os.write(master, (challenge + "\n").encode())
            reply = b""
            deadline = time.monotonic() + 5
            while b"attach " not in reply or not reply.endswith(b"\n"):
                timeout = deadline - time.monotonic()
                self.assertTrue(timeout > 0 and select.select([master], [], [], timeout)[0], "no attach reply")
                reply += os.read(master, 1024)
            parent, child, response = reply.decode().partition("attach ")[2].split()
            self.assertEqual((parent, response), (str(guest.pid), challenge))
            self.assertIsNone(guest.poll())
            return child

        os.write(master, b"\n")
        child = exchange()
        running = self.root / "running"
        running.mkdir()

        def reapers():
            return set(running.glob("reaper-*")) - {running / f"reaper-{guest.pid}"}

        self.wait_until(reapers)
        first, = reapers()
        interrupt = self.root / f"interrupt-{first.name}"
        interrupt.touch()
        self.wait_until(lambda: not interrupt.exists() and reapers() - {first})
        self.assertEqual(exchange(), child)
        self.assertFalse(self.guest_calls("clean"))
        os.write(master, b"exit\n")
        self.assertEqual(guest.wait(timeout=30), 37)

    def test_early_attach_eof_does_not_terminate_a_running_process(self):
        retirement = self.enterContext(ExitStack())
        lifetime = self.root / "early-eof"
        os.mkfifo(lifetime)
        reader = os.open(lifetime, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, reader)
        guest = self.ready_guest()
        retirement.callback(self.wait_for_retirement)
        with self.assertRaises(BlockingIOError):
            os.read(reader, 1)
        self.proceed(guest)
        self.assertTrue(select.select([reader], [], [], 5)[0], "attach helper did not exit")
        self.assertEqual(os.read(reader, 1), b"")
        running = self.root / "running"
        project, = self.state.glob("workspaces/project-*.json")
        with patch.dict(os.environ, HOME=str(self.home)):
            # Fence out any status request already in flight when the writer closed.
            with state_lock(project.stem):
                running.mkdir()
            self.wait_until(lambda: any(running.iterdir()))
            with state_lock(project.stem):
                self.assertFalse(self.guest_calls("clean"))
                self.assertIsNone(guest.poll())
                process = self.guest_calls("release")[0][1]["process"]
                (self.home / process).write_text("37")
        self.assertEqual(guest.wait(timeout=30), 37)

    def test_concurrent_launches_start_service_once(self):
        self.assert_serialized_setup("start")

    def test_concurrent_launches_install_kernel_once(self):
        (self.root / "kernels").mkdir()
        self.assert_serialized_setup("kernel")

    def assert_serialized_setup(self, setup_action):
        first = self.launch("first")
        second = self.launch("second")
        ready, _, _ = select.select([first.stderr, second.stderr], [], [], 5)
        self.assertTrue(ready)
        if ready[0] == second.stderr:
            first, second = second, first
        self.expect_action(first, "status")
        self.assert_waiting(second)
        for path, mode in ((self.private, 0o700), (self.state, 0o700), (self.lock, 0o600)):
            self.assertEqual(stat.S_IMODE(path.lstat().st_mode), mode)
        with self.lock.open("r+") as lock:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.proceed(first)
            self.expect_action(first, setup_action)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_waiting(second)
            self.proceed(first)
            self.expect_action(first, "exec")
            self.expect_action(second, "status")
            self.proceed(second)
            self.expect_action(second, "exec")
            self.assertTrue(os.path.samefile(self.lock, lock.fileno()))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for guest in (first, second):
            self.proceed(guest)
            self.assertEqual(guest.wait(timeout=30), 0)
