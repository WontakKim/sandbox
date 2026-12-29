import fcntl
import json
import os
from pathlib import Path
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from sbx.state import state_lock
from session_runtime import install_guest_tools
from test_sbx import install_launch_helpers


CONTAINER = """
import json
from pathlib import Path
import sys

if sys.argv[1:] == ["host-cas"] and Path(sys.argv[0]).name == "sbx-builder":
    sys.exit(0)
root = Path(__file__).parent
(root / "called").touch()
kernel = root / "kernels/default.kernel-arm64"
is_system = sys.argv[1] == "system"
action = sys.argv[2] if is_system else sys.argv[1]
if is_system or sys.argv[1:3] == ["exec", "-it"]:
    print(action, file=sys.stderr, flush=True)
    sys.stdin.readline()
if not is_system:
    sys.path.insert(0, tests)
    from session_runtime import Container
    name = Path(sys.argv[0]).name
    if sys.argv[1:4] == ["exec", "-it", "--user"]:
        if not (root / "early-eof").exists():
            (Path.home() / sys.argv[-1]).write_text(str(37 if (root / "nonzero").exists() else 0))
        if (root / "hold-stream").exists():
            import time
            time.sleep(30)
        sys.exit(9)
    upload = name == "sbx-runtime" or sys.argv[1:3] == ["exec", "-i"]
    options = {"input": sys.stdin.buffer.read()} if upload else {"cwd": Path.cwd()}
    result = Container()(["/fake/" + name, *sys.argv[1:]], **options)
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
        self.lock = self.state / "startup.lock"
        executable = self.root / "container"
        executable.write_text(f"#!{sys.executable} -I\ntests = {str(Path(__file__).parent)!r}\n" + CONTAINER)
        executable.chmod(0o755)
        (self.root / "sbx-builder").symlink_to(executable)
        (self.root / "sbx-runtime").symlink_to(executable)
        install_launch_helpers(self.root)
        install_guest_tools(self.root)

    def launch(self, project, *options):
        workspace = self.root / project
        workspace.mkdir()
        process = self.enterContext(subprocess.Popen(
            [shutil.which("sbx"), "-w", ".", *options], cwd=workspace,
            env={"HOME": str(self.home), "PATH": str(self.root), "TMPDIR": str(self.root)},
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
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

    def expect_action(self, process, action):
        # First use invokes a fresh CLI process per build, verification and VM operation.
        deadline = time.monotonic() + (40 if action == "exec" else 5)
        while True:
            timeout = deadline - time.monotonic()
            self.assertTrue(timeout > 0 and select.select([process.stderr], [], [], timeout)[0], f"waiting for {action}")
            observed = process.stderr.readline().strip()
            if action != "exec" or observed != "status":
                self.assertEqual(observed, action)
                return
            self.proceed(process)

    def assert_waiting(self, process):
        if select.select([process.stderr], [], [], 0.2)[0]:
            self.fail(f"competing launcher did not wait: {process.stderr.readline()!r}")

    def proceed(self, process):
        process.stdin.write("\n")
        process.stdin.flush()

    def ready_guest(self):
        (self.root / "kernels").mkdir()
        (self.root / "kernels/default.kernel-arm64").touch()
        guest = self.launch("sample", "--no-config")
        self.expect_action(guest, "exec")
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
        project, = self.state.glob("project-*.json")
        self.wait_until(lambda: json.loads(project.read_text())["run_id"] is None)
        self.assertEqual(len(self.guest_calls("delete")), 1)
        self.assertFalse(list(self.state.glob("*.lease")))

    def test_real_watcher_cleans_cli_loss_and_retires_the_vm(self):
        (self.root / "early-eof").touch()
        guest = self.ready_guest()
        guest.kill()
        guest.communicate(timeout=10)
        self.wait_for_retirement()
        for action in ("clean", "retire", "shutdown", "stop"):
            self.assertEqual(len(self.guest_calls(action)), 1, action)
        self.assertEqual(len(list(self.state.glob("*.ext4"))), 1)

    def test_live_cli_exits_on_primary_status_without_waiting_for_client_streams(self):
        (self.root / "nonzero").touch()
        (self.root / "hold-stream").touch()
        guest = self.ready_guest()
        self.proceed(guest)
        self.assertEqual(guest.wait(timeout=25), 37)
        self.wait_for_retirement()
        self.assertEqual(len(self.guest_calls("clean")), 1)
        self.assertFalse(list(self.state.glob("exit-*")))

    def test_early_attach_eof_does_not_terminate_a_running_process(self):
        (self.root / "early-eof").touch()
        guest = self.ready_guest()
        self.proceed(guest)
        self.wait_until(lambda: len(self.guest_calls("status")) >= 2)
        self.assertFalse(self.guest_calls("clean"))
        self.assertIsNone(guest.poll())
        process = self.guest_calls("release")[0][1]["process"]
        (self.home / process).write_text("37")
        self.assertEqual(guest.wait(timeout=30), 37)
        self.wait_for_retirement()

    def test_concurrent_launches_start_service_once(self):
        self.assert_serialized_setup("start")

    def test_concurrent_launches_install_kernel_once(self):
        (self.root / "kernels").mkdir()
        self.assert_serialized_setup("kernel")

    def test_concurrent_ephemeral_launches_start_service_once(self):
        self.assert_serialized_setup("start", "--ephemeral")

    def test_concurrent_ephemeral_launches_install_kernel_once(self):
        (self.root / "kernels").mkdir()
        self.assert_serialized_setup("kernel", "--ephemeral")

    def assert_serialized_setup(self, setup_action, *options):
        first = self.launch("first", *options)
        second = self.launch("second", *options)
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
