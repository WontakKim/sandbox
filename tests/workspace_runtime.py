"""Apple CLI boundary double shared by the in-process and competing launchers."""

from contextlib import contextmanager, nullcontext
import fcntl
import getopt
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import time
import tty
from types import SimpleNamespace

from image_fixture import image


NETWORK = r'''
import json, os, sys, time
from pathlib import Path

container, name, *flags = sys.argv[1:]
root = Path.home()
assert Path(container).is_absolute()
assert os.getsid(0) == os.getpid()
call = ["network", container, name, *flags]
if flags:
    assert flags == ["--policy"]
    policy = sys.stdin.buffer.read()
    assert len(policy) <= 65536
    call.append(json.loads(policy.decode("utf-8")))
    os.write(2, b"private-marker")
else:
    assert os.path.samefile(0, os.devnull)
with (root / "calls").open("a") as calls:
    print(json.dumps(call), file=calls)
marker = root / ("network-" + name)
with marker.open("x") as file:
    print(os.getpid(), file=file)
while (root / "hold-network").exists():
    time.sleep(0.01)
reply = os.environ.get("NETWORK_REPLY", "READY\n")
os.write(1, reply.encode())
if "EXIT_NETWORK" in os.environ:
    os._exit(0)
while marker.exists():
    time.sleep(0.01)
'''


WATCH = r'''
import os, sys, time
from pathlib import Path

root = Path.home()
ports = sys.argv[1:]
while os.read(0, 1):
    invalid = root / "invalid"
    if invalid.exists():
        os.write(2, b"private-marker")
        os.write(1, invalid.read_bytes())
        os.read(0, 1)
        break
    delay = root / "delay"
    if delay.exists():
        delay.write_text(str(os.getpid()))
        (root / "pending").touch()
        while delay.exists():
            time.sleep(0.01)
    listening = (root / "listening").read_text().split()
    reply = ''.join('4' if port in listening else '0' for port in ports)
    os.write(1, (reply + '\n').encode())
'''


RELAY = r'''
import os, sys
from pathlib import Path

family, port = sys.argv[1:]
assert family == '4' and port in (Path.home() / 'listening').read_text().split()
os.write(2, b'private-marker')
os.write(1, b'OK\n\xff' + port.encode())
while True:
    header = sys.stdin.buffer.read(2)
    assert len(header) == 2
    size = int.from_bytes(header, 'big')
    if not size:
        os.write(1, b'\x00END')
        break
    os.write(1, sys.stdin.buffer.read(size))
'''


# The detached monitor invokes Container outside the launcher's mocks.
PORT_CLIENT = r'''
import os, sys
from pathlib import Path

args = sys.argv[1:]
assert args[:2] == ["exec", "-i"]
assert "private-token" not in os.environ.values()
assert "PYTHONPATH" not in os.environ
name, = [arg for arg in args if arg.startswith("sbx-")]
assert (Path.home() / ("network-" + name)).exists()
assert args[args.index(name) + 1:][:2] == ["/usr/bin/env", "-i"]
if "relay" in args:
    sys.argv = args[args.index("relay"):]
    exec(RELAY)
else:
    sys.argv = args[args.index("watch"):]
    with (Path.home() / "watchers").open("a") as log:
        print(os.getppid(), file=log)
    exec(WATCH)
'''


# Container 1.8 remounts .sbx read-only on the same writable virtiofs superblock.
MOUNTINFO = (
    b"51 47 0:29 /share /workspace rw,relatime - virtiofs virtiofs rw\n"
    b"42 51 0:29 /share/.sbx /workspace/.sbx ro,relatime - virtiofs virtiofs rw\n"
)


spawn = subprocess.Popen


def archive(entries, *, mode="w"):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode=mode) as output:
        for path, kind, value in entries:
            member = tarfile.TarInfo(path)
            member.type = kind
            member.mode = 0o755 if member.isdir() else 0o644
            if member.isreg():
                member.size = len(value)
                output.addfile(member, io.BytesIO(value))
            else:
                member.linkname = value
                output.addfile(member)
    return data.getvalue()


def interrupt_second_status():
    observed = False

    def interrupt(event):
        nonlocal observed
        if event[0] == "status":
            if observed:
                raise KeyboardInterrupt
            observed = True

    return interrupt


def isolated_foreground(state, scope, process, *, terminal, entrypoint, executables):
    # Exercise CLI recovery with the actual lease but no competing Reaper.
    # Executable startup tests use the installed entry point and both real helpers.
    from sbx.runtime.ownership import _lease
    return _lease(state, scope, process, terminal)


def install_guest_tools(directory):
    for tool in ("sbx-guest", "containerd", "containerd-shim-runc-v2", "runc"):
        (directory / tool).write_bytes(b"synthetic")


class Container:
    def __init__(self):
        self.root = Path.home()
        (self.root / "kernels").mkdir(exist_ok=True)
        (self.root / "kernels/default.kernel-arm64").touch()
        self.before = lambda args: None
        self.after_guest = lambda: None
        self.studio_command = ["/bin/bash", "--noprofile"]
        self.guest_commands = []
        self.on_guest = None
        self.git_user = {}
        self.status = 0
        self.failed_stop_state = None
        self.transport = 0
        self.receipt = None
        self.mountinfo = MOUNTINFO
        self.writable_files = set()
        self.mount_modes = {}
        self.manifest = None
        self.guest_error = None
        self.mutate = lambda action, reply: reply

    def set_image_layers(self, *layers):
        blobs = []

        def add_blob(data):
            digest = sha256(data).hexdigest()
            blobs.append(("blobs/sha256/" + digest, tarfile.REGTYPE, data))
            return "sha256:" + digest

        descriptors = [{"digest": add_blob(layer), "size": len(layer)} for layer in layers]
        self.manifest = add_blob(json.dumps({"layers": descriptors}).encode())
        self.saved_image = archive(blobs)

    @contextmanager
    def tools(self):
        from unittest.mock import patch
        directory = self.root / "bin"
        directory.mkdir(exist_ok=True)
        install_guest_tools(directory)
        (directory / "sbx-runtime").touch()
        with (patch("sbx.runtime.workspace.runtime_executable", return_value=directory / "sbx-runtime"),
              patch("sbx.runtime.workspace._exchange", self.exchange)):
            yield

    def exchange(self, command, packet, permit):
        request = json.loads(packet)
        payload = request.pop("request")
        assert command[1] == "workspace-" + payload["action"]
        event = [command[1], request]
        with (self.root / "calls").open("a") as log:
            print(json.dumps(event), file=log)
        self.before(event)
        staged = self.root / (request["operation"] + ".json")
        staged.write_text(json.dumps(payload))
        permit()
        self.guest(request)
        return staged.with_suffix(".reply").read_bytes()

    def transfer(self, args, options):
        path = next((self.root / Path(arg).name for arg in args if arg.startswith("/opt/sbx/")), None)
        data = b""
        if path and path.suffix == ".json":
            path.write_bytes(options["input"])
        return subprocess.CompletedProcess(args, 0, data, b"")

    def guest(self, request):
        op = request["operation"]
        packet = self.root / (op + ".json")
        fields = json.loads(packet.read_text())
        packet.unlink()
        action = fields.pop("action")
        name = request["run"]["id"]
        assert fields.pop("generation") == name[6:]
        event = [action, {key: value for key, value in fields.items() if key not in ("args", "env")}]
        if action == "bootstrap":
            event[1]["run"] = name
        with (self.root / "calls").open("a") as log:
            print(json.dumps(event), file=log)
        self.before(event)
        database = self.root / ("guest-" + request["sandbox"])
        db = json.loads(database.read_text()) if database.exists() else {"slots": {}, "tasks": {}, "processes": {}}
        tasks, slots, processes = db["tasks"], db["slots"], db["processes"]
        task = fields.get("container")
        process = fields.get("process")
        if self.guest_error == action:
            result = {"state": "error", "error": "workspace mount or target does not match the reviewed grants"}
        elif action == "bootstrap":
            assert (self.root / ("network-" + name)).exists()
            result = {"state": "ready"}
        elif action == "inventory":
            result = {"state": "ready", "slots": list(slots.values()), "containers": list(tasks.values())}
        elif action == "ensure":
            slot = fields["slot"]
            assert fields["create"] == (slot not in slots)
            identity = fields["identity"]
            parent, *layers = identity["layers"]
            for layer in layers:
                parent = "sha256:" + sha256(f"{parent} {layer}".encode()).hexdigest()
            if fields["create"]:
                slots[slot] = {"slot": slot, "identity": identity, "parent": parent}
            assert slots[slot]["identity"] == identity
            result = {"container": task, "slot": slot, "parent": parent, "pid": 100 + int(task[:6], 16), "start": "42"}
            tasks[task] = {**result, "processes": []}
            result["state"] = "running"
        elif action == "prepare":
            processes[process] = {"state": "prepared"}
            tasks[task]["processes"].append(process)
            self.command = fields["args"], fields["env"]
            result = {"state": "prepared"}
        elif action == "release":
            self.released = process
            processes[process] = {"state": "running"}
            result = {"state": "running", "pid": 456, "start": "67"}
        elif action in ("status", "clean"):
            receipt = self.root / process
            if receipt.exists():
                processes[process] = {"state": "exited", "exit": int(receipt.read_text())}
            result = processes.get(process, {}) if action == "clean" else processes[process]
            if action == "clean":
                result = {"state": "clean", "exit": result.get("exit", 125)}
                processes[process] = result
                if process in tasks[task]["processes"]:
                    tasks[task]["processes"].remove(process)
                receipt.unlink(missing_ok=True)
        elif action == "retire":
            assert not tasks.pop(task)["processes"]
            result = {"state": "retired"}
        else:
            assert action == "shutdown" and not tasks
            result = {"state": "stopped"}
        database.write_text(json.dumps(db))
        response = self.root / (op + ".reply")
        if action == "status" and self.receipt is not None:
            response.write_bytes(self.receipt)
        else:
            response.write_text(json.dumps(self.mutate(action, result)))

    def attach(self, command):
        _, *args = map(str, command)
        name, process = args[6], args[-1]
        with (self.root / "calls").open("a") as log:
            print(json.dumps(args), file=log)
        self.before(["attach", process])
        cmd, carriers = self.command
        done = False

        def poll():
            nonlocal done
            if not done:
                if getattr(self, "released", None) != process:
                    return 1
                done = True
                self.before(args)
                self.guest_commands.append((name, cmd))
                status = self.status
                if self.on_guest:
                    vm = json.loads((self.root / ("vm-" + name)).read_text())
                    db = json.loads((self.root / ("guest-" + vm["sandbox"])).read_text())
                    task, = (row for row in db["tasks"].values() if process in row["processes"])
                    digest = db["slots"][task["slot"]]["identity"]["index"]
                    row = next(row for tag in self.root.glob("tag-*") if
                               (row := json.loads(tag.read_text()))["configuration"]["descriptor"]["digest"] == digest)
                    entries = row["variants"][0]["config"]["config"]["Env"]
                    status = self.on_guest(cmd, dict(entry.split("=", 1) for entry in entries) | carriers)
                self.after_guest()
                (self.root / process).write_text(str(status))
            return self.transport

        return SimpleNamespace(wait=lambda timeout=None: poll(), poll=poll, kill=lambda: None)

    def client(self, command, **options):
        if command[1:4] == ["exec", "-it", "--user"]:
            return self.attach(command)
        if command[0] == sys.executable:
            executable = self.root / "container"
            executable.write_text(f"#!{sys.executable} -I\nWATCH = {WATCH!r}\nRELAY = {RELAY!r}\n" + PORT_CLIENT)
            executable.chmod(0o700)
            args = [executable if str(arg) == "/fake/container" else arg for arg in command]
            self.port_worker = spawn(args, **options)
            return self.port_worker
        if str(command[0]) == "/fake/sbx-network":
            return spawn([sys.executable, "-I", "-c", NETWORK, *command[1:]], **options)
        if command[1:3] == ["exec", "-i"]:
            name, = [arg for arg in command[3:] if arg.startswith("sbx-")]
            assert (self.root / ("network-" + name)).exists()
            assert command[command.index(name) + 1:][:2] == ["/usr/bin/env", "-i"]
            if "relay" in command:
                return spawn([sys.executable, "-I", "-c", RELAY, *command[command.index("relay") + 1:]], **options)
            ports = command[command.index("watch") + 1:]
            return spawn([sys.executable, "-I", "-c", WATCH, *ports], **options)
        result = self(command, **options)
        return nullcontext(SimpleNamespace(wait=lambda: result.returncode))

    def runtime(self, command, options):
        operation = command[1]
        request = json.loads(options["input"])
        with (self.root / "calls").open("a") as log:
            print(json.dumps([operation, request]), file=log)
        self.before([operation, request])

        def reply(value):
            return subprocess.CompletedProcess(command, 0, json.dumps(value).encode(), b"")

        def failure():
            return subprocess.CompletedProcess(command, 1, b"", b"private-marker")

        images = {}
        if "workload" in request:
            for key in ("generation", "workload", "base"):
                if key not in request:
                    continue
                stage = request[key]["stage"]
                tag = self.root / ("tag-" + stage.replace("/", "-"))
                if not tag.exists():
                    return failure()
                images[stage] = json.loads(tag.read_text())
        if operation == "workspace-images":
            return reply({"images": images})
        path = self.root / ".sbx/runtime" / request["sandbox"] / "disk.ext4"
        if operation == "workspace-provision":
            path.parent.parent.mkdir(mode=0o700, exist_ok=True)
            path.parent.mkdir(mode=0o700)
            with path.open("xb") as root:
                path.chmod(0o600)
                root.write(b"private root")
        info = path.stat()
        identity = {"device": info.st_dev, "inode": info.st_ino}
        if operation == "workspace-provision":
            return reply(identity)
        if request["disk"] != identity:
            return failure()
        rows = [json.loads(vm.read_text()) for vm in self.root.glob("vm-*")]
        owners = [row for row in rows if row.get("disk") == identity]
        if operation == "workspace-detached":
            return failure() if owners else reply({"state": "absent"})
        if operation == "workspace-inventory":
            packet = self.root / (request["operation"] + ".json")
            packet.write_text(json.dumps({"action": "inventory", "generation": request["run"]["id"][6:]}))
            self.guest(request)
            receipt = packet.with_suffix(".reply")
            data = receipt.read_bytes()
            receipt.unlink()
            return subprocess.CompletedProcess(command, 0, data, b"")
        if operation in ("workspace-observe", "workspace-ack"):
            receipt = self.root / (request["operation"] + ".reply")
            if operation == "workspace-ack":
                receipt.unlink(missing_ok=True)
                return reply({"state": "acknowledged"})
            if not receipt.exists():
                return failure()
            data = receipt.read_bytes()
            if data == b"hang":
                assert 0 < options["timeout"] <= 160
                raise subprocess.TimeoutExpired(command, options["timeout"])
            return subprocess.CompletedProcess(command, 0, data, b"")
        if operation == "workspace-invoke":
            self.guest(request)
            return reply({"state": "completed"})
        run = request["run"]
        name = run["id"]
        labels = {"sbx.instance": run["token"], "sbx.project": run["project"]}
        matches = [row for row in rows if row["id"] == name
                   or row["configuration"]["labels"].get("sbx.project") == run["project"]]
        if operation == "workspace-verify":
            if not owners and not matches:
                return reply({"state": "absent"})
            if (len(owners) != 1 or owners != matches or owners[0]["id"] != name
                    or owners[0]["configuration"]["labels"] != labels):
                return failure()
            result = {"state": owners[0]["status"]["state"]}
            if images:
                result.update(images=images, instance=owners[0])
            return reply(result)
        assert operation == "workspace-create"
        if owners or matches:
            return failure()
        stage = request["generation"]["stage"]
        image_row = json.loads((self.root / ("tag-" + stage.replace("/", "-"))).read_text())
        source = image_row["configuration"]
        files, directories = [], []
        for mount in request["mounts"]:
            entries = files if mount["kind"] == "file" else directories
            entries.append({"type": {"virtiofs": {}}, "source": mount["source"], "destination": mount["destination"],
                            "options": [] if mount["writable"] else ["ro"]})
        workspace = {"type": {"virtiofs": {}}, "source": request["workspace"], "destination": "/workspace", "options": []}
        config = {
            "id": name, "labels": labels, "useInit": True,
            "initProcess": {"executable": "/usr/bin/sleep", "arguments": ["infinity"], "terminal": False,
                            "workingDirectory": "/workspace", "user": {"raw": {"userString": "sandbox"}},
                            "environment": ["HOME=/home/sandbox",
                                            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"]},
            "platform": {"os": "linux", "architecture": "arm64", "variant": "v8"}, "readOnly": False,
            "ssh": request["ssh"], "publishedSockets": [], "publishedPorts": [],
            "networks": [], "capAdd": ["CAP_NET_ADMIN"], "capDrop": [],
            "dns": {"nameservers": ["192.168.127.1"], "options": [], "searchDomains": []},
            "image": {"reference": source["name"], "descriptor": source["descriptor"]},
            "mounts": [*files, workspace, *directories], "readonlyPaths": ["/workspace/.sbx"],
        }
        config["mounts"].append({
            "type": {"block": {"format": "ext4", "cache": {"on": {}}, "sync": {"fsync": {}}}},
            "source": str(path.resolve()), "destination": "/run/sbx-data", "options": [],
        })
        with (self.root / ("vm-" + name)).open("x") as file:
            json.dump({"id": name, "configuration": config, "disk": identity, "sandbox": request["sandbox"],
                       "status": {"state": "stopped", "networks": []}}, file)
        return reply({"state": "stopped"})

    def __call__(self, command, **options):
        executable, *args = map(str, command)
        if args[:3] == ["exec", "-i", "--user"]:
            return self.transfer(args, options)
        if executable == "/fake/sbx-runtime":
            return self.runtime(command, options)
        if executable == "git":
            value = self.git_user.get(args[-1].removeprefix("user."))
            if value is None:
                return subprocess.CompletedProcess(command, 1, b"", b"")
            return subprocess.CompletedProcess(command, 0, value.encode() + b"\0", b"")
        if args == ["host-cas"]:
            assert executable == "/fake/sbx-builder"
            self.before(args)
            path = self.root / "host-cas"
            return subprocess.CompletedProcess(command, 0, path.read_bytes() if path.exists() else b"", b"")
        assert executable == ("/fake/sbx-builder" if args[0] == "build" else "/fake/container")
        with (self.root / "calls").open("a") as log:
            print(json.dumps(args), file=log)
        self.before(args)

        def result(value):
            return subprocess.CompletedProcess(command, 0, json.dumps(value).encode(), b"")

        def missing(kind, name):
            return subprocess.CompletedProcess(command, 1, b"", f"Error: {kind} not found: {name}\n".encode())

        def option(name):
            return args[args.index(name) + 1]

        def tag(ref):
            return self.root / ("tag-" + ref.replace("/", "-"))

        if args == ["system", "status", "--format", "json"]:
            return result({"status": "running", "paths": {"appRoot": str(self.root)}})
        if args[:2] == ["image", "inspect"]:
            path = tag(args[2])
            return result([json.loads(path.read_text())]) if path.exists() else missing("image", args[2])
        if args == ["image", "list", "--format", "json"]:
            return result([json.loads(p.read_text()) for p in self.root.glob("tag-*")])
        if args[:2] == ["image", "save"]:
            assert option("--platform") == "linux/arm64"
            variant = json.loads(tag(args[-1]).read_text())["variants"][0]
            if self.manifest is None:
                self.set_image_layers(*(archive([]) for _ in variant["config"]["rootfs"]["diff_ids"]))
                assert variant["digest"] == self.manifest
                self.manifest = None
            else:
                assert variant["digest"] == self.manifest
            Path(option("--output")).write_bytes(self.saved_image)
            Path(option("--output")).chmod(0o600)
            return result(None)
        if args[0] == "build":
            stage = option("--tag")
            row = image(stage, len(list(self.root.glob("tag-*"))) + 1)
            if self.manifest:
                row["variants"][0]["digest"] = self.manifest
            agent = stage.split("/")[1].split(":")[0]
            if agent in ("claude", "codex", "pi"):
                child = row["variants"][0]["config"]
                parent = json.loads(tag("sbx/ubuntu:latest").read_text())["variants"][0]["config"]
                child["rootfs"]["diff_ids"] = parent["rootfs"]["diff_ids"] + ["sha256:" + "d" * 64]
                child["config"]["Cmd"] = [agent]
            if agent == "sbx-trust":
                parent = (Path(args[-1]) / "Containerfile").read_text().splitlines()[0].split()[1]
                config = json.loads(tag(parent).read_text())["variants"][0]["config"]
                config["rootfs"]["diff_ids"].append("sha256:" + "f" * 64)
                row["variants"][0]["config"] = config
            if agent == "studio":
                startup = row["variants"][0]["config"]["config"]
                startup["Cmd"] = self.studio_command
                startup["Env"] = ["HOME=/home/sandbox", "PATH=/opt/tools:/bin", "MODE=image", "KEEP=original"]
            if self.manifest is None:
                variant = row["variants"][0]
                self.set_image_layers(*(archive([]) for _ in variant["config"]["rootfs"]["diff_ids"]))
                variant["digest"] = self.manifest
                self.manifest = None
            tag(stage).write_text(json.dumps(row))
            return result(None)
        if args[:2] == ["image", "tag"]:
            row = json.loads(tag(args[2]).read_text())
            row["configuration"]["name"] = "docker.io/" + args[3]
            tag(args[3]).write_text(json.dumps(row))
            return result(None)
        if args == ["list", "--all", "--format", "json"]:
            return result([json.loads(p.read_text()) for p in self.root.glob("vm-*")])
        if args[0] == "inspect":
            path = self.root / ("vm-" + args[1])
            return result([json.loads(path.read_text())]) if path.exists() else missing("container", args[1])
        if args[0] == "create":
            flags, target = getopt.getopt(args[1:], "", [
                "name=", "label=", "platform=", "init", "entrypoint=", "mount=", "workdir=",
                "network=", "dns=", "cap-add=", "user=", "volume=", "ssh", "read-only-path=",
            ])
            stage, idle = target
            labels = dict(value.split("=", 1) for flag, value in flags if flag == "--label")
            volumes = [value for flag, value in flags if flag == "--volume"]
            binds = [value for flag, value in flags if flag == "--mount"]
            fields = {flag: value for flag, value in flags if flag not in ("--label", "--mount", "--volume")}
            assert len(fields) + len(labels) + len(volumes) + len(binds) == len(flags)
            assert fields["--platform"] == "linux/arm64"
            assert fields.get("--network") == "none"
            assert fields.get("--dns") == "192.168.127.1"
            assert fields.get("--cap-add") == "NET_ADMIN"
            assert binds[0] == "type=bind,source=.,target=/workspace"
            mounts = []
            for volume in volumes:
                source, destination, *mode = volume.split(":")
                assert mode == ([] if destination in self.writable_files else ["ro"])
                mounts.append({"type": {"virtiofs": {}}, "source": source, "destination": destination, "options": mode})
            for bind in binds:
                kind, source, target, *mode = bind.split(",")
                assert kind == "type=bind" and source.startswith("source=") and target.startswith("target=")
                assert mode in ([], ["readonly"])
                path = Path(options["cwd"]) / source.removeprefix("source=")
                mounts.append({"type": {"virtiofs": {}}, "source": str(path.resolve()),
                               "destination": target.removeprefix("target="), "options": ["ro"] if mode else []})
            assert len({mount["destination"] for mount in mounts}) == len(mounts)
            name = fields["--name"]
            assert not name.startswith(("sbx-p-", "sbx-r-"))
            assert fields["--user"] == "sandbox"
            image_row = json.loads(tag(stage).read_text())
            source = image_row["configuration"]
            process = {
                "executable": fields["--entrypoint"], "arguments": [idle], "terminal": False,
                "workingDirectory": fields["--workdir"], "user": {"raw": {"userString": fields.get("--user", "sandbox")}},
                "environment": image_row["variants"][0]["config"]["config"]["Env"],
            }
            config = {
                "id": name, "labels": labels, "useInit": "--init" in args, "initProcess": process,
                "platform": {"os": "linux", "architecture": "arm64"}, "readOnly": False,
                "ssh": "--ssh" in fields, "publishedSockets": [], "publishedPorts": [],
                "networks": [], "capAdd": ["CAP_NET_ADMIN"], "capDrop": [],
                "dns": {"nameservers": ["192.168.127.1"], "options": [], "searchDomains": []},
                "image": {"reference": source["name"], "descriptor": source["descriptor"]},
                "mounts": mounts,
                "readonlyPaths": [value for flag, value in flags if flag == "--read-only-path"],
            }
            with (self.root / ("vm-" + name)).open("x") as file:
                json.dump({"id": name, "configuration": config, "status": {"state": "stopped", "networks": []}}, file)
            return result(name)
        if args[:2] == ["delete", "--force"]:
            name = args[2]
            assert not name.startswith(("sbx-p-", "sbx-r-"))
            (self.root / ("vm-" + name)).unlink()
            (self.root / ("network-" + name)).unlink(missing_ok=True)
            return result(name)
        if args[0] in ("start", "stop", "delete"):
            action, name = args
            path = self.root / ("vm-" + name)
            row = json.loads(path.read_text())
            assert row["status"]["state"] == ("running" if action == "stop" else "stopped")
            if action == "stop" and self.failed_stop_state is not None:
                row["status"]["state"] = self.failed_stop_state
                path.write_text(json.dumps(row))
                return subprocess.CompletedProcess(command, 9)
            if action == "stop":
                (self.root / ("network-" + name)).unlink(missing_ok=True)
            if action == "delete":
                path.unlink()
            else:
                row["status"]["state"] = "running" if action == "start" else "stopped"
                path.write_text(json.dumps(row))
            return result(name)
        if args[0] == "exec" and args[1] in ("--user", "--workdir"):
            flags, (name, *target) = getopt.getopt(args[1:], "", ["workdir=", "user="])
            assert dict(flags) == {"--workdir": "/", "--user": "0:0"}
            row = json.loads((self.root / ("vm-" + name)).read_text())
            assert row["configuration"]["ssh"] and row["status"]["state"] == "running"
            return result(None)
        if args[:2] == ["exec", "-it"]:
            flags, (name, *target) = getopt.getopt(args[2:], "", ["env="])
            row = json.loads((self.root / ("vm-" + name)).read_text())
            assert row["status"]["state"] == "running"
            assert target[:3] == ["/usr/bin/setpriv", "--no-new-privs", "--"]
            guest_command = target[3:]
            status = self.status
            if self.on_guest:
                entries = row["configuration"]["initProcess"]["environment"]
                environment = dict(entry.split("=", 1) for entry in entries)
                # Apple appends --env entries; a dict would silently resolve duplicates.
                for _, key in flags:
                    assert key not in environment, f"duplicate environment variable: {key}"
                    environment[key] = options["env"][key]
                status = self.on_guest(guest_command, environment)
            else:
                assert not flags
                stage = row["configuration"]["image"]["reference"].removeprefix("docker.io/")
                assert guest_command == json.loads(tag(stage).read_text())["variants"][0]["config"]["config"]["Cmd"]
            return subprocess.CompletedProcess(command, status)
        if args[0] == "exec" and args[-1] == "/proc/self/mountinfo":
            row = json.loads((self.root / ("vm-" + args[1])).read_text())
            assert row["status"]["state"] == "running"
            if self.mountinfo is None:
                return subprocess.CompletedProcess(command, 1, b"", b"failed")
            data = self.mountinfo
            for mount in row["configuration"]["mounts"]:
                target = mount["destination"]
                if target not in ("/workspace", "/run/sbx-data") and target not in self.mount_modes:
                    access = "ro" if mount["options"] else "rw"
                    data += f"54 47 0:29 /share {target} {access} - virtiofs virtiofs rw\n".encode()
            return subprocess.CompletedProcess(command, 0, data, b"")
        if args[0] == "exec" and args[-2] == "mount type":
            assert args[-3] == 'exec /usr/bin/stat --printf=%f -- "$1"'
            row = json.loads((self.root / ("vm-" + args[1])).read_text())
            source, = [Path(m["source"]) for m in row["configuration"]["mounts"] if m["destination"] == args[-1]]
            mode = self.mount_modes.get(args[-1], b"8180" if source.is_file() else b"41ed")
            return subprocess.CompletedProcess(command, 0, mode, b"")
        raise AssertionError(args)


def run_cli():
    # Image helper processes import Container without running the CLI.
    from unittest.mock import patch

    import sbx

    runtime = Container()
    runtime.status = int(os.environ.get("STATUS", 0))
    runtime.transport = int(os.environ.get("TRANSPORT", 0))
    if "NO_STATUS" in os.environ:
        runtime.receipt = b"unknown"

    def before(args):
        if args[0] in os.environ.get("WAIT", "").split() and (args[0] != "exec" or args[1] == "-it"):
            marker = runtime.root / os.environ.get("NAME", args[0])
            marker.touch()
            deadline = time.monotonic() + 6
            while marker.exists():
                if time.monotonic() > deadline:
                    raise TimeoutError(marker)
                time.sleep(0.01)
        if args[:2] == ["exec", "-it"] and os.isatty(0):
            tty.setraw(0)
            os.set_blocking(0, False)

    project_lock = os.environ.get("OBSERVE_PROJECT_LOCK")
    flock = fcntl.flock

    def observe_contention(fd, operation):
        # Signal a real conflict without turning a nonblocking request into a wait.
        if os.path.samefile(fd, project_lock):
            try:
                return flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                (runtime.root / "contended").touch()
                if operation & fcntl.LOCK_NB:
                    raise
        return flock(fd, operation)

    runtime.before = before
    runtime.after_guest = lambda: before(["guest"])
    missing_tool = os.environ.get("MISSING_TOOL")
    with (
        runtime.tools(), patch("sbx.runtime.ownership.foreground", isolated_foreground),
        patch("fcntl.flock", observe_contention) if project_lock else nullcontext(),
        patch("shutil.which", side_effect=lambda name: None if name == missing_tool else f"/fake/{name}"),
        patch("subprocess.run", side_effect=runtime), patch("subprocess.Popen", runtime.client),
    ):
        sys.exit(sbx.main())
