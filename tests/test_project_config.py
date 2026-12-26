import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sbx import settings


class ProjectConfigTests(unittest.TestCase):
    def test_project_config_schema_accepts_only_port_requests(self):
        self.assertEqual(settings.parse_project_ports(b""), {})
        self.assertEqual(settings.parse_project_ports(b"network: {reverse: [65535, 1024, 1024]}"),
                         {"reverse": [1024, 65535]})
        self.assertEqual(settings.parse_project_ports(b"network:\n  forward: []"), {"forward": []})
        for data in (
            b"null", b"network: null", b"network: []", b"network: {forward: [], reverse: [80]}",
            b"network: {rules: []}", b"network: {default: allow}", b"network: {unknown: []}",
            b"env: []", b"git: {}", b"ssh: {}", b"claude: {}", b"codex: {}", b"trust_host_cas: false",
            b"default_image: ubuntu", b"network: {forward: [], forward: []}", b"network: {}\nnetwork: {}",
            b"network: {}\n---\n{}", b"network: {forward: &ports [3000], reverse: *ports}",
            b"network: !!map {}", b"\xff", b"[" * 2048, b'network: "\\UFFFFFFFF"',
            b"network: {reverse: [1024:1]}", b"network: {reverse: [65536]}", b"network: {forward: null}",
            b"network: {forward: 3000}", b"network: {forward: [true]}", b"network: {forward: ['3000']}",
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                settings.parse_project_ports(data)

    def test_project_config_capture_is_bounded_and_does_not_follow_links(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        workspace = root / "work"
        workspace.mkdir()
        identity = workspace.stat()
        config = workspace / ".sbx/config.yaml"
        external = root / "elsewhere/config.yaml"
        external.parent.mkdir()
        external.write_text("network: {reverse: [9000]}")

        def capture():
            return settings.load_project_ports(workspace, identity)

        self.assertEqual(capture(), {})
        config.parent.symlink_to(external.parent)
        with self.assertRaises((OSError, ValueError)):
            capture()
        config.parent.unlink()
        config.parent.mkdir()
        self.assertEqual(capture(), {})
        for create in (lambda: config.symlink_to(external), lambda: config.hardlink_to(external),
                       lambda: os.mkfifo(config)):
            create()
            with self.assertRaises((OSError, ValueError)):
                capture()
            config.unlink()
        config.write_bytes(b"network: {forward: []}\n#".ljust(65536))
        self.assertEqual(capture(), {"forward": []})
        with config.open("ab") as file:
            file.write(b"!")
        with self.assertRaises(ValueError):
            capture()
        workspace.rename(root / "original")
        workspace.mkdir()
        with self.assertRaises((OSError, ValueError)):
            capture()

    def test_project_config_capture_short_read_cannot_hide_a_trailing_field(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = workspace / ".sbx/config.yaml"
        config.parent.mkdir()
        config.write_text("network: {reverse: [9000]}\nenv: []\n")
        fdopen = os.fdopen

        def short_read(fd, mode):
            file = fdopen(fd, mode)
            file.read = file.readline
            return file

        with patch("os.fdopen", short_read), self.assertRaises((OSError, ValueError)):
            settings.load_project_ports(workspace, workspace.stat())

    def test_project_config_capture_rejects_replacement_while_parsing(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = workspace / ".sbx/config.yaml"
        config.parent.mkdir()
        parse = settings.parse_project_ports

        def replace(data):
            target.rename(workspace / backup)
            config.parent.mkdir(exist_ok=True)
            config.write_text("network: {reverse: [8001]}")
            return parse(data)

        for target, backup in ((config, "old-file"), (config.parent, "old-directory")):
            config.write_text("network: {reverse: [8000]}")
            with self.subTest(target=target), patch.object(settings, "parse_project_ports", replace):
                with self.assertRaises((OSError, ValueError)):
                    settings.load_project_ports(workspace, workspace.stat())

    def test_project_port_priority_replaces_one_direction_at_a_time(self):
        policy = {"default": "deny", "rules": [{"allow": "10.1.2.3"}]}
        host = {**policy, "forward": [3000], "reverse": [8000]}
        for forward, reverse, project, expected_forward, expected_reverse in (
            ([], [], {"reverse": [8001]}, [3000], [8001]),
            ([], [], {"forward": [], "reverse": []}, [], []),
            ([3002], [], {"forward": [3001]}, [3002], [8000]),
            ([], [8002], {"forward": [3001], "reverse": [8001]}, [3001], [8002]),
        ):
            with self.subTest(project=project):
                request = settings.NetworkRequest(host, forward, reverse, project)
                self.assertEqual(request.snapshot()["effective"], {
                    **policy, "forward": expected_forward, "reverse": expected_reverse,
                })
        request = settings.NetworkRequest(None, [], [], {"reverse": [8001]})
        self.assertEqual(json.loads(request.gateway_policy()), {"default": "allow", "rules": [], "reverse": [8001]})

    def test_project_port_grants_exclude_overrides_and_same_direction_host_ports(self):
        host = settings.parse_network({"forward": [3000], "reverse": [8000, 8001]})
        project = {"forward": [3000, 8000], "reverse": [3000, 8001]}
        self.assertEqual(settings.NetworkRequest(host, [], [], project).project_grants(),
                         {"forward": [8000], "reverse": [3000]})
        self.assertEqual(settings.NetworkRequest(host, [3001], [3000], project).project_grants(), {})
        self.assertEqual(settings.NetworkRequest(None, [], [8000], project).project_grants(),
                         {"forward": [3000, 8000]})
        self.assertEqual(settings.NetworkRequest(host, [], [], {"reverse": [8001]}).project_grants(), {})

    def test_project_port_snapshot_compares_sources_even_when_masked(self):
        host = settings.parse_network({"forward": [3000]})
        project = {"forward": [], "reverse": [8000]}
        running = settings.NetworkRequest(host, [], [8080], project).snapshot()
        self.assertTrue(settings.is_network_snapshot(running))
        self.assertEqual(settings.NetworkRequest(host, [], [], project).snapshot(running), running)
        for changed in ({"reverse": [8000]}, {"forward": [], "reverse": [8001]}, {}):
            with self.subTest(changed=changed):
                self.assertNotEqual(settings.NetworkRequest(host, [], [8080], changed).snapshot(running), running)
        for invalid in (None, {"default": "allow"}, {"reverse": [80]}, {"forward": [True]}, {"reverse": "8080"}):
            with self.subTest(invalid=invalid):
                self.assertFalse(settings.is_network_snapshot({**running, "project": invalid}))
        legacy = {"source": host, "effective": host}
        self.assertTrue(settings.is_network_snapshot(legacy))
        self.assertEqual(settings.NetworkRequest(host, [], []).snapshot(legacy), legacy)
