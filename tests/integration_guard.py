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
    state = root / "home/.sbx/state"
    require(directory.parent == state and directory.resolve(strict=True) == directory)
    info = directory.lstat()
    require(info.st_mode == stat.S_IFDIR | 0o700 and info.st_uid == os.geteuid())
    require(len(args) == 7 and args[2:5] == ["--platform", "linux/arm64", "--output"])
    require(args[5] in (str(directory / "archive.tar"), str(directory / "image.tar")))
    require(not os.path.lexists(args[5]) and args[6] == generation["stage"])
    check_image(container, generation)


def check_new(name, settings):
    require(sha256(name.encode()).hexdigest() not in settings["before"])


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
    require(record["slots"] and all(slot["image"] == "ubuntu" and slot["generation"] == settings["generation"]
                                    and slot["trust"] is None for slot in record["slots"].values()))
    return record


def owned_vm(root, settings, record, *, creating=False):
    from sbx.workspace import persistent

    disk = persistent.get_disk(record)
    disk.verify_file()
    require(json.loads((root / "bin/disk").read_text()) == [record["instance"], disk.identity])
    vm = persistent.make_instance(record)
    pin = root / "bin" / vm.name
    if creating:
        check_new(vm.name, settings)
        require(not vm.forward_agent)
        for mount in vm.mounts:
            source = Path(mount.source).resolve(strict=True)
            require(source.is_relative_to(root / "home") and not source.is_relative_to(root / "home/.sbx"))
        require(vm.inspect(settings["container"]) is None)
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
        require(re.fullmatch("sbx-p-[0-9a-f]{32}", request["sandbox"]))
        result = subprocess.run([executable, action], input=json.dumps(request).encode(), stdout=subprocess.PIPE)
        sys.stdout.buffer.write(result.stdout)
        raise SystemExit(result.returncode)
    record = project(root, settings)
    name = record["instance"]["id"]
    expected = {"sandbox": name, "generation": settings["generation"]}
    intent = (record["intent"] or {}).get("operation")
    if action == "workspace-provision":
        check_new(name, settings)
        require(intent == "provision" and request == expected)
        directory = root / "home/.sbx/runtime"
        if os.path.lexists(directory):
            info = directory.lstat()
            require(info.st_mode == stat.S_IFDIR | 0o700 and info.st_uid == os.geteuid())
        require(not os.path.lexists(root / "bin/disk") and not os.path.lexists(directory / name))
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
            require(vm.inspect(settings["container"], for_launch=True, data_disk=path) == "running")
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
        with (root / "bin/disk").open("x") as file:
            json.dump([record["instance"], disk.identity], file)
    sys.stdout.buffer.write(result.stdout)


def disposable(args, root, settings):
    from sbx.runtime.container import Instance

    name, label = args[3], args[5]
    require(re.fullmatch("sbx-[0-9a-f]{32}", name) and re.fullmatch(r"sbx\.instance=[0-9a-f]{32}", label))
    check_new(name, settings)
    skill = root / "home/content"
    mounts = []
    if skill.exists():
        require(skill.is_dir() and skill.resolve() == skill)
        mounts = ["--mount", f"type=bind,source={skill},target=/home/sandbox/.claude/skills/example,readonly"]
    require(Path.cwd() == root / "workspace" and args == [
        "create", "--init", "--name", name, "--label", label, "--user", "sandbox", "--platform", "linux/arm64",
        "--network", "none", "--dns", "192.168.127.1", "--cap-add", "NET_ADMIN", "--mount",
        "type=bind,source=.,target=/workspace", "--read-only-path", "/workspace/.sbx", *mounts, "--workdir", "/workspace",
        "--entrypoint", "/usr/bin/sleep", settings["generation"]["stage"], "infinity",
    ])
    check_image(settings["container"], settings["generation"])
    token = label.split("=")[1]
    require(Instance(name, token, Path.cwd(), settings["generation"]).inspect(settings["container"]) is None)
    with (root / "bin" / name).open("x") as file:
        json.dump([token, bool(mounts)], file)


def check_mutation(args, root, settings):
    from sbx.runtime.container import BindMount, Instance

    action, *target = args
    if action == "exec":
        if target[:2] == ["--user", "sandbox"]:
            target = target[2:]
        elif target[:1] in (["-i"], ["-it"]):
            target = target[1:]
            if target[:4] in (["--user", "0:0", "--workdir", "/"], ["--workdir", "/", "--user", "65534:65534"]):
                target = target[4:]
        name = target[0]
    else:
        name = target[-1]
    if re.fullmatch("sbx-[0-9a-f]{32}", name):
        token, has_skill = json.loads((root / "bin" / name).read_text())
        mounts = (BindMount(str(root / "home/content"), "/home/sandbox/.claude/skills/example", "directory"),) if has_skill else ()
        vm = Instance(name, token, root / "workspace", settings["generation"], mounts=mounts)
        require(action == "exec" or args in (["start", name], ["delete", "--force", name]))
        status = vm.inspect(settings["container"], for_launch=True)
        require(status in ("running", "stopped") if action == "delete" else status == (
            "stopped" if action == "start" else "running"))
        return
    require(re.fullmatch("sbx-r-[0-9a-f]{32}", name))
    record = project(root, settings)
    require(record["run_id"] == name)
    vm, path = owned_vm(root, settings, record)
    if action != "exec":
        require(args == [action, name] and (record["intent"] or {}).get("operation") == action)
    expected = "stopped" if action in ("start", "delete") else "running"
    require(vm.inspect(settings["container"], for_launch=True, data_disk=path) == expected)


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
    elif args[0] == "create":
        disposable(args, root, settings)
    elif args[0] in ("start", "exec", "stop", "delete"):
        check_mutation(args, root, settings)
    else:
        require(args[:2] in (["system", "status"], ["image", "inspect"], ["image", "list"])
                or args[0] in ("list", "inspect"))
    os.execv(container, [container, *args])


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2:])
