from dataclasses import replace
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from sbx.runtime.container import BindMount, Instance, validate_share_runtime
from sbx.workspace.persistent import make_instance, share_record
from sbx.workspace.shares import ShareGrant, Shares
from sbx.workspace.verification import verify_guest_mounts
from workspace_runtime import MOUNTINFO


CONTAINER = Path("/fake/container")
DISK = Path("/private/disk.ext4")
GENERATION = {"stage": "sbx/ubuntu:test", "identity": {"index": "sha256:" + "a" * 64, "command": ["/bin/bash"]}}
WORKSPACE = {"type": {"virtiofs": {}}, "source": "/project,readonly", "destination": "/workspace", "options": []}
HOSTS = {"type": {"virtiofs": {}}, "source": "/private/test data/known_hosts",
         "destination": "/home/sandbox/.ssh/known_hosts", "options": ["ro"]}


def managed_inspection(mounts, **kwargs):
    row = inspection(mounts, **kwargs)
    config = row["configuration"]
    config["labels"]["sbx.project"] = "project"
    config["platform"]["variant"] = "v8"
    config["initProcess"]["environment"] = [
        "HOME=/home/sandbox", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    ]
    config["mounts"] = [*mounts, {
        "type": {"block": {"format": "ext4", "cache": {"on": {}}, "sync": {"fsync": {}}}},
        "source": str(DISK), "destination": "/run/sbx-data", "options": [],
    }]
    return row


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

    def assert_inspected(self, instance, row):
        self.run_command.return_value = inspected(row)
        self.assertEqual(instance.inspect(CONTAINER, data_disk=DISK), row["status"]["state"])
        self.run_command.assert_called_once()
        self.assertEqual(self.run_command.call_args.args[0], [CONTAINER, "inspect", "vm"])

    def test_retained_mount_records_bind_sources_and_access_without_reopening_files(self):
        known = BindMount("/missing/.ssh/known_hosts", "/home/sandbox/.ssh/known_hosts", "file")
        history = BindMount("/missing/bucket", "/home/sandbox/.claude/projects/-workspace", "transcripts")
        builtins = Shares((known, history), ((1, 2), (3, 4)))
        for access in (None, False, True):
            selected = builtins
            if access is not None:
                data = BindMount("/missing/data", "/home/sandbox/data", "file", writable=access)
                selected = Shares((*builtins.mounts, data), (*builtins.mount_ids, (5, 6)),
                                  additional_sources=("~/data",), additional_hops=(((7, 8), (9, 10)),))
            with self.subTest(access=access):
                saved = {"instance": {"id": "disk", "generation": GENERATION, "project": {"workspace": "/project"}},
                         "disk": {"device": 1, "inode": 4}, "run_id": "vm", "use_config": True,
                         "shares": share_record(selected)}
                instance = make_instance(json.loads(json.dumps(saved)))
                self.assertEqual(instance.mounts, selected.mounts)
                self.assertFalse(instance.forward_agent)
                self.assertFalse(instance.mounts[0].is_writable)
                self.assertTrue(instance.mounts[1].is_writable)
                if access is not None:
                    self.assertIs(instance.mounts[2].is_writable, access)

    def test_retained_grants_require_review_of_replaced_roots_and_routes(self):
        from sbx.workspace.persistent import replacement_grants, source_identities

        known = BindMount("/host/.ssh/known_hosts", "/home/sandbox/.ssh/known_hosts", "file")
        data = BindMount("/host/data", "/mnt/data", "file", writable=False)
        hops = ((1, 1), (1, 2), (1, 3))
        selected = Shares((known, data), ((1, 4), (1, 5)), additional_sources=("~/link",),
                          additional_hops=(hops,), builtin_hops=((),))
        record = source_identities(selected)
        self.assertEqual(replacement_grants(record, selected), ())
        changed = replace(selected, mount_ids=((1, 4), (1, 6)))
        self.assertEqual(replacement_grants(record, changed), (ShareGrant("~/link", data, (1, 6), hops),))
        for stale in (
            replace(selected, mount_ids=((1, 7), (1, 5))),
            replace(selected, additional_sources=("/host/link",)),
            replace(selected, additional_hops=(((1, 1), (1, 2), (1, 8)),)),
        ):
            with self.subTest(stale=stale):
                self.assertTrue(replacement_grants(record, stale))

    def test_workspace_settings_use_read_only_path_inside_writable_mount(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, project="project")
        self.assert_inspected(instance, managed_inspection([WORKSPACE]))

    def test_workspace_settings_must_be_declared_on_the_created_container(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, project="project")
        for paths in ([], "/workspace/.sbx", ["/workspace/.sbx/config.yaml"], ["/workspace/.sbx", "/workspace"]):
            row = managed_inspection([WORKSPACE])
            row["configuration"]["readonlyPaths"] = paths
            self.run_command.return_value = inspected(row)
            with self.subTest(paths=paths), self.assertRaisesRegex(SystemExit, r"\.sbx"):
                instance.inspect(CONTAINER, data_disk=DISK)

    def test_file_volume_precedes_workspace_in_inspect(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, project="project", mounts=(
            BindMount("/private/test data/known_hosts", "/home/sandbox/.ssh/known_hosts", "file"),
        ))
        self.assert_inspected(instance, managed_inspection([HOSTS, WORKSPACE]))

    def test_selected_skill_is_read_only_and_follows_volumes_and_workspace_in_inspect(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, project="project", mounts=(
            BindMount("/skill", "/home/sandbox/.claude/skills/example", "directory"),
            BindMount("/private/test data/known_hosts", "/home/sandbox/.ssh/known_hosts", "file"),
            BindMount("/settings", "/home/sandbox/.claude/settings.json", "file"),
        ))
        settings = {"type": {"virtiofs": {}}, "source": "/settings",
                    "destination": "/home/sandbox/.claude/settings.json", "options": ["ro"]}
        skill = {"type": {"virtiofs": {}}, "source": "/skill",
                 "destination": "/home/sandbox/.claude/skills/example", "options": ["ro"]}
        self.assert_inspected(instance, managed_inspection([HOSTS, settings, WORKSPACE, skill]))

    def test_inspect_requires_approved_additional_file_and_directory_modes(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, project="project", mounts=(
            BindMount("/out", "/home/sandbox/output", "directory", writable=True),
            BindMount("/cache/index", "/home/sandbox/index", "file", writable=True),
            BindMount("/docs", "/home/sandbox/docs", "directory", writable=False),
            BindMount("/scripts/status", "/home/sandbox/.claude/statusline.sh", "file", writable=False),
        ))
        entries = [
            {"type": {"virtiofs": {}}, "source": "/cache/index", "destination": "/home/sandbox/index", "options": []},
            {"type": {"virtiofs": {}}, "source": "/scripts/status", "destination": "/home/sandbox/.claude/statusline.sh",
             "options": ["ro"]},
            WORKSPACE,
            {"type": {"virtiofs": {}}, "source": "/out", "destination": "/home/sandbox/output", "options": []},
            {"type": {"virtiofs": {}}, "source": "/docs", "destination": "/home/sandbox/docs", "options": ["ro"]},
        ]
        self.assert_inspected(instance, managed_inspection(entries))
        for index in (0, 1, 3, 4):
            drift = entries.copy()
            drift[index] = entries[index] | {"options": [] if entries[index]["options"] else ["ro"]}
            self.run_command.return_value = inspected(managed_inspection(drift))
            with self.subTest(index=index), self.assertRaisesRegex(SystemExit, "cannot verify"):
                instance.inspect(CONTAINER, data_disk=DISK)

    def test_only_the_explicit_transcript_bucket_can_be_writable_among_builtins(self):
        bucket = "/home/sandbox/.claude/projects/-workspace"
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, project="project", mounts=(
            BindMount("/bucket", bucket, "transcripts"),
        ))
        project = {"type": {"virtiofs": {}}, "source": "/bucket", "destination": bucket, "options": []}
        self.assert_inspected(instance, managed_inspection([WORKSPACE, project]))

    def test_additional_access_requires_a_boolean_and_cannot_override_history(self):
        for access in (0, 1, "false", "rw", []):
            with self.subTest(access=access), self.assertRaises(ValueError):
                BindMount("/source", "/home/sandbox/data", "file", writable=access)
        for access in (False, True):
            with self.subTest(access=access), self.assertRaises(ValueError):
                BindMount("/bucket", "/home/sandbox/.claude/projects/-workspace", "transcripts", writable=access)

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

    def test_only_explicit_additional_grants_can_use_selected_non_home_destinations(self):
        for target in ("/datasets", "/references", "/mnt/my data", "/mnt/name/reports/one"):
            with self.subTest(target=target):
                for access in (False, True):
                    BindMount("/source", target, "directory", writable=access)
                with self.assertRaises(ValueError):
                    BindMount("/source", target, "directory")
        for target in (".claude/scripts", ".claude/statusline.sh", ".config/starship.toml", "Documents/output"):
            BindMount("/source", f"/home/sandbox/{target}", "file", writable=False)
        for target in ("/", "/mnt", "/mnt2/data", "/workspace", "/workspace/.sbx", "/tmp/foo", "/usr/bin",
                       "/proc/self", "/var/host-services", "/home/sandbox", "/home/sandbox2/data", "/datasets-old",
                       "/datasets/child", "/references/child"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                BindMount("/source", target, "directory", writable=False)

    def test_additional_destinations_require_literal_unambiguous_paths(self):
        for suffix in ("", ".", "..", "/name", "a/../name", "a/./name", "a/", "name ", "bad\x00name", "bad\nname",
                       "name:rw", "name,readonly", "name=x", "*.txt", "?", "[abc]", "$HOME", "${var}", r"a\b"):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                BindMount("/source", f"/mnt/{suffix}", "file", writable=False)

    def test_additional_grants_cannot_cover_managed_files_profiles_or_credentials(self):
        for target in (".config/nvim", ".config/custom-agent", ".claude/hooks", ".codex/scripts", ".pi/agent/skills",
                       ".private", "bin-backup", ".claude/skills-backup", ".config/gh-extra"):
            BindMount("/source", f"/home/sandbox/{target}", "directory", writable=True)
        for target in (
            ".sbx/state", ".ssh", ".ssh/known_hosts", ".ssh/id_ed25519", ".agents", ".agents/skills/custom",
            ".claude", ".claude/CLAUDE.md", ".claude/settings.json", ".claude/rules/x", ".claude/agents",
            ".claude/skills", ".claude/projects/-workspace", ".claude/projects/other", ".claude/.credentials.json",
            ".codex", ".codex/AGENTS.md", ".codex/auth.json", ".codex/sessions", ".config", ".config/gh/hosts.yml",
            ".gitconfig", ".git-credentials", ".gnupg", ".aws/credentials", ".netrc", ".bashrc", ".profile",
            ".bash_profile", ".bash_login", ".bash_logout", "bin/tool", ".local", ".local/bin", ".local/lib/module",
            ".claude.json", ".claude/settings.local.json", ".codex/history.jsonl", ".config/git/config", ".npmrc",
            ".config/gcloud", ".kube/config", ".docker/config.json", ".config/environment.d", ".cargo/bin/tool",
        ):
            for access in (False, True):
                with self.subTest(target=target, access=access), self.assertRaises(ValueError):
                    BindMount("/source", f"/home/sandbox/{target}", "directory", writable=access)

    def test_read_only_grants_cannot_target_whole_parent_trees(self):
        BindMount("/skill", "/home/sandbox/.agents/skills/example", "directory")
        for directory in [".ssh", ".codex", ".claude", ".agents", ".claude/skills", ".agents/skills", ".claude/projects"]:
            with self.subTest(directory=directory), self.assertRaises(ValueError):
                BindMount("/source", f"/home/sandbox/{directory}", "directory")

    def test_instance_requires_a_managed_generation_even_without_shares(self):
        with self.assertRaises(ValueError):
            Instance("vm", "token", Path("/project"), None)

    def test_disallows_unmanaged_or_overlapping_mounts(self):
        for parent, child in (
            (BindMount("/skill", "/home/sandbox/.claude/skills/demo", "directory"),
             BindMount("/other", "/home/sandbox/.claude/skills/demo/SKILL.md", "file")),
            (BindMount("/host", "/mnt/data", "directory", writable=False),
             BindMount("/other", "/mnt/data/index", "file", writable=True)),
        ):
            for mounts in ((parent, parent), (child, parent), (parent, child)):
                with self.subTest(mounts=mounts), self.assertRaises(ValueError):
                    Instance("vm", "token", Path("/project"), GENERATION, mounts=mounts)
            with self.subTest(unmanaged=parent), self.assertRaises(ValueError):
                Instance("vm", "token", Path("/project"), None, mounts=(parent,))
        self.run_command.assert_not_called()

    def test_grants_cannot_change_after_admission(self):
        mounts = []
        try:
            instance = Instance("vm", "token", Path("/project"), GENERATION, mounts=mounts)
        except ValueError:
            return
        mounts.append(BindMount("/skill", "/home/sandbox/.agents/skills/tool", "directory"))
        self.assertFalse(instance.mounts)

    def test_inspect_rejects_mount_drift(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, project="project", mounts=(
            BindMount("/private/test data/known_hosts", "/home/sandbox/.ssh/known_hosts", "file"),
        ))
        for mounts in [
            [WORKSPACE], [WORKSPACE, HOSTS], [HOSTS, WORKSPACE, HOSTS],
            [HOSTS | {"source": "/private"}, WORKSPACE], [HOSTS | {"destination": "/home/sandbox"}, WORKSPACE],
            [HOSTS | {"type": {"volume": {}}}, WORKSPACE], [HOSTS | {"options": []}, WORKSPACE],
            [HOSTS | {"options": ["ro", "rw"]}, WORKSPACE], [HOSTS, WORKSPACE | {"options": ["ro"]}],
        ]:
            self.run_command.return_value = inspected(managed_inspection(mounts))
            with self.subTest(mounts=mounts), self.assertRaisesRegex(SystemExit, "cannot verify"):
                instance.inspect(CONTAINER, data_disk=DISK)

    def test_launch_rejects_shadows_of_the_image_command_and_runtime_search_paths(self):
        for executable, variable, target in (
            ("/mnt/tools/agent", "PATH=/usr/bin", "/mnt/tools"),
            ("/mnt/agent", "PATH=/usr/bin", "/mnt/agent"),
            ("agent", "PATH=/usr/bin:/mnt/tools/bin", "/mnt/tools"),
            ("agent", "PATH=/mnt/tools/:/bin", "/mnt/tools/agent"),
            ("agent", "PATH=/mnt/tools:/bin", "/mnt/tools"),
            ("agent", "LD_LIBRARY_PATH=/usr/lib:/mnt/lib", "/mnt/lib"),
            ("agent", "LD_PRELOAD=/mnt/lib/override.so", "/mnt/lib"),
            ("agent", "LD_PRELOAD=/lib/first.so /mnt/lib/override.so", "/mnt/lib"),
            ("agent", "LD_LIBRARY_PATH=/lib;/mnt/other/../lib", "/mnt/lib"),
            ("agent", "PYTHONPATH=/mnt/lib", "/mnt/lib"),
            ("agent", "NODE_PATH=/mnt/lib", "/mnt/lib"),
        ):
            for destination in (target, "/mnt/tools-backup"):
                mount = BindMount("/host", destination, "file", writable=False)
                with self.subTest(executable=executable, variable=variable, destination=destination):
                    if destination == target:
                        with self.assertRaisesRegex(ValueError, "overlap"):
                            validate_share_runtime((mount,), [executable], [variable])
                    else:
                        validate_share_runtime((mount,), [executable], [variable])

    def observe_mounts(self, evidence, *modes):
        # stat %f is the raw Linux mode in hex; do not infer it from the intended mount.
        self.run_command.side_effect = [
            subprocess.CompletedProcess([], 0, MOUNTINFO + evidence, b""),
            *(subprocess.CompletedProcess([], int(mode is None), mode, b"") for mode in modes),
        ]

    def test_additional_live_mount_requires_exact_target_and_unambiguous_field_six_mode(self):
        line = b"52 47 0:29 /share /mnt/data ro,relatime shared:2 - virtiofs virtiofs rw\n"
        for access, options in ((False, b"ro"), (True, b"rw")):
            mount = BindMount("/source", "/mnt/data", "directory", writable=access)
            expected = line.replace(b"ro,", options + b",")
            wrong = b"rw" if options == b"ro" else b"ro"
            for evidence in (
                b"", expected.replace(b"/mnt/data", b"/mnt/data-old"), expected * 2,
                expected.replace(b"virtiofs", b"tmpfs"), expected.replace(b" - ", b" "),
                expected.replace(options + b",", b"ro,rw,"), expected.replace(options + b",", b""),
                expected.replace(options + b",", wrong + b",").replace(b"fs rw", b"fs " + options),
                expected + expected.replace(b"/mnt/data", b"/mnt/data/child"),
            ):
                with self.subTest(access=access, evidence=evidence), self.assertRaisesRegex(SystemExit, "mount"):
                    self.observe_mounts(evidence, b"41ed")
                    verify_guest_mounts(CONTAINER, "vm", (mount,))
            with self.subTest(access=access, evidence=expected):
                self.observe_mounts(expected, b"41ed")
                verify_guest_mounts(CONTAINER, "vm", (mount,))

    def test_live_additional_mounts_distinguish_builtin_shares_from_unapproved_virtiofs(self):
        mounts = (BindMount("/hosts", "/home/sandbox/.ssh/known_hosts", "file"),
                  BindMount("/data", "/references", "directory", writable=False))
        entries = (b"52 47 0:29 /share/hosts /home/sandbox/.ssh/known_hosts ro - virtiofs virtiofs rw\n"
                   b"53 47 0:29 /other /references ro - virtiofs virtiofs rw\n")
        self.observe_mounts(entries, b"81a4", b"41ed")
        verify_guest_mounts(CONTAINER, "vm", mounts)
        self.observe_mounts(entries + b"54 47 0:29 /data /mnt/unapproved rw - virtiofs virtiofs rw\n", b"81a4", b"41ed")
        with self.assertRaisesRegex(SystemExit, "mount"):
            verify_guest_mounts(CONTAINER, "vm", mounts)

    def test_live_builtin_mode_type_and_absence_after_removal(self):
        mount = BindMount("/hosts", "/home/sandbox/.ssh/known_hosts", "file")
        line = b"52 47 0:29 /share/hosts /home/sandbox/.ssh/known_hosts ro - virtiofs virtiofs rw\n"
        for entries, mode, mounts in ((line, b"81a4", ()), (line.replace(b" ro ", b" rw "), b"81a4", (mount,)),
                                      (b"", b"81a4", (mount,)), (line, b"41ed", (mount,))):
            self.observe_mounts(entries, mode)
            with self.subTest(entries=entries, mounts=mounts), self.assertRaisesRegex(SystemExit, "mount"):
                verify_guest_mounts(CONTAINER, "vm", mounts)

    def test_live_workspace_and_settings_require_exact_virtiofs_modes(self):
        for invalid in (MOUNTINFO.splitlines(keepends=True)[1], MOUNTINFO.replace(b"workspace rw", b"workspace ro"),
                        MOUNTINFO.replace(b"virtiofs", b"tmpfs"), MOUNTINFO + MOUNTINFO.splitlines(keepends=True)[0]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(SystemExit, "mount"):
                self.run_command.return_value = subprocess.CompletedProcess([], 0, invalid, b"")
                verify_guest_mounts(CONTAINER, "vm", ())

    def test_live_mount_paths_match_linux_escaping_and_utf8_exactly(self):
        mount = BindMount("/host", "/mnt/report 'α';true", "file", writable=False)
        line = "52 47 0:29 /share/file /mnt/report\\040'α';true ro,relatime - virtiofs virtiofs rw\n".encode()
        self.observe_mounts(line, b"81a4")
        verify_guest_mounts(CONTAINER, "vm", (mount,))
        probe = self.run_command.call_args.args[0]
        self.assertEqual(probe[-1], mount.destination)
        self.assertNotIn(mount.destination, " ".join(map(str, probe[:-1])))
        self.assertNotIn(mount.source, " ".join(map(str, probe)))

    def test_every_live_mount_requires_the_expected_guest_type_without_following_links(self):
        mounts = (BindMount("/source", "/mnt/data", "directory", writable=True),
                  BindMount("/other", "/mnt/index", "file", writable=False))
        data = (b"52 47 0:29 /share /mnt/data rw,relatime - virtiofs virtiofs rw\n"
                b"53 47 0:29 /share/index /mnt/index ro,relatime - virtiofs virtiofs rw\n")
        self.observe_mounts(data, b"41ed", b"8180")
        verify_guest_mounts(CONTAINER, "vm", mounts)
        for directory, file in ((b"81a4", b"81a4"), (b"41ed", b"41ed"), (b"41ed", b"a1ff"), (b"a1ff", b"81a4"),
                                (b"41ed", b""), (b"41ed", b"junk"), (b"41ed", b"81a4\n41ed"), (b"41ed", None)):
            self.observe_mounts(data, directory, file)
            with self.subTest(directory=directory, file=file), self.assertRaises(SystemExit):
                verify_guest_mounts(CONTAINER, "vm", mounts)

    def test_agent_requires_an_explicit_managed_grant(self):
        for generation, flag in [(None, True), (GENERATION, 1), (GENERATION, "false")]:
            with self.subTest(generation=generation, flag=flag), self.assertRaises(ValueError):
                Instance("vm", "token", Path("/project"), generation, forward_agent=flag)
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, project="project", forward_agent=True)
        self.assert_inspected(instance, managed_inspection([WORKSPACE], ssh=True))

    def test_agent_permission_does_not_allow_additional_grants_or_drift(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, project="project", forward_agent=True)
        for change in [{"ssh": False}, {"ssh": 1}, {"publishedSockets": [{}]}, {"publishedPorts": [{}]},
                       {"mounts": managed_inspection([HOSTS, WORKSPACE])["configuration"]["mounts"]}]:
            row = managed_inspection([WORKSPACE], ssh=True, state="running")
            row["configuration"].update(change)
            self.run_command.return_value = inspected(row)
            with self.subTest(change=change), self.assertRaisesRegex(SystemExit, "cannot verify"):
                instance.inspect(CONTAINER, data_disk=DISK)
