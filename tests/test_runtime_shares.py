from dataclasses import replace
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from sbx.runtime.container import BindMount, Instance
from sbx.session.persistent import make_instance, share_record
from sbx.session.shares import ShareGrant, Shares
from sbx.session.verification import verify_session_mounts
from session_runtime import MOUNTINFO


CONTAINER = Path("/fake/container")
GENERATION = {"stage": "sbx/ubuntu:test", "identity": {"index": "sha256:" + "a" * 64, "command": ["/bin/bash"]}}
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
        from sbx.session.persistent import replacement_grants, source_identities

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

    def test_additional_file_and_directory_modes_match_create_and_inspect(self):
        instance = Instance("vm", "token", Path("/project,readonly"), GENERATION, mounts=(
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
        args = self.create(instance, inspection(entries))
        self.assertEqual([args[i + 1] for i, flag in enumerate(args) if flag == "--volume"], [
            "/cache/index:/home/sandbox/index", "/scripts/status:/home/sandbox/.claude/statusline.sh:ro",
        ])
        self.assertEqual([args[i + 1] for i, flag in enumerate(args) if flag == "--mount"], [
            "type=bind,source=.,target=/workspace", "type=bind,source=/out,target=/home/sandbox/output",
            "type=bind,source=/docs,target=/home/sandbox/docs,readonly",
        ])
        self.run_command.side_effect = None
        for index in (0, 1, 3, 4):
            drift = entries.copy()
            drift[index] = entries[index] | {"options": [] if entries[index]["options"] else ["ro"]}
            self.run_command.return_value = inspected(inspection(drift))
            with self.subTest(index=index), self.assertRaisesRegex(SystemExit, "cannot verify"):
                instance.inspect(CONTAINER, for_launch=True)

    def test_only_the_explicit_transcript_bucket_can_be_writable_among_builtins(self):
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
            generation = GENERATION | {"identity": GENERATION["identity"] | {"command": [executable]}}
            for destination in (target, "/mnt/tools-backup"):
                mount = BindMount("/host", destination, "file", writable=False)
                instance = Instance("vm", "token", Path("/project,readonly"), generation, mounts=(mount,))
                row = inspection([mount.configuration(), WORKSPACE])
                env = ["HOME=/home/sandbox", variable]
                if not variable.startswith("PATH="):
                    env.append("PATH=/bin")
                row["configuration"]["initProcess"]["environment"] = env
                self.run_command.return_value = inspected(row)
                with self.subTest(executable=executable, variable=variable, destination=destination):
                    self.assertEqual(instance.inspect(CONTAINER), "stopped")
                    if destination == target:
                        with self.assertRaises(SystemExit):
                            instance.inspect(CONTAINER, for_launch=True)
                    else:
                        self.assertEqual(instance.inspect(CONTAINER, for_launch=True), "stopped")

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
                    verify_session_mounts(CONTAINER, "vm", (mount,))
            with self.subTest(access=access, evidence=expected):
                self.observe_mounts(expected, b"41ed")
                verify_session_mounts(CONTAINER, "vm", (mount,))

    def test_live_additional_mounts_distinguish_builtin_shares_from_unapproved_virtiofs(self):
        mounts = (BindMount("/hosts", "/home/sandbox/.ssh/known_hosts", "file"),
                  BindMount("/data", "/references", "directory", writable=False))
        entries = (b"52 47 0:29 /share/hosts /home/sandbox/.ssh/known_hosts ro - virtiofs virtiofs rw\n"
                   b"53 47 0:29 /other /references ro - virtiofs virtiofs rw\n")
        self.observe_mounts(entries, b"81a4", b"41ed")
        verify_session_mounts(CONTAINER, "vm", mounts)
        self.observe_mounts(entries + b"54 47 0:29 /data /mnt/unapproved rw - virtiofs virtiofs rw\n", b"81a4", b"41ed")
        with self.assertRaisesRegex(SystemExit, "mount"):
            verify_session_mounts(CONTAINER, "vm", mounts)

    def test_live_builtin_mode_type_and_absence_after_removal(self):
        mount = BindMount("/hosts", "/home/sandbox/.ssh/known_hosts", "file")
        line = b"52 47 0:29 /share/hosts /home/sandbox/.ssh/known_hosts ro - virtiofs virtiofs rw\n"
        for entries, mode, mounts in ((line, b"81a4", ()), (line.replace(b" ro ", b" rw "), b"81a4", (mount,)),
                                      (b"", b"81a4", (mount,)), (line, b"41ed", (mount,))):
            self.observe_mounts(entries, mode)
            with self.subTest(entries=entries, mounts=mounts), self.assertRaisesRegex(SystemExit, "mount"):
                verify_session_mounts(CONTAINER, "vm", mounts)

    def test_standalone_create_never_constructs_a_persistent_run_without_a_disk(self):
        run = Instance("sbx-r-" + "0" * 32, "a" * 64, Path("/project,readonly"), GENERATION, project="b" * 64)
        self.run_command.side_effect = AssertionError("attempted standalone creation of a persistent run")
        with self.assertRaisesRegex(ValueError, "disk"):
            run.create(CONTAINER)
        self.run_command.assert_not_called()

    def test_live_workspace_and_settings_require_exact_virtiofs_modes(self):
        for invalid in (MOUNTINFO.splitlines(keepends=True)[1], MOUNTINFO.replace(b"workspace rw", b"workspace ro"),
                        MOUNTINFO.replace(b"virtiofs", b"tmpfs"), MOUNTINFO + MOUNTINFO.splitlines(keepends=True)[0]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(SystemExit, "mount"):
                self.run_command.return_value = subprocess.CompletedProcess([], 0, invalid, b"")
                verify_session_mounts(CONTAINER, "vm", ())

    def test_live_mount_paths_match_linux_escaping_and_utf8_exactly(self):
        mount = BindMount("/host", "/mnt/report 'α';true", "file", writable=False)
        line = "52 47 0:29 /share/file /mnt/report\\040'α';true ro,relatime - virtiofs virtiofs rw\n".encode()
        self.observe_mounts(line, b"81a4")
        verify_session_mounts(CONTAINER, "vm", (mount,))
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
        verify_session_mounts(CONTAINER, "vm", mounts)
        for directory, file in ((b"81a4", b"81a4"), (b"41ed", b"41ed"), (b"41ed", b"a1ff"), (b"a1ff", b"81a4"),
                                (b"41ed", b""), (b"41ed", b"junk"), (b"41ed", b"81a4\n41ed"), (b"41ed", None)):
            self.observe_mounts(data, directory, file)
            with self.subTest(directory=directory, file=file), self.assertRaises(SystemExit):
                verify_session_mounts(CONTAINER, "vm", mounts)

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
