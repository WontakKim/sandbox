"""Offline checks for the opt-in VM runner's mutation boundary."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import integration_network as network
from image_fixture import image
from sbx.image.generations import image_identity
from sbx.session import persistent
from sbx.state import state_lock
from session_runtime import install_guest_tools


class IntegrationGuardTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.tools = root / "bin"
        self.source = root / "helpers"
        self.runner = network.NetworkIntegrationTests()
        self.runner.home = root / "home"
        self.runner.workspace = root / "workspace"
        self.runner.state = self.runner.home / ".sbx/state"
        self.runner.before = set()
        self.stage = "sbx/ubuntu:" + "a" * 32
        self.runner.generation = {"stage": self.stage, "identity": image_identity(image(self.stage), self.stage, "ubuntu")}
        self.runner.container = self.source / "container"
        for directory in (self.tools, self.source, self.runner.home, self.runner.workspace, self.runner.state):
            directory.mkdir(mode=0o700, parents=True)
        self.enterContext(patch.dict(os.environ, clear=True, HOME=str(self.runner.home), PATH=str(self.tools)))
        for tool in ("container", "sbx-network", "sbx-network-guest", "sbx-runtime"):
            path = self.source / tool
            path.write_text("#!/bin/sh\nexit 0\n")
            path.chmod(0o700)
        (self.tools / "sbx-runtime").symlink_to(self.source / "sbx-runtime")
        install_guest_tools(self.source)

    def prepare(self):
        self.runner.prepare_tools(self.tools, self.source / "sbx-network")

    def test_unowned_mutations_never_reach_either_executable(self):
        for name in ("container", "sbx-runtime"):
            (self.source / name).write_text("#!/bin/sh\nprintf reached\n")
        self.prepare()
        other = "sbx-r-" + "b" * 32
        attempts = [("start", other), ("stop", other), ("delete", other), ("delete", "--force", other),
                    ("create", "--name", other), ("exec", "-i", "--user", "0:0", "--workdir", "/", other, "true"),
                    ("exec", other, "true"), ("system", "start"), ("image", "delete", self.stage)]
        for args in attempts:
            with self.subTest(args=args):
                result = network.run("container", *args, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("reached", result.stdout)
        for action in ("workspace-provision", "workspace-create", "workspace-invoke", "other"):
            with self.subTest(action=action):
                result = network.run("sbx-runtime", action, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("reached", result.stdout)

    def test_only_the_reserved_disk_and_recorded_run_can_reach_native_create(self):
        self.runner.container.write_text(f'''#!/bin/sh
case "$1" in
    inspect) printf 'Error: container not found: %s\\n' "$2" >&2; exit 1 ;;
    image) printf '%s' '{json.dumps([image(self.stage)])}' ;;
    list) printf '[]' ;;
    *) exit 1 ;;
esac
''')
        (self.source / "sbx-runtime").write_text(f'''#!{sys.executable} -I
import json, sys
from pathlib import Path
request = json.load(sys.stdin)
with (Path.home() / "calls").open("a") as calls:
    print(sys.argv[1], file=calls)
if sys.argv[1] == "workspace-provision":
    path = Path.home() / ".sbx/state" / (request["sandbox"] + ".ext4")
    path.touch(mode=0o600, exist_ok=False)
    print(json.dumps({{"device": path.stat().st_dev, "inode": path.stat().st_ino}}))
else:
    print('{{"state":"stopped"}}')
''')
        self.prepare()
        key, project = persistent.project_identity(self.runner.workspace)
        info = self.runner.workspace.stat()
        name = "sbx-p-" + "b" * 32
        instance = {"id": name, "token": "c" * 32, "generation": self.runner.generation, "project": project,
                    "device": info.st_dev, "inode": info.st_ino}
        slot = {"image": "ubuntu", "generation": self.runner.generation, "use_config": True, "trust": None, "history": {}}
        record = {"instance": instance, "slots": {"d" * 32: slot}, "tasks": {}, "processes": {}, "accepted": {},
                  "run_id": None}
        request = {"sandbox": name, "generation": self.runner.generation}
        calls = self.runner.home / "calls"

        def invoke(action, **fields):
            return subprocess.run(["sbx-runtime", action], input=json.dumps({**request, **fields}),
                                  text=True, capture_output=True, timeout=10)

        with state_lock(key) as state:
            persistent.reserve_id(state, key, instance)
            persistent.begin(state, key, record, "provision")
            result = invoke("workspace-provision")
            self.assertEqual(result.returncode, 0, result.stderr)
            disk = json.loads(result.stdout)
            record.update(disk=disk, run_id="sbx-r-" + "e" * 32, shares={}, network={}, share_approvals={},
                          use_config=True, phase="starting", tools=["bash"])
            persistent.begin(state, key, record, "create")
            vm = persistent.make_instance(record)
            run = {"id": vm.name, "token": vm.token, "project": vm.project}
            request.update(disk=disk, workspace=str(self.runner.workspace), mounts=[], ssh=False, run=run)
            for fields in ({"run": {**run, "id": "sbx-r-" + "f" * 32}}, {"run": {**run, "project": "0" * 64}},
                           {"disk": {**disk, "inode": disk["inode"] + 1}}, {"workspace": str(self.runner.home)}):
                with self.subTest(fields=fields):
                    self.assertNotEqual(invoke("workspace-create", **fields).returncode, 0)
                    self.assertEqual(calls.read_text().splitlines(), ["workspace-provision"])
            accepted = invoke("workspace-create")
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(calls.read_text().splitlines(), ["workspace-provision", "workspace-create"])

    def test_save_only_to_new_private_exports_of_the_pinned_stage(self):
        def publish(number):
            self.runner.container.write_text(f'''#!/bin/sh
if [ "$1:$2" = image:inspect ]; then
    printf '%s' '{json.dumps([image(self.stage, number)])}'
else
    printf reached
fi
''')

        publish(1)
        self.prepare()
        directory = self.runner.state / "export"
        directory.mkdir(mode=0o700)
        output = directory / "image.tar"

        def save(path, stage=self.stage, *, allowed=False):
            result = network.run("container", "image", "save", "--platform", "linux/arm64", "--output",
                                 path, stage, check=False)
            self.assertEqual(result.stdout, "reached" if allowed else "", result.stderr)
            self.assertEqual(result.returncode == 0, allowed)

        with patch.dict(os.environ, TMPDIR=str(directory)):
            save(directory / "archive.tar", allowed=True)
            save(output, allowed=True)
            save(directory / "other.tar")
            save(output, "sbx/ubuntu:latest")
            save(self.runner.state / "image.tar")
            directory.chmod(0o755)
            save(output)
            directory.chmod(0o700)
            publish(2)
            save(output)
            publish(1)
            output.symlink_to(directory / "missing")
            save(output)
        with patch.dict(os.environ, TMPDIR=str(self.runner.workspace)):
            save(self.runner.workspace / "archive.tar")

    def test_guest_tools_must_be_private_files_beside_the_resolved_runtime(self):
        tool = self.source / "runc"
        original = tool.rename(self.source / "original")
        with self.assertRaises((AssertionError, OSError)):
            self.prepare()
        tool.symlink_to(original)
        with self.assertRaises((AssertionError, OSError)):
            self.prepare()
        tool.unlink()
        original.rename(tool)
        tool.chmod(0o666)
        with self.assertRaises((AssertionError, OSError)):
            self.prepare()
        tool.chmod(0o600)
        self.source.chmod(0o777)
        with self.assertRaises((AssertionError, OSError)):
            self.prepare()
        self.source.chmod(0o700)
        self.prepare()
        runtime = (self.tools / "sbx-runtime").resolve(strict=True)
        for name in ("sbx-guest", "containerd", "containerd-shim-runc-v2", "runc"):
            self.assertEqual((runtime.parent / name).read_bytes(), b"synthetic")
