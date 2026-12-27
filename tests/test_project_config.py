from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sbx import settings


class ProjectConfigTests(unittest.TestCase):
    def test_project_config_schema_preserves_explicit_network_fields(self):
        def parse(data):
            return settings.parse_defaults(data, preserve_network_omissions=True)

        self.assertEqual(parse(b""), {})
        self.assertEqual(parse(b"network: {}"), {"network": {}})
        self.assertEqual(parse(b"network: {rules: []}")["network"], {"rules": []})
        self.assertEqual(parse(b"network: {default: allow}")["network"], {"default": "allow"})
        self.assertEqual(parse(
            b"network: {default: deny, rules: [{deny: 10.0.0.2}, {allow: 192.168.127.1}], forward: [], reverse: [8080]}"
        )["network"], {"default": "deny", "rules": [{"deny": "10.0.0.2"}, {"allow": "192.168.127.1"}],
                      "forward": [], "reverse": [8080]})
        self.assertEqual(parse(b"network: {reverse: [65535, 1024, 1024]}")["network"], {"reverse": [1024, 65535]})
        self.assertEqual(parse(b"network:\n  forward: []")["network"], {"forward": []})
        for data in (
            b"null", b"network: null", b"network: []", b"network: {forward: [], reverse: [80]}",
            b"network: {unknown: []}", b"network: {rules: null}", b"network: {default: null}",
            b"network: {default: DENY}", b"network: {rules: [{allow: 127.0.0.1}]}",
            b"network: {rules: [{allow: 10.0.0.1, port: 80}]}", b"network: {rules: [{deny: example.org}]}",
            b"network: {rules: [{allow: 10.1.2.3}, {deny: 10.1.2.3}]}",
            b"unknown: true", b"network: {forward: [], forward: []}", b"network: {}\nnetwork: {}",
            b"network: {}\n---\n{}", b"network: {forward: &ports [3000], reverse: *ports}",
            b"network: !!map {}", b"\xff", b"[" * 2048, b'network: "\\UFFFFFFFF"',
            b"network: {reverse: [1024:1]}", b"network: {reverse: [65536]}", b"network: {forward: null}",
            b"network: {forward: 3000}", b"network: {forward: [true]}", b"network: {forward: ['3000']}",
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                parse(data)

    def test_project_config_schema_limits_encoded_policy_before_overrides(self):
        rules = "".join(f" - deny: 10.0.{i // 256}.{i % 256}\n" for i in range(3072))
        data = f"network:\n rules:\n{rules}".encode()
        self.assertLess(len(data), 64 * 1024)
        with self.assertRaisesRegex(ValueError, "64 KiB"):
            settings.parse_defaults(data, preserve_network_omissions=True)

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
            return settings.load_project_defaults(workspace, identity)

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
        self.assertEqual(capture(), {"network": {"forward": []}})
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
            settings.load_project_defaults(workspace, workspace.stat())

    def test_project_config_capture_rejects_replacement_while_parsing(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = workspace / ".sbx/config.yaml"
        config.parent.mkdir()
        parse = settings.parse_defaults

        def replace(data, **options):
            target.rename(workspace / backup)
            config.parent.mkdir(exist_ok=True)
            config.write_text("network: {reverse: [8001]}")
            return parse(data, **options)

        for target, backup in ((config, "old-file"), (config.parent, "old-directory")):
            config.write_text("network: {reverse: [8000]}")
            with self.subTest(target=target), patch.object(settings, "parse_defaults", replace):
                with self.assertRaises((OSError, ValueError)):
                    settings.load_project_defaults(workspace, workspace.stat())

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

    def test_project_egress_fields_replace_independently_of_ports_and_running_overrides(self):
        rules = [{"allow": "10.1.2.3"}]
        replacement = [{"deny": "10.0.0.2"}, {"allow": "192.168.127.1"}]
        host = {"default": "deny", "rules": rules, "forward": [3000], "reverse": [8000]}
        for project, default, expected_rules in (
            ({}, "deny", rules),
            ({"default": "allow"}, "allow", rules),
            ({"rules": []}, "deny", []),
            ({"rules": replacement}, "deny", replacement),
            ({"default": "allow", "rules": []}, "allow", []),
        ):
            with self.subTest(project=project):
                request = settings.NetworkRequest(deepcopy(host), [3001], [], deepcopy(project))
                running = request.snapshot()
                self.assertEqual(running["source"], host)
                self.assertEqual(running.get("project", {}), project)
                self.assertEqual(running["effective"], {
                    "default": default, "rules": expected_rules, "forward": [3001], "reverse": [8000],
                })
                self.assertTrue(settings.is_network_snapshot(running))
                join = settings.NetworkRequest(deepcopy(host), [], [], deepcopy(project))
                self.assertEqual(join.snapshot(deepcopy(running)), running)
                self.assertEqual(json.loads(request.gateway_policy()), {
                    "default": default, "rules": expected_rules, "reverse": [8000],
                })

    def test_project_port_grants_exclude_overrides_and_same_direction_host_ports(self):
        host = settings.parse_network({"forward": [3000], "reverse": [8000, 8001]})
        project = {"forward": [3000, 8000], "reverse": [3000, 8001]}
        self.assertEqual(settings.NetworkRequest(host, [], [], project).project_grants(),
                         {"forward": [8000], "reverse": [3000]})
        self.assertEqual(settings.NetworkRequest(host, [3001], [3000], project).project_grants(), {})
        self.assertEqual(settings.NetworkRequest(None, [], [8000], project).project_grants(),
                         {"forward": [3000, 8000]})
        self.assertEqual(settings.NetworkRequest(host, [], [], {"reverse": [8001]}).project_grants(), {})

    def test_network_snapshot_checks_project_egress_and_accepts_historic_port_records(self):
        host = {"default": "deny", "rules": [{"allow": "10.1.2.3"}], "forward": [3000], "reverse": []}
        legacy = {"source": host, "project": {"forward": []}, "effective": {**host, "forward": [], "reverse": [8080]}}
        self.assertTrue(settings.is_network_snapshot(legacy))
        self.assertEqual(settings.NetworkRequest(host, [], [], {"forward": []}).snapshot(legacy), legacy)
        project = {"default": "allow", "rules": []}
        current = {"source": host, "project": project, "effective": {**host, **project}}
        self.assertTrue(settings.is_network_snapshot(current))
        for field, value in (
            ("source", {**host, "rules": None}), ("source", {"default": "deny"}),
            ("project", {**project, "extra": []}), ("project", {"rules": [{"allow": "127.0.0.1"}]}),
            ("project", {"rules": []}), ("effective", {**host, "rules": []}),
            ("effective", {**host, "default": "allow"}), ("effective", {**host, **project, "reverse": [8080, 8080]}),
        ):
            with self.subTest(field=field, value=value):
                self.assertFalse(settings.is_network_snapshot({**current, field: value}))

    def test_network_snapshot_accepts_historic_ports_that_fit_only_after_cli_override(self):
        # A 65,529-byte ports-only file could start with -r 8080 despite its 65,550-byte unmasked policy.
        ports = list(range(10000, 20918))
        effective = {"default": "allow", "rules": [], "forward": [], "reverse": [8080]}
        legacy = {"source": None, "project": {"reverse": ports}, "effective": effective}
        self.assertTrue(settings.is_network_snapshot(legacy))
        self.assertFalse(settings.is_network_snapshot({**legacy, "project": {"reverse": ports, "rules": []}}))
        data = "network: {reverse: [" + ",".join(map(str, ports)) + "]}"
        with self.assertRaisesRegex(ValueError, "64 KiB"):
            settings.parse_defaults(data.encode(), preserve_network_omissions=True)

    def test_network_snapshot_rejects_oversized_gateway_policy(self):
        effective = {"default": "allow", "rules": [], "forward": [], "reverse": list(range(10000, 21000))}
        self.assertFalse(settings.is_network_snapshot({"source": None, "effective": effective}))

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
