import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

from workspace_runtime import NETWORK, install_guest_tools


SYSTEM_STATUS = ["system", "status", "--format", "json"]
SYSTEM_START = ["system", "start", "--enable-kernel-install"]
INSTALL_KERNEL = ["system", "kernel", "set", "--recommended"]


CONTAINER_SETUP = """
import json
import os
from pathlib import Path
import signal
import sys

def signal_launcher(signum):
    parent = os.getppid()
    if parent > 1 and parent != int(os.environ["TEST_PID"]):
        os.kill(parent, signum)

arguments = sys.argv[1:]
if arguments == ["host-cas"] and Path(sys.argv[0]).name == "sbx-builder":
    sys.exit(0)
root = Path(__file__).parent
app_root = root / "runtime"
kernel = app_root / "kernels/default.kernel-arm64"
with (root / "calls").open("a") as log:
    print(json.dumps(arguments), file=log)
if arguments == ["system", "status", "--format", "json"]:
    if "INTERRUPT_SETUP" in os.environ:
        signal_launcher(signal.SIGINT)
    if kernel.exists():
        print(json.dumps({"status": "running", "paths": {"appRoot": str(app_root)}}))
        sys.exit(0)
    print(os.environ["STATUS_JSON"])
    sys.exit(int(os.environ["STATUS_CODE"]))
if arguments[:2] in (["system", "start"], ["system", "kernel"]) and "FAIL_SETUP" in os.environ:
    sys.exit("kernel download failed")
if arguments == ["system", "start", "--enable-kernel-install"]:
    kernel.parent.mkdir(parents=True, exist_ok=True)
    kernel.touch()
if arguments == ["system", "kernel", "set", "--recommended"]:
    if "REPLACE_WORKSPACE" in os.environ:
        workspace = Path(os.environ["REPLACE_WORKSPACE"])
        workspace.rename(root / "original")
        workspace.mkdir()
    if "LINK_PRIVATE_ROOT" in os.environ:
        private = Path.home() / ".sbx"
        if private.exists():
            private.rename(root / "original-private")
        private.symlink_to(os.environ["LINK_PRIVATE_ROOT"])
if arguments[0] == "system":
    sys.exit(0)

sys.path.insert(0, tests)
from workspace_runtime import Container

if arguments[:3] == ["exec", "-it", "--user"]:
    assert "GUEST_EXIT" not in os.environ
    (Path.home() / arguments[-1]).write_text((root / "guest-exit").read_text())
    sys.exit(0)

runtime = Container()
if arguments[0] in ("workspace-prepare", "workspace-release"):
    def permit():
        print("ready", flush=True)
        if sys.stdin.buffer.read() != b"invoke\\n":
            sys.exit(1)

    reply = runtime.exchange(sys.argv, sys.stdin.buffer.readline(), permit)
    if arguments[0] == "workspace-prepare":
        (root / "command").write_text(json.dumps(runtime.command[0]))
    sys.stdout.buffer.write(reply)
    sys.exit(0)
name = Path(sys.argv[0]).name
upload = name == "sbx-runtime" or arguments[:2] == ["exec", "-i"]
options = {"input": sys.stdin.buffer.read()} if upload else {}
result = runtime(["/fake/" + name, *arguments], **options)
sys.stdout.buffer.write(result.stdout or b"")
sys.stderr.buffer.write(result.stderr or b"")
sys.exit(result.returncode)
"""


def install_launch_helpers(root):
    # git config --get returns 1 when no global name or email is set.
    git = root / "git"
    if not git.is_symlink():
        git.symlink_to("/usr/bin/false")
    helper = root / "sbx-network"
    helper.write_text(f"#!{sys.executable} -I\n" + NETWORK)
    helper.chmod(0o755)


class SandboxTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.home = base / "home"
        self.home.mkdir()
        self.root = base / "cwd"
        self.root.mkdir()
        self.workspace = self.root / "project's files $HOME"
        self.workspace.mkdir()
        self.running = json.dumps({"status": "running", "paths": {"appRoot": str(self.root)}})
        self.has_launched = False

    def install_container(self):
        install_launch_helpers(self.root)
        install_guest_tools(self.root)
        executable = self.root / "container"
        header = f"#!{sys.executable} -I\ntests = {str(Path(__file__).parent)!r}\n"
        executable.write_text(header + CONTAINER_SETUP)
        executable.chmod(0o755)
        for tool in ("sbx-builder", "sbx-runtime"):
            (self.root / tool).symlink_to(executable)

    def calls(self):
        log = self.root / "calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def get_actions_after_status(self):
        calls = self.calls()
        self.assertEqual(calls[:1], [SYSTEM_STATUS])
        return [call for call in calls[1:] if call != SYSTEM_STATUS]

    def launch(self, *arguments, **environment):
        (self.root / "calls").unlink(missing_ok=True)
        (self.home / "calls").unlink(missing_ok=True)
        (self.root / "guest-exit").write_text(environment.get("GUEST_EXIT", "0"))
        return subprocess.run(
            [shutil.which("sbx"), *arguments],
            cwd=self.root,
            env={
                "HOME": str(self.home),
                "PATH": str(self.root),
                "TEST_PID": str(os.getpid()),
                "STATUS_JSON": self.running,
                "STATUS_CODE": "0",
                **environment,
            },
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_stopped_service_attempts_noninteractive_setup_and_stops_on_failure(self):
        self.install_container()
        result = self.launch("-w", ".", STATUS_JSON='{"status":"unregistered"}', STATUS_CODE="1", FAIL_SETUP="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("kernel download failed", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.get_actions_after_status(), [SYSTEM_START])

    def test_stopped_service_starts_before_running(self):
        self.install_container()
        result = self.launch(
            "-w", self.workspace, STATUS_JSON='{"status":"not running"}', STATUS_CODE="1",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        start, *calls = self.get_actions_after_status()
        self.assertEqual(start, SYSTEM_START)
        self.assert_workspace_mount(calls, self.workspace)

    def test_kernel_install_failure_prevents_launch(self):
        self.install_container()
        result = self.launch("-w", ".", FAIL_SETUP="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("kernel download failed", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.get_actions_after_status(), [INSTALL_KERNEL])

    def test_missing_kernel_is_installed_before_running_bash(self):
        self.install_container()
        result = self.launch("-w", ".")
        self.assertEqual(result.returncode, 0, result.stderr)
        install, *calls = self.get_actions_after_status()
        self.assertEqual(install, INSTALL_KERNEL)
        self.assert_workspace_mount(calls, self.root)

    def test_default_ubuntu_ignores_parent_and_environment_settings(self):
        self.install_container()
        config = self.root / ".sbx/config.yaml"
        config.parent.mkdir(mode=0o700)
        config.write_text("default_image: codex")
        config.chmod(0o600)
        result = self.launch("-w", self.workspace, SBX_DEFAULT_IMAGE="claude")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_workspace_mount(self.get_actions_after_status()[1:], self.workspace)

    def test_unsafe_private_root_is_not_reported_as_bad_yaml(self):
        self.install_container()
        private = self.home / ".sbx"
        private.mkdir()
        private.chmod(0o770)
        result = self.launch("-w", ".")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".sbx", result.stderr)
        self.assertIn("writable", result.stderr)
        self.assertNotIn("syntax", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_fifo_in_place_of_config_does_not_block_or_start_container(self):
        self.install_container()
        private = self.home / ".sbx"
        private.mkdir(mode=0o700)
        os.mkfifo(private / "config.yaml", mode=0o600)
        result = self.launch("-w", ".")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("config.yaml", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_unusable_status_does_not_start_or_run(self):
        self.install_container()
        for status, code in [
            ("unavailable", "1"),
            ('{"status":"failed"}', "1"),
            ('{"status":"running"}', "0"),
            ('{"status":"running","paths":{"appRoot":""}}', "0"),
        ]:
            with self.subTest(status=status):
                result = self.launch("-w", ".", STATUS_JSON=status, STATUS_CODE=code)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("system status", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.get_actions_after_status(), [])

    def test_rejects_non_directories_before_accessing_container(self):
        self.install_container()
        (self.root / "file").touch()
        for path in ["", "missing", "file", "codex"]:
            with self.subTest(path=path):
                result = self.launch("-w", path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("directory", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.calls(), [])
                self.assertFalse((self.home / ".sbx").exists())

    def assert_private_rejection(self, directory):
        result = self.launch("-w", directory)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".sbx", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_rejects_private_ancestors_before_first_use(self):
        self.install_container()
        alias = self.root / "home-link"
        alias.symlink_to(self.home)
        for directory in (self.home, self.home.parent, alias):
            with self.subTest(directory=directory):
                self.assert_private_rejection(directory)
                self.assertFalse((self.home / ".sbx").exists())

    def test_rejects_private_tree_and_aliases(self):
        self.install_container()
        private = self.home / ".sbx"
        nested = private / "images" / "local"
        nested.mkdir(parents=True)
        alias = self.root / "private-link"
        alias.symlink_to(nested)
        for directory in (self.home, private, nested, alias):
            with self.subTest(directory=directory):
                self.assert_private_rejection(directory)

    def test_private_tree_distinguishes_siblings_from_filesystem_aliases(self):
        self.install_container()
        private = self.home / ".sbx"
        private.mkdir(mode=0o755)
        for name in (".sbx-examples", ".SBX"):
            with self.subTest(name=name):
                sibling = self.home / name
                sibling.mkdir(exist_ok=True)
                if sibling.samefile(private):
                    self.assert_private_rejection(sibling)
                else:
                    result = self.launch("-w", sibling, GUEST_EXIT="37")
                    self.assertEqual(result.returncode, 37, result.stderr)
                    self.assert_workspace_mount(self.get_actions_after_status()[1:], sibling)

    def test_rejects_dangling_and_live_private_root_links(self):
        self.install_container()
        target = self.root / "other"
        (self.home / ".sbx").symlink_to(target)
        with self.subTest("dangling"):
            self.assert_private_rejection(self.workspace)
        target.mkdir()
        with self.subTest("live"):
            self.assert_private_rejection(self.workspace)

    def test_rejects_replaced_workspace_after_setup(self):
        self.install_container()
        result = self.launch("-w", self.workspace, REPLACE_WORKSPACE=str(self.workspace))
        self.assertFalse(self.workspace.samefile(self.root / "original"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("directory", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.get_actions_after_status(), [INSTALL_KERNEL])

    def test_rechecks_private_root_after_setup(self):
        self.install_container()
        result = self.launch("-w", self.workspace, LINK_PRIVATE_ROOT=str(self.workspace))
        self.assertTrue((self.home / ".sbx").samefile(self.workspace))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".sbx", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.get_actions_after_status(), [INSTALL_KERNEL])

    def test_runs_only_selected_directory_without_replacing_existing_kernel(self):
        self.install_container()
        kernels = self.root / "kernels"
        kernels.mkdir()
        (kernels / "custom").touch()
        (kernels / "default.kernel-arm64").symlink_to(kernels / "custom")
        directory = self.workspace / "name:other,readonly=1"
        directory.mkdir()
        (self.root / "link").symlink_to(directory)
        (self.root / "codex").symlink_to(directory)
        (self.root / "--no-config").symlink_to(directory)
        (self.root / "-w").symlink_to(directory)
        for arguments in [("-w", "link"), ("--workspace", "codex"), ("--workspace=--no-config",), ("--workspace=-w",)]:
            with self.subTest(arguments=arguments):
                result = self.launch(*arguments, CONTAINER_DEFAULT_PLATFORM="linux/amd64", GUEST_EXIT="37")
                self.assertEqual(result.returncode, 37, result.stderr)
                self.assert_workspace_mount(self.get_actions_after_status(), directory)

    def assert_workspace_mount(self, calls, directory, *arguments):
        self.assertFalse(any(call[0] in ("system", "run", "create") for call in calls))
        events = [json.loads(line) for line in (self.home / "calls").read_text().splitlines()]
        request, = [event[1] for event in events if event[0] == "workspace-create"]
        self.assertEqual(request["workspace"], str(directory))
        self.assertEqual(request["mounts"], [])
        self.assertFalse(request["ssh"])
        self.assertRegex(request["generation"]["stage"], r"^sbx/ubuntu:[a-f0-9]{32}$")
        name = request["run"]["id"]
        self.assertTrue(request["run"]["token"])
        self.assertNotIn(request["run"]["token"], name)
        actions = [event[0] for event in events]
        create = actions.index("workspace-create")
        self.assertIn("list", actions[:create])
        self.assertIn("list", actions[create + 1:events.index(["start", name])])
        self.assertIn(["network", str(self.root / "container"), name], events)
        self.assertTrue(any(call[-1] == "/proc/self/mountinfo" for call in calls))
        self.assertEqual(json.loads((self.root / "command").read_text()), ["/bin/bash", *arguments])
        seeds = [event[1] for event in events if event[0] == "seed-workspace-create"]
        self.assertEqual(len(seeds), 0 if self.has_launched else 1)
        self.assertEqual(actions.count("prepare-image"), len(seeds))
        runs = []
        for seed in seeds:
            self.assertEqual(seed["generation"], request["generation"])
            self.assertFalse(seed["mounts"] or seed["ssh"])
            self.assertNotEqual(seed["workspace"], request["workspace"])
            self.assertFalse(Path(seed["workspace"]).exists())
            self.assertNotEqual(seed["run"]["id"], name)
            runs.append(seed["run"]["id"])
        runs.append(name)
        self.assertEqual([call for call in calls if call[0] in ("start", "stop", "delete")],
                         [[action, run] for run in runs for action in ("start", "stop", "delete")])
        self.has_launched = True

    def test_interrupt_before_launch_exits_without_deleting_anything(self):
        self.install_container()
        result = self.launch("-w", ".", INTERRUPT_SETUP="1")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.calls(), [SYSTEM_STATUS])

    def test_broken_container_reports_launch_error(self):
        (self.root / "sbx-builder").symlink_to("/usr/bin/true")
        executable = self.root / "container"
        executable.write_text("#!/nonexistent/interpreter\n")
        executable.chmod(0o755)
        result = self.launch("-w", ".")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("container", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_missing_container_reports_install_guidance(self):
        result = self.launch("-w", ".")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("container", result.stderr)
        self.assertIn("install", result.stderr.lower())
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse((self.home / ".sbx").exists())

    def test_without_a_directory_mounts_the_current_directory(self):
        self.install_container()
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_workspace_mount(self.get_actions_after_status()[1:], self.root)

    def test_command_and_image_names_as_directories_require_the_workspace_option(self):
        self.install_container()
        for verb in ("ls", "ps", "stop", "rm", "images", "build"):
            (self.root / verb).mkdir()
            for args in [(verb, "--workspace", "missing"), ("--no-config", verb)]:
                with self.subTest(args=args):
                    self.assertNotEqual(self.launch(*args).returncode, 0)
                    self.assertEqual(self.calls(), [])
        result = self.launch("--no-config", "shell")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reserved", result.stderr)
        self.assertEqual(self.calls(), [])
        for args in [("-w", "./ls"), ("--workspace", "ls")]:
            with self.subTest(args=args):
                result = self.launch(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_workspace_mount(self.get_actions_after_status()[1:], self.root / "ls")

    def test_version_without_container_or_valid_config(self):
        project = Path(__file__).resolve().parents[1] / "pyproject.toml"
        version = tomllib.loads(project.read_text())["project"]["version"]
        (self.home / ".sbx").mkdir()
        (self.home / ".sbx/config.yaml").write_text("[")
        for flag in ("--version", "-v"):
            with self.subTest(flag=flag):
                result = self.launch(flag)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, f"sbx {version}\n")
                self.assertEqual(result.stderr, "")

    def test_help_groups_commands_and_lists_options(self):
        result = self.launch("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        options, heading, commands = result.stdout.partition("Commands:")
        self.assertTrue(heading, result.stdout)
        self.assertIn("-v", options.replace(",", " ").split())
        self.assertIn("--version", options)
        usage = "sbx [OPTIONS] [IMAGE] [-- ARGS...]"
        self.assertIn(usage, options)
        for image in ("ubuntu", "claude", "codex", "pi"):
            self.assertIn(image, options.replace(",", " ").split())
        with_image = self.launch("claude", "--help")
        self.assertEqual(with_image.returncode, 0, with_image.stderr)
        self.assertIn(usage, with_image.stdout)
        self.assertIn("-w", options.replace(",", " ").split())
        self.assertIn("--workspace DIRECTORY", options)
        self.assertIn("current directory", options)
        self.assertNotIn("IMAGE DIRECTORY", result.stdout)
        self.assertIn(".sbx/Containerfile", options)
        self.assertIn("automatically", options)
        for command in ("shell [IMAGE]", "images", "build [IMAGE]", "ls", "stop [ID]", "stop ID --force"):
            self.assertIn(f"sbx {command}", commands)
        shell = self.launch("shell", "--help")
        self.assertEqual(shell.returncode, 0, shell.stderr)
        self.assertIn("sbx shell [OPTIONS] [IMAGE] [-- ARGS...]", shell.stdout)
        for text in (options, shell.stdout):
            for term in ("-i", "--isolated", "Bash", "localhost", "home", "--no-config"):
                self.assertIn(term, text.replace(",", " ").split())

    def test_rejects_extra_positionals_before_accessing_container(self):
        self.install_container()
        for arguments in [("ubuntu", "."), ("ubuntu", self.workspace)]:
            with self.subTest(arguments=arguments):
                result = self.launch(*arguments)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertRegex(result.stderr, r"(?<!-)-w\b")
                self.assertIn("--workspace", result.stderr)
                self.assertEqual(self.calls(), [])

    def test_rejects_positional_paths_before_accessing_container(self):
        self.install_container()
        (self.root / "claude").mkdir()
        for path in (".", "..", "./claude", self.workspace):
            with self.subTest(path=path):
                result = self.launch(path)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertRegex(result.stderr, r"(?<!-)-w\b")
                self.assertIn("--workspace", result.stderr)
                self.assertEqual(self.calls(), [])

    def test_separator_passes_arguments_to_the_default_command(self):
        self.install_container()
        (self.root / "ls").mkdir()
        for arguments in [(), ("ubuntu",), ("-w",), ("ls",), ("--version",), ("-v",)]:
            with self.subTest(arguments=arguments):
                result = self.launch("--", *arguments, GUEST_EXIT="37")
                self.assertEqual(result.returncode, 37, result.stderr)
                self.assert_workspace_mount(self.get_actions_after_status()[1:], self.root, *arguments)

    def test_misplaced_guest_arguments_suggest_the_separator_without_echoing_prompts(self):
        self.install_container()
        for arguments in [("-p", "private-prompt"), ("--prompt=private-prompt",), ("private-prompt",)]:
            with self.subTest(arguments=arguments):
                result = self.launch("claude", *arguments)
                self.assertEqual(result.returncode, 2, result.stderr)
                detail = result.stderr.splitlines()[-1]
                self.assertIn("--", detail.split())
                self.assertIn("guest", detail)
                self.assertNotIn("private-prompt", result.stdout + result.stderr)
                self.assertEqual(self.calls(), [])

    def test_invalid_launch_prefix_never_consumes_or_discloses_guest_arguments(self):
        self.install_container()
        for prefix in [("-w",), ("-r", "80"), ("./bad",), ("claude", "."), ("claude", "-p")]:
            with self.subTest(prefix=prefix):
                result = self.launch(*prefix, "--", "private-prompt", "--help")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertNotIn("private-prompt", result.stdout + result.stderr)
                self.assertEqual(self.calls(), [])

    def test_rejects_invalid_launch_arguments_before_accessing_container(self):
        self.install_container()
        for arguments, detail in [
            ((".", "."), "directory"), (("--no-config", ".", "."), "directory"),
            (("--forw", "-w", "."), "--forw"), (("-w", ".", "--no-config=no"), "--no-config"),
            (("-w",), "-w"), (("ubuntu", "--workspace"), "--workspace"),
        ]:
            with self.subTest(arguments=arguments):
                result = self.launch(*arguments)
                self.assertEqual(self.calls(), [])
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage: sbx", result.stderr)
                self.assertIn(detail, result.stderr)
