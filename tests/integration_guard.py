"""Command boundary for the isolated, opt-in Workspace tests."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


def require(condition):
    if not condition:
        raise SystemExit("refusing an unverified integration test operation")


def check_image(container, generation):
    from sbx.image.generations import image_identity

    stage = generation["stage"]
    row, = json.loads(subprocess.check_output([container, "image", "inspect", stage],
                                             stdin=subprocess.DEVNULL, timeout=30))
    require(row["configuration"]["name"] in (stage, f"docker.io/{stage}"))
    require(image_identity(row, stage, "ubuntu") == generation["identity"])


def check_export(args, root, container, generation):
    directory = Path(os.environ["TMPDIR"])
    operations = root / "home/.sbx/state/operations"
    require(directory.parent == operations and directory.resolve(strict=True) == directory)
    parent = operations.lstat()
    require(parent.st_mode == stat.S_IFDIR | 0o700 and parent.st_uid == os.geteuid())
    info = directory.lstat()
    require(info.st_mode == stat.S_IFDIR | 0o700 and info.st_uid == os.geteuid())
    require(len(args) == 7 and args[2:5] == ["--platform", "linux/arm64", "--output"])
    require(args[5] in (str(directory / "archive.tar"), str(directory / "image.tar")))
    require(not os.path.lexists(args[5]) and args[6] == generation["stage"])
    check_image(container, generation)


def check_new(name, settings):
    require(sha256(name.encode()).hexdigest() not in settings["before"])


def pin(path, value):
    with path.open("x") as file:
        json.dump(value, file)


def private_directory(path):
    info = path.lstat()
    require(path.resolve(strict=True) == path and info.st_mode == stat.S_IFDIR | 0o700 and info.st_uid == os.geteuid())
    return [info.st_dev, info.st_ino]


def seed_vm(root, settings, create=None):
    from sbx.runtime.container import Instance
    from sbx.runtime.disk import Disk, _launch, _owner

    tools = root / "bin"
    seed = json.loads((tools / "seed").read_text())
    disk = Disk(seed["sandbox"], **seed["disk"])
    disk.verify_file()
    require(private_directory(disk.path.parent) == seed["directory"])
    marker = disk.path.with_name("seed.json")
    require(marker.lstat().st_mode == stat.S_IFREG | 0o400)
    require(json.loads(marker.read_text()) == {"sandbox": disk.sandbox, "disk": disk.identity})
    saved = tools / "seed-vm"
    request = create if create is not None else json.loads(saved.read_text())["request"]
    workspace = Path(request["workspace"])
    require(workspace.parent == Path("/tmp").resolve() and re.fullmatch(r"sbx-seed-[a-z0-9_]+", workspace.name))
    require(sha256(workspace.name.encode()).hexdigest() not in seed["before"])
    placeholder = [private_directory(workspace), private_directory(workspace / ".sbx")]
    require(os.listdir(workspace) == [".sbx"] and not os.listdir(workspace / ".sbx"))
    run = request["run"]
    vm = Instance(run["id"], run["token"], workspace, settings["generation"], run["project"])
    expected = {"sandbox": disk.sandbox, "disk": disk.identity, **_owner(vm), **_launch(vm)}
    require(request == expected and request["ssh"] is False)
    proof = {"request": expected, "placeholder": placeholder}
    if create is not None:
        check_new(vm.name, settings)
        require(not os.path.lexists(tools / vm.name))
        require(vm.inspect(settings["container"], data_disk=disk.path) is None)
        check_image(settings["container"], settings["generation"])
        pin(saved, proof)
        pin(tools / vm.name, disk.sandbox)
    else:
        require(json.loads(saved.read_text()) == proof and json.loads((tools / vm.name).read_text()) == disk.sandbox)
    return vm, disk.path, expected


def seed_runtime(action, request, root, settings):
    from sbx.runtime.disk import Disk
    from sbx.runtime.container import require_unique_keys

    tools = root / "bin"
    name = request["sandbox"]
    check_new(name, settings)
    if action == "workspace-provision":
        require(request == {"sandbox": name, "generation": settings["generation"]})
        directory = root / "home/.sbx/cache/staging" / name
        private_directory(directory.parent.parent)
        private_directory(directory.parent)
        identity = private_directory(directory)
        require(not os.listdir(directory) and not os.path.lexists(tools / "seed"))
        check_image(settings["container"], settings["generation"])
        before = [sha256(p.name.encode()).hexdigest() for p in Path("/tmp").glob("sbx-seed-*")]
    elif action == "workspace-create":
        seed_vm(root, settings, request)
    else:
        require(action in ("workspace-invoke", "workspace-inventory", "workspace-observe"))
        vm, path, expected = seed_vm(root, settings)
        operation = request["operation"]
        require(re.fullmatch("[0-9a-f]{32}", operation) and request == expected | {"operation": operation})
        require(vm.inspect(settings["container"], data_disk=path) == "running")
        if action != "workspace-inventory":
            require(json.loads((tools / (operation + ".json")).read_text()) == vm.name)
    executable = settings["runtime"]
    result = subprocess.run([executable, action], input=json.dumps(request).encode(), stdout=subprocess.PIPE)
    require(result.returncode == 0)
    if action == "workspace-provision":
        disk = Disk(name, **json.loads(result.stdout, object_pairs_hook=require_unique_keys))
        disk.verify_file()
        require(private_directory(directory) == identity)
        pin(tools / "seed", {"sandbox": name, "disk": disk.identity, "directory": identity, "before": before})
    sys.stdout.buffer.write(result.stdout)


def prepared_source(root, settings):
    from sbx.cache import Bundle, _verify, cache_directory
    from sbx.settings import open_private_directory

    seed = json.loads((root / "bin/seed").read_text())
    vm = json.loads((root / "bin/seed-vm").read_text())["request"]
    require(not os.path.lexists(vm["workspace"]))
    bundle = Bundle("builtin", {"ubuntu": settings["generation"]}, {}, None)
    with open_private_directory(root / "home/.sbx/state", check_entries=False) as state:
        with cache_directory(state, "prepared", "builtin", bundle.generation) as directory:
            info = os.fstat(directory)
            require(seed["directory"] == [info.st_dev, info.st_ino])
            disk = _verify(directory, bundle)["disk"]
    require(disk == seed["disk"] == vm["disk"] and seed["sandbox"] == vm["sandbox"])
    return {"bundle": "builtin/" + bundle.generation, "disk": disk}


def project(root, settings):
    from sbx.workspace import persistent
    from sbx.settings import open_private_directory

    workspace = root / "workspace"
    key, expected = persistent.project_identity(workspace)
    with open_private_directory(root / "home/.sbx/state", check_entries=False) as state:
        record = persistent.read_project(state, key)
    require(record is not None)
    instance = record["instance"]
    require(instance["project"] == expected and instance["generation"] == settings["generation"])
    require([instance["device"], instance["inode"]] == settings["workspace"])
    if not record["slots"]:
        require(record.get("phase") in ("draining", "stopping") and not record["tasks"] and not record["processes"])
    require(all(slot["image"] == "ubuntu" and slot["generation"] == settings["generation"]
                and slot["trust"] is None for slot in record["slots"].values()))
    return record


def owned_vm(root, settings, record, *, creating=False):
    from sbx.workspace import persistent

    disk = persistent.get_disk(record)
    disk.verify_file()
    require(json.loads((root / "bin" / disk.sandbox).read_text()) == [record["instance"], disk.identity])
    vm = persistent.make_instance(record)
    pin = root / "bin" / vm.name
    if creating:
        check_new(vm.name, settings)
        require(not vm.forward_agent)
        for mount in vm.mounts:
            source = Path(mount.source).resolve(strict=True)
            require(source.is_relative_to(root / "home") and not source.is_relative_to(root / "home/.sbx"))
        require(vm.inspect(settings["container"], data_disk=disk.path) is None)
    else:
        require(pin.read_text() == vm.token)
    return vm, root / "home/.sbx/runtime" / disk.sandbox / "disk.ext4"


def runtime(args, root, settings):
    from sbx.runtime.disk import Disk, _launch, _owner
    from sbx.runtime.container import require_unique_keys

    action, = args
    executable = settings["runtime"]
    if action in ("workspace-verify", "workspace-detached"):
        os.execv(executable, [executable, action])
    process = action in ("workspace-prepare", "workspace-release")
    require(process or action in ("workspace-provision", "workspace-create", "workspace-invoke", "workspace-images",
                                  "workspace-inventory", "workspace-observe", "workspace-ack"))
    raw = sys.stdin.buffer.readline((4 << 20) + 2) if process else sys.stdin.buffer.read((4 << 20) + 1)
    require(0 < len(raw) <= (4 << 20) + int(process) and (not process or raw.endswith(b"\n")))
    request = json.loads(raw, object_pairs_hook=require_unique_keys)
    if action == "workspace-images":
        generation = settings["generation"]
        require(request == {"sandbox": request["sandbox"], "generation": generation, "workload": generation})
        require(re.fullmatch("sbx-[ps]-[0-9a-f]{32}", request["sandbox"]))
        check_new(request["sandbox"], settings)
        result = subprocess.run([executable, action], input=json.dumps(request).encode(), stdout=subprocess.PIPE)
        sys.stdout.buffer.write(result.stdout)
        raise SystemExit(result.returncode)
    if re.fullmatch("sbx-s-[0-9a-f]{32}", request["sandbox"]):
        return seed_runtime(action, request, root, settings)
    record = project(root, settings)
    name = record["instance"]["id"]
    expected = {"sandbox": name, "generation": settings["generation"]}
    intent = (record["intent"] or {}).get("operation")
    if action == "workspace-provision":
        check_new(name, settings)
        expected["source"] = prepared_source(root, settings)
        require(intent == "provision" and request == expected)
        directory = root / "home/.sbx/runtime"
        if os.path.lexists(directory):
            info = directory.lstat()
            require(info.st_mode == stat.S_IFDIR | 0o700 and info.st_uid == os.geteuid())
        require(not os.path.lexists(root / "bin" / name) and not os.path.lexists(directory / name))
        check_image(settings["container"], settings["generation"])
    else:
        creating = action == "workspace-create"
        vm, path = owned_vm(root, settings, record, creating=creating)
        expected.update(disk=record["disk"], **_owner(vm), **_launch(vm))
        if creating:
            require(intent == "create")
            check_image(settings["container"], settings["generation"])
        else:
            require(re.fullmatch("[0-9a-f]{32}", request["operation"]))
            expected.update(operation=request["operation"])
            require(vm.inspect(settings["container"], data_disk=path) == "running")
            if process:
                pending = record["intent"]
                require(intent == action.removeprefix("workspace-") and pending["id"] == request["operation"])
                body = request["request"]
                require(body["action"] == intent and body["generation"] == vm.name[6:])
                require(all(body[key] == pending[key] for key in ("container", "process")))
                expected.update(request=body)
        require(request == expected)
        if creating:
            with (root / "bin" / vm.name).open("x") as file:
                file.write(vm.token)
    if process:
        from sbx.runtime.workspace import _exchange

        def permit():
            print("ready", flush=True)
            require(sys.stdin.buffer.read(8) == b"invoke\n")

        sys.stdout.buffer.write(_exchange([executable, action], raw[:-1], permit))
        return
    result = subprocess.run([executable, action], input=json.dumps(expected).encode(), stdout=subprocess.PIPE)
    if result.returncode:
        raise SystemExit(1)
    if action == "workspace-provision":
        disk = Disk(name, **json.loads(result.stdout, object_pairs_hook=require_unique_keys))
        disk.verify_file()
        with (root / "bin" / name).open("x") as file:
            json.dump([record["instance"], disk.identity], file)
    sys.stdout.buffer.write(result.stdout)


def seed_upload(args, root, settings, vm):
    from sbx.runtime.container import require_unique_keys
    from sbx.runtime.workspace import _CREATE_TOOLS, _INSTALL, _UPLOAD

    require(args[:12] == ["exec", "-i", "--user", "0:0", "--workdir", "/", vm.name,
                          "/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "/bin/sh", "-ceu"])
    script, shell, *fields = args[12:]
    require(shell == "sh")
    tools = root / "bin"
    if script == _CREATE_TOOLS:
        require(not fields)
    elif script == _INSTALL:
        target, size, digest = fields
        name = Path(target).name
        require(name in ("sbx-guest", "containerd", "containerd-shim-runc-v2", "runc"))
        require(target == "/opt/sbx/" + name)
        tool = tools / name
        require(os.path.samestat(tool.lstat(), os.fstat(0)) and size == str(tool.stat().st_size))
        require(digest == sha256(tool.read_bytes()).hexdigest())
    else:
        require(script == _UPLOAD)
        target, size = fields
        match = re.fullmatch(r"/opt/sbx/([0-9a-f]{32})\.(tar|json)", target)
        require(match)
        operation, extension = match.groups()
        if extension == "tar":
            info = os.fstat(0)
            require(size == str(info.st_size) and stat.S_ISREG(info.st_mode) and os.lseek(0, 0, os.SEEK_CUR) == 0)
            exported = json.loads((tools / "export").read_text())
            require(exported == [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns])
            pin(tools / (operation + ".tar"), vm.name)
        else:
            data = sys.stdin.buffer.read((1 << 20) + 1)
            require(len(data) <= 1 << 20 and size == str(len(data)))
            body = json.loads(data, object_pairs_hook=require_unique_keys)
            action = body["action"]
            require(action in ("bootstrap", "prepare-image", "shutdown"))
            expected = {"action": action, "generation": vm.name[6:]}
            if action == "bootstrap":
                require(body.get("seed") is True and body.get("ssh") is False)
                expected.update(seed=True, mounts=[], ssh=False)
            if action == "prepare-image":
                require(json.loads((tools / (operation + ".tar")).read_text()) == vm.name)
                expected.update(identity=settings["generation"]["identity"])
            require(body == expected)
            pin(tools / (operation + ".json"), vm.name)
            raise SystemExit(subprocess.run([settings["container"], *args], input=data).returncode)


def check_mutation(args, root, settings):
    action, *target = args
    if action == "exec":
        if target[:1] in (["-i"], ["-it"]):
            target = target[1:]
            if target[:4] in (["--user", "0:0", "--workdir", "/"], ["--workdir", "/", "--user", "65534:65534"]):
                target = target[4:]
        name = target[0]
    else:
        name = target[-1]
    require(re.fullmatch("sbx-r-[0-9a-f]{32}", name))
    saved = root / "bin/seed-vm"
    if saved.exists() and json.loads(saved.read_text())["request"]["run"]["id"] == name:
        vm, path, _ = seed_vm(root, settings)
        require(vm.name == name)
        expected = "stopped" if action in ("start", "delete") else "running"
        require(vm.inspect(settings["container"], data_disk=path) == expected)
        if action == "exec":
            return seed_upload(args, root, settings, vm)
        require(args == [action, name])
        return
    record = project(root, settings)
    require(record["run_id"] == name)
    vm, path = owned_vm(root, settings, record)
    if action != "exec":
        require(args == [action, name] and (record["intent"] or {}).get("operation") == action)
    expected = "stopped" if action in ("start", "delete") else "running"
    require(vm.inspect(settings["container"], data_disk=path) == expected)


def main(tool, args):
    root = tool.parent.parent
    settings = json.loads(tool.with_name("guard.json").read_text())
    container = Path(settings["container"])
    require(Path.home() == root / "home")
    identity = (root / "workspace").lstat()
    require([identity.st_dev, identity.st_ino] == settings["workspace"])
    if tool.name == "sbx-runtime":
        return runtime(args, root, settings)
    if args[:2] == ["image", "save"]:
        check_export(args, root, container, settings["generation"])
        output = Path(args[5])
        if output.name == "image.tar":
            result = subprocess.run([container, *args])
            if not result.returncode and output.exists():
                info = output.lstat()
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid())
                pin(root / "bin/export", [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns])
            raise SystemExit(result.returncode)
    elif args[0] in ("start", "exec", "stop", "delete"):
        check_mutation(args, root, settings)
    else:
        require(args[:2] in (["system", "status"], ["image", "inspect"], ["image", "list"])
                or args[0] in ("list", "inspect"))
    os.execv(container, [container, *args])


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2:])
