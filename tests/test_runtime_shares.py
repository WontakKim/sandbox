import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from sbx.runtime.container import BindMount, Instance


CONTAINER = Path("/fake/container")
GENERATION = {"stage": "sbx/ubuntu:test", "identity": {"index": "sha256:" + "a" * 64}}
WORKSPACE = {"type": {"virtiofs": {}}, "source": "/project,readonly", "destination": "/workspace", "options": []}
HOSTS = {"type": {"virtiofs": {}}, "source": "/private/test data/known_hosts",
         "destination": "/home/sandbox/.ssh/known_hosts", "options": ["ro"]}


def inspection(mounts, *, ssh=False, state="stopped"):
    # Apple Container 1.8 inspect, omitting unrelated resources.
    return {
        "id": "vm", "status": {"state": state, "networks": []},
        "configuration": {
            "id": "vm", "labels": {"sbx.instance": "token"}, "useInit": True,
            "networks": [], "capAdd": ["CAP_NET_ADMIN"], "capDrop": [],
            "dns": {"nameservers": ["192.168.127.1"], "options": [], "searchDomains": []},
            "image": {"reference": "docker.io/sbx/ubuntu:test", "descriptor": {"digest": "sha256:" + "a" * 64}},
            "platform": {"os": "linux", "architecture": "arm64"},
            "initProcess": {
                "executable": "/usr/bin/sleep", "arguments": ["infinity"], "workingDirectory": "/workspace",
                "user": {"raw": {"userString": "sandbox"}}, "terminal": False,
                "environment": ["PATH=/usr/bin", "HOME=/home/sandbox"],
            },
            "mounts": mounts, "ssh": ssh, "publishedSockets": [], "publishedPorts": [], "readOnly": False,
            "readonlyPaths": ["/proc/bus", "/proc/fs", "/proc/irq", "/proc/sys", "/proc/sysrq-trigger", "/workspace/.sbx"],
        },
    }


def inspected(row):
    return subprocess.CompletedProcess([], 0, json.dumps([row]).encode())


class RuntimeSharesTests(unittest.TestCase):
    def setUp(self):
        self.run_command = self.enterContext(patch("subprocess.run"))

    def create(self, instance, row):
        self.run_command.side_effect = [subprocess.CompletedProcess([], 0), inspected(row)]
        instance.create(CONTAINER)
        create, inspect = self.run_command.call_args_list
        self.assertEqual(create.args[0][:2], [CONTAINER, "create"])
        self.assertEqual(create.kwargs["cwd"], Path("/project,readonly"))
        self.assertEqual(inspect.args[0], [CONTAINER, "inspect", "vm"])
        return create.args[0]

    def test_workspace_settings_use_read_only_path_inside_writable_mount(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION)
        args = self.create(instance, inspection([WORKSPACE]))
        self.assertEqual([args[i + 1] for i, flag in enumerate(args) if flag == "--read-only-path"],
                         ["/workspace/.sbx"])

    def test_workspace_settings_must_be_declared_on_the_created_container(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION)
        for paths in ([], "/workspace/.sbx", ["/workspace/.sbx/config.yaml"], ["/workspace/.sbx", "/workspace"]):
            row = inspection([WORKSPACE])
            row["configuration"]["readonlyPaths"] = paths
            self.run_command.side_effect = [subprocess.CompletedProcess([], 0), inspected(row)]
            with self.subTest(paths=paths):
                with self.assertRaisesRegex(SystemExit, r"\.sbx") as error:
                    instance.create(CONTAINER)
                self.assertNotIn("sbx ls", str(error.exception))

    def test_file_volume_precedes_workspace_in_inspect(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, mounts=(
            BindMount("/private/test data/known_hosts", "/home/sandbox/.ssh/known_hosts", "file"),
        ))
        args = self.create(instance, inspection([HOSTS, WORKSPACE]))
        self.assertEqual(args.count("--volume"), 1)
        self.assertEqual(args[args.index("--volume") + 1], "/private/test data/known_hosts:/home/sandbox/.ssh/known_hosts:ro")
        self.assertEqual(args.count("--mount"), 1)
        self.assertEqual(args[args.index("--mount") + 1], "type=bind,source=.,target=/workspace")
        self.assertNotIn("--ssh", args)

    def test_selected_skill_is_read_only_and_follows_volumes_and_workspace_in_inspect(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, mounts=(
            BindMount("/skill", "/home/sandbox/.claude/skills/example", "directory"),
            BindMount("/private/test data/known_hosts", "/home/sandbox/.ssh/known_hosts", "file"),
            BindMount("/settings", "/home/sandbox/.claude/settings.json", "file"),
        ))
        settings = {"type": {"virtiofs": {}}, "source": "/settings",
                    "destination": "/home/sandbox/.claude/settings.json", "options": ["ro"]}
        skill = {"type": {"virtiofs": {}}, "source": "/skill",
                 "destination": "/home/sandbox/.claude/skills/example", "options": ["ro"]}
        args = self.create(instance, inspection([HOSTS, settings, WORKSPACE, skill]))
        self.assertEqual([args[i + 1] for i, flag in enumerate(args) if flag == "--volume"], [
            "/private/test data/known_hosts:/home/sandbox/.ssh/known_hosts:ro",
            "/settings:/home/sandbox/.claude/settings.json:ro",
        ])
        self.assertEqual([args[i + 1] for i, flag in enumerate(args) if flag == "--mount"], [
            "type=bind,source=.,target=/workspace",
            "type=bind,source=/skill,target=/home/sandbox/.claude/skills/example,readonly",
        ])

    def test_only_the_explicit_transcript_bucket_can_be_writable(self):
        bucket = "/home/sandbox/.claude/projects/-workspace"
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, mounts=(
            BindMount("/bucket", bucket, "transcripts"),
        ))
        project = {"type": {"virtiofs": {}}, "source": "/bucket", "destination": bucket, "options": []}
        args = self.create(instance, inspection([WORKSPACE, project]))
        self.assertEqual([args[i + 1] for i, flag in enumerate(args) if flag == "--mount"], [
            "type=bind,source=.,target=/workspace",
            "type=bind,source=/bucket,target=/home/sandbox/.claude/projects/-workspace",
        ])

    def test_rejects_other_writable_destinations_and_unknown_kinds(self):
        for destination, kind in [
            (".claude/projects", "transcripts"), (".claude/projects/-other", "transcripts"),
            (".agents/skills/tool", "transcripts"), (".ssh/known_hosts", "rw"),
        ]:
            with self.subTest(destination=destination, kind=kind), self.assertRaises(ValueError):
                BindMount("/bucket", f"/home/sandbox/{destination}", kind)

    def test_rejects_ambiguous_paths_and_container_option_injection(self):
        for kind, target in [("file", ".ssh/known_hosts"), ("directory", ".agents/skills/example")]:
            destination = f"/home/sandbox/{target}"
            for path in [".", "/", "//other", "/host/../secret", "/bad\x00name", "/name\n", "/name:rw",
                         "/name,readonly", "/name=alias", "/name "]:
                with self.subTest(source=path, kind=kind), self.assertRaises(ValueError):
                    BindMount(path, destination, kind)
            for path in ["/workspace", "/home/sandbox", "/home/sandbox2/file", "/home/sandbox/../root",
                         destination + ":rw", destination + ",source=/", destination + "//other", destination + "/."]:
                with self.subTest(destination=path, kind=kind), self.assertRaises(ValueError):
                    BindMount("/source", path, kind)

    def test_read_only_grants_cannot_target_whole_parent_trees(self):
        BindMount("/skill", "/home/sandbox/.agents/skills/example", "directory")
        for directory in [".ssh", ".codex", ".claude", ".agents", ".claude/skills", ".agents/skills", ".claude/projects"]:
            with self.subTest(directory=directory), self.assertRaises(ValueError):
                BindMount("/source", f"/home/sandbox/{directory}", "directory")

    def test_disallows_unmanaged_or_overlapping_mounts(self):
        parent = BindMount("/skill", "/home/sandbox/.claude/skills/demo", "directory")
        child = BindMount("/other", "/home/sandbox/.claude/skills/demo/SKILL.md", "file")
        for mounts in [(parent, parent), (child, parent), (parent, child)]:
            with self.subTest(mounts=mounts), self.assertRaises(ValueError):
                Instance("vm", "token", Path("/project"), GENERATION, mounts=mounts)
        with self.assertRaises(ValueError):
            Instance("vm", "token", Path("/project"), None, mounts=(parent,))
        self.run_command.assert_not_called()

    def test_grants_cannot_change_after_admission(self):
        mounts = []
        try:
            instance = Instance("vm", "token", Path("/project"), None, mounts=mounts)
        except ValueError:
            return
        mounts.append(BindMount("/skill", "/home/sandbox/.agents/skills/tool", "directory"))
        self.assertFalse(instance.mounts)

    def test_inspect_rejects_mount_drift_even_outside_launch(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, mounts=(
            BindMount("/private/test data/known_hosts", "/home/sandbox/.ssh/known_hosts", "file"),
        ))
        for mounts in [
            [WORKSPACE], [WORKSPACE, HOSTS], [HOSTS, WORKSPACE, HOSTS],
            [HOSTS | {"source": "/private"}, WORKSPACE], [HOSTS | {"destination": "/home/sandbox"}, WORKSPACE],
            [HOSTS | {"type": {"volume": {}}}, WORKSPACE], [HOSTS | {"options": []}, WORKSPACE],
            [HOSTS | {"options": ["ro", "rw"]}, WORKSPACE], [HOSTS, WORKSPACE | {"options": ["ro"]}],
        ]:
            self.run_command.return_value = inspected(inspection(mounts))
            with self.subTest(mounts=mounts), self.assertRaisesRegex(SystemExit, "cannot verify"):
                instance.inspect(CONTAINER)

    def test_agent_requires_an_explicit_managed_grant(self):
        for generation, flag in [(None, True), (GENERATION, 1), (GENERATION, "false")]:
            with self.subTest(generation=generation, flag=flag), self.assertRaises(ValueError):
                Instance("vm", "token", Path("/project"), generation, forward_agent=flag)
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, forward_agent=True)
        args = self.create(instance, inspection([WORKSPACE], ssh=True))
        self.assertEqual(args.count("--ssh"), 1)
        self.assertNotIn("--volume", args)
        self.assertEqual(args.count("--mount"), 1)

    def test_agent_permission_does_not_allow_additional_grants_or_drift(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, forward_agent=True)
        for change in [{"ssh": False}, {"ssh": 1}, {"publishedSockets": [{}]}, {"publishedPorts": [{}]},
                       {"mounts": [HOSTS, WORKSPACE]}]:
            row = inspection([WORKSPACE], ssh=True, state="running")
            row["configuration"].update(change)
            self.run_command.return_value = inspected(row)
            with self.subTest(change=change), self.assertRaisesRegex(SystemExit, "cannot verify"):
                instance.inspect(CONTAINER, for_launch=True)

    def test_preparation_never_executes_without_a_verified_running_forwarder(self):
        Instance("vm", "token", Path("/project"), GENERATION).prepare_ssh_agent(CONTAINER)
        self.run_command.assert_not_called()
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, forward_agent=True)
        for state, forwarded in [("stopped", True), ("running", False)]:
            self.run_command.return_value = inspected(inspection([WORKSPACE], ssh=forwarded, state=state))
            with self.subTest(state=state, forwarded=forwarded), self.assertRaises(SystemExit):
                instance.prepare_ssh_agent(CONTAINER)
        for call in self.run_command.call_args_list:
            self.assertEqual(call.args[0], [CONTAINER, "inspect", "vm"])

    def test_only_fixed_guest_argv_runs_as_root_outside_the_workspace(self):
        commands = []
        for source in ["/first", "/other/$(hostname) files"]:
            instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, mounts=(
                BindMount(source, "/home/sandbox/.ssh/known_hosts", "file"),
            ), forward_agent=True)
            row = inspection([HOSTS | {"source": source}, WORKSPACE], ssh=True, state="running")
            self.run_command.side_effect = [inspected(row), subprocess.CompletedProcess([], 0)]
            instance.prepare_ssh_agent(CONTAINER)
            args = self.run_command.call_args.args[0]
            self.assertEqual(args[:2], [CONTAINER, "exec"])
            self.assertEqual(args[args.index("--workdir") + 1], "/")
            self.assertIn(args[args.index("--user") + 1], ("root", "0:0"))
            commands.append(args[args.index("vm") + 1:])
        self.assertEqual(*commands)

    def test_guest_agent_failure_aborts_launch(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, forward_agent=True)
        row = inspection([WORKSPACE], ssh=True, state="running")
        self.run_command.side_effect = [inspected(row), subprocess.CompletedProcess([], 1)]
        with self.assertRaises(SystemExit):
            instance.prepare_ssh_agent(CONTAINER)
        command = self.run_command.call_args
        self.assertEqual(command.args[0][:2], [CONTAINER, "exec"])
        self.assertIn("vm", command.args[0])
        self.assertFalse(command.kwargs.get("shell"))
        self.assertEqual(command.kwargs["stdin"], subprocess.DEVNULL)
