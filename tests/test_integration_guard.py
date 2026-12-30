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
from sbx.runtime.workspace import Workspace
from sbx.workspace import persistent
from sbx.state import state_lock
from workspace_runtime import install_guest_tools
from test_startup import CONTAINER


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
        entry = self.runner.home / "entry"
        for name in ("container", "sbx-runtime"):
            (self.source / name).write_text('#!/bin/sh\n: > "$HOME/entry"\nprintf reached\n')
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
                self.assertFalse(entry.exists())
        for action in ("workspace-provision", "workspace-create", "workspace-invoke", "workspace-inventory",
                       "workspace-prepare", "workspace-release", "workspace-observe", "workspace-ack", "other"):
            with self.subTest(action=action):
                result = network.run("sbx-runtime", action, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("reached", result.stdout)
                self.assertFalse(entry.exists())

    def test_only_the_reserved_disk_and_recorded_run_can_reach_native_mutations(self):
        (self.runner.home / ("tag-" + self.stage.replace("/", "-"))).write_text(json.dumps(image(self.stage)))
        header = f"#!{sys.executable} -I\ntests = {str(Path(__file__).parent)!r}\n"
        self.runner.container.write_text(header + CONTAINER)
        (self.source / "sbx-runtime").write_text(header + '''
import sys
from pathlib import Path
with (Path.home() / "runtime-entries").open("a") as entries:
    print(sys.argv[1], file=entries)
''' + CONTAINER)
        self.prepare()
        key, project = persistent.project_identity(self.runner.workspace)
        info = self.runner.workspace.stat()
        name = "sbx-p-" + "b" * 32
        instance = {"id": name, "token": "c" * 32, "generation": self.runner.generation, "project": project,
                    "device": info.st_dev, "inode": info.st_ino}
        slot = {"image": "ubuntu", "generation": self.runner.generation, "use_config": True,
                "trust": None, "mode": "shared"}
        record = {"instance": instance, "slots": {"d" * 32: slot}, "tasks": {}, "processes": {},
                  "run_id": None}
        entries = self.runner.home / "runtime-entries"
        entries.touch()

        def invoke(action, request):
            return subprocess.run(["sbx-runtime", action], input=json.dumps(request) + "\n",
                                  text=True, capture_output=True, timeout=10)

        def check_ownership(action, request, mismatches):
            before = entries.read_text().splitlines()
            for fields in mismatches:
                with self.subTest(action=action, fields=fields):
                    rejected = invoke(action, request | fields)
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertNotIn("Traceback", rejected.stderr)
                    self.assertEqual(entries.read_text().splitlines(), before)
            accepted = invoke(action, request)
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(entries.read_text().splitlines(), [*before, action])
            return json.loads(accepted.stdout)

        with state_lock(key) as state:
            persistent.reserve_id(state, key, instance)
            persistent.begin(state, key, record, "provision")
            request = {"sandbox": name, "generation": self.runner.generation}
            foreign = {"sandbox": "sbx-p-" + "f" * 32}
            destination = self.runner.home / ".sbx/runtime" / name
            destination.parent.mkdir(mode=0o700)
            destination.mkdir(mode=0o700)
            existing = destination / "disk.ext4"
            existing.write_bytes(b"unowned")
            self.assertNotEqual(invoke("workspace-provision", request).returncode, 0)
            self.assertEqual(entries.read_text(), "")
            self.assertEqual(existing.read_bytes(), b"unowned")
            existing.unlink()
            destination.rmdir()
            disk = check_ownership("workspace-provision", request, [foreign])
            record.update(disk=disk, run_id="sbx-r-" + "e" * 32, shares={}, network={}, share_approvals={},
                          use_config=True, phase="starting", tools=["bash"])
            persistent.begin(state, key, record, "create")
            vm = persistent.make_instance(record)
            run = {"id": vm.name, "token": vm.token, "project": vm.project}
            request.update(disk=disk, run=run)
            mismatches = [foreign, {"run": {**run, "id": "sbx-r-" + "f" * 32}}, {"run": {**run, "project": "0" * 64}},
                          {"run": {**run, "token": "0" * 64}}, {"disk": {**disk, "inode": disk["inode"] + 1}}]
            create = {**request, "workspace": str(self.runner.workspace), "mounts": [], "ssh": False}
            check_ownership("workspace-create", create, [*mismatches, {"workspace": str(self.runner.home)}])

            persistent.begin(state, key, record, "start")
            network.run("container", "start", vm.name)
            operation = persistent.begin(state, key, record, "bootstrap")
            (self.runner.home / ("network-" + vm.name)).touch()
            packet = {"action": "bootstrap", "generation": vm.name.removeprefix("sbx-r-"), "mounts": [], "ssh": False}
            (self.runner.home / (operation + ".json")).write_text(json.dumps(packet))
            packet = {**create, "operation": operation}
            mismatches += [{"workspace": str(self.runner.home)}, {"ssh": True}]
            result = check_ownership("workspace-invoke", packet, mismatches)
            self.assertEqual(result, {"state": "completed"})
            self.assertEqual(check_ownership("workspace-observe", packet, mismatches), {"state": "ready"})
            record.update(intent=None, phase="ready")
            persistent.save_project(state, key, record)
            self.assertEqual(check_ownership("workspace-ack", packet, mismatches), {"state": "acknowledged"})
            inventory = {**create, "operation": "5" * 32}
            self.assertEqual(check_ownership("workspace-inventory", inventory, mismatches),
                             {"state": "ready", "containers": [], "slots": []})
            cold = {"sandbox": name, "generation": self.runner.generation, "workload": self.runner.generation}
            self.assertEqual(check_ownership("workspace-images", cold, [{"workload": {}}]),
                             {"images": {self.stage: image(self.stage)}})

            task, process = "1" * 32, "2" * 32
            slot["parent"] = persistent._parent(self.runner.generation["identity"])
            record["tasks"][task] = {"slot": "d" * 32, "parent": slot["parent"], "pid": 10, "start": "11", "shares": {}}
            proof = {"token": "a" * 64, "device": 1, "inode": 2, "terminal": ""}
            record["processes"][process] = {"container": task, "proof": proof, "created": 1, "command": "bash"}
            command = ["/bin/bash", "-c", "true"]
            guest = self.runner.home / ("guest-" + name)
            guest.write_text(json.dumps({"tasks": {task: {"processes": []}}, "processes": {}, "slots": {}}))
            workspace = Workspace(self.runner.container, persistent.get_disk(record), vm)
            for action in ("prepare", "release"):
                with self.subTest(action=action):
                    op = persistent.begin(state, key, record, action, container=task, process=process)
                    body = {"action": action, "generation": vm.name[6:], "container": task, "process": process}
                    if action == "prepare":
                        body.update(args=command, env={})
                    before = entries.read_text()
                    for bad in [*mismatches, {"operation": "f" * 32}, {"request": body | {"process": "3" * 32}}]:
                        rejected = invoke("workspace-" + action, {**create, "operation": op, "request": body, **bad})
                        self.assertNotEqual(rejected.returncode, 0)
                        self.assertNotIn("Traceback", rejected.stderr)
                        self.assertEqual(entries.read_text(), before)
                    if action == "prepare":
                        self.assertEqual(workspace.prepare(op, task, process, command, {}), {"state": "prepared"})
                    else:
                        def ready():
                            self.assertTrue((self.runner.home / (op + ".json")).exists())
                            self.assertFalse((self.runner.home / (op + ".reply")).exists())

                        result = workspace.release(op, task, process, before_invoke=ready)
                        self.assertEqual(result, {"state": "running", "pid": 456, "start": "67"})
                    self.assertEqual(entries.read_text().splitlines(), [*before.splitlines(), "workspace-" + action])

            record.update(slots={}, tasks={}, processes={}, phase="draining")
            persistent.begin(state, key, record, "shutdown")
            self.assertEqual(check_ownership("workspace-inventory", inventory, mismatches)["slots"], [])
            persistent.begin(state, key, record, "stop")
            network.run("container", "stop", vm.name)
            persistent.begin(state, key, record, "delete")
            network.run("container", "delete", vm.name)

            previous = {"sandbox": name, "generation": self.runner.generation}
            self.assertNotEqual(invoke("workspace-provision", previous).returncode, 0)
            existing.unlink()
            destination.rmdir()
            instance["id"] = foreign["sandbox"]
            persistent.reserve_id(state, key, instance)
            record.update(run_id=None, slots={"d" * 32: slot})
            for field in persistent.RUN_FIELDS:
                record.pop(field, None)
            record.pop("disk")
            persistent.begin(state, key, record, "provision")
            check_ownership("workspace-provision", previous | foreign, [{"sandbox": name}])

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
        (self.runner.state / "operations").mkdir(mode=0o700, exist_ok=True)
        directory = self.runner.state / "operations/export"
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
