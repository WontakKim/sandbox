from dataclasses import replace
import hashlib
import io
import os
from pathlib import Path
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from sbx.runtime.container import BindMount
from sbx.workspace.targets import verify_image_targets
from sbx.state import state_lock
from workspace_runtime import Container, archive
from test_disk import CONTAINER, GENERATION, INSTANCE


FILE = BindMount("/input", "/mnt/project/index", "file", writable=False)
DIRECTORY = BindMount("/output", "/datasets", "directory", writable=True)
MNT = ("mnt", tarfile.DIRTYPE, "")
PROJECT = ("mnt/project", tarfile.DIRTYPE, "")
INDEX = ("mnt/project/index", tarfile.REGTYPE, b"")
DATASETS = ("datasets", tarfile.DIRTYPE, "")


def metadata_archive(*entries):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as output:
        for path, kind, attributes in entries:
            member = tarfile.TarInfo(path)
            member.type = kind
            member.mode = 0o755 if member.isdir() else 0o644
            for key, value in attributes.items():
                setattr(member, key, value)
            output.addfile(member)
    return data.getvalue()


class ImageTargetsTests(unittest.TestCase):
    def verify(self, mounts, entries):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=home))
        container = Container()
        layer = entries if isinstance(entries, bytes) else archive(entries)
        container.set_image_layers(layer)
        identity = GENERATION["identity"] | {"manifest": container.manifest}
        instance = replace(INSTANCE, generation=GENERATION | {"identity": identity}, mounts=mounts)

        def save(args, **kwargs):
            path = args[args.index("--output") + 1]
            self.assertEqual(path.parent.parent, Path.home() / ".sbx/state/operations")
            path.write_bytes(container.saved_image)
            return subprocess.CompletedProcess(args, 0)

        with state_lock("test"), patch("subprocess.run", side_effect=save):
            verify_image_targets(CONTAINER, instance)

    def test_new_targets_cannot_hide_even_empty_entries_or_implicit_directories(self):
        for entry in (INDEX, DATASETS, ("datasets/private", tarfile.REGTYPE, b"guest data"),
                      ("mnt/project", tarfile.REGTYPE, b""), ("mnt/project/index", tarfile.FIFOTYPE, "")):
            with self.subTest(entry=entry), self.assertRaisesRegex(SystemExit, "share"):
                self.verify((FILE, DIRECTORY), [MNT, entry])

    def test_incomplete_ambiguous_or_malformed_export_never_proves_absence(self):
        valid = archive([MNT])
        for data in (b"", valid[:1024], valid[:512] + b"x" * 2048, valid + b"nonzero",
                     archive([MNT, ("./mnt", tarfile.DIRTYPE, "")]), archive([("../mnt", tarfile.DIRTYPE, "")])):
            with self.subTest(size=len(data)), self.assertRaisesRegex(SystemExit, "share"):
                self.verify((FILE,), data)

    def test_image_mounts_cannot_hide_metadata_or_grant_write_access(self):
        for metadata in ({"uid": 1001}, {"mode": 0o664}, {"mode": 0o602}, {"mode": 0o4644},
                         {"pax_headers": {"SCHILY.xattr.user.notes": "guest data"}}):
            data = metadata_archive((DATASETS[0], tarfile.DIRTYPE, metadata))
            with self.subTest(metadata=metadata), self.assertRaisesRegex(SystemExit, "share"):
                self.verify((DIRECTORY,), data)
        for mode in (0o777, 0o775):
            with self.subTest(mode=mode), self.assertRaisesRegex(SystemExit, "share"):
                self.verify((FILE,), metadata_archive(("mnt", tarfile.DIRTYPE, {"mode": mode})))

    def test_link_parent_traversal_follows_guest_hops_before_dot_dot(self):
        alias = ("home/sandbox/.bashrc", tarfile.SYMTYPE, "/shortcut/../index")
        sibling = ("mnt/project/notes", tarfile.DIRTYPE, "")
        with self.assertRaisesRegex(SystemExit, "share"):
            self.verify((FILE,), [MNT, PROJECT, sibling, alias, ("shortcut", tarfile.SYMTYPE, "/" + sibling[0])])
        self.verify((FILE,), [MNT, PROJECT, sibling, alias, ("shortcut", tarfile.SYMTYPE, "/usr/bin")])
        with self.assertRaisesRegex(SystemExit, "share"):
            self.verify((FILE,), [("via-root", tarfile.SYMTYPE, "/"),
                                      (".profile", tarfile.SYMTYPE, "/via-root/mnt/project/index")])

    def test_redirects_and_aliases_cannot_bypass_new_target_checks(self):
        for link in (("mnt/project", tarfile.SYMTYPE, "/workspace"), ("workspace", tarfile.SYMTYPE, "elsewhere"),
                     ("mnt/retired", tarfile.SYMTYPE, "project/index"), ("alias", tarfile.LNKTYPE, INDEX[0]),
                     ("home/sandbox/.bashrc", tarfile.SYMTYPE, "../../mnt/project/index"),
                     ("bin/tool", tarfile.SYMTYPE, "/mnt/project"), ("config", tarfile.SYMTYPE, "/datasets/item")):
            with self.subTest(link=link), self.assertRaisesRegex(SystemExit, "share"):
                self.verify((FILE, DIRECTORY), [MNT, link])
        self.verify((FILE,), [MNT, ("bin", tarfile.SYMTYPE, "usr/bin")])

    def test_builtin_image_targets_accept_managed_parents_but_no_placeholders(self):
        hosts = BindMount("/hosts", "/home/sandbox/.ssh/known_hosts", "file")
        history = BindMount("/logs", "/home/sandbox/.claude/projects/-workspace", "transcripts")
        parents = [("home", tarfile.DIRTYPE, {})] + [
            ("home/sandbox" + name, tarfile.DIRTYPE, {"uid": 1001, "mode": 0o700})
            for name in ("", "/.ssh", "/.claude", "/.claude/projects")
        ]
        self.verify((hosts, history), metadata_archive(*parents))
        data = metadata_archive(*parents, (hosts.destination, tarfile.REGTYPE, {}),
                                (history.destination, tarfile.DIRTYPE, {}))
        for missing in (hosts, history):
            with self.subTest(missing=missing), self.assertRaisesRegex(SystemExit, "share"):
                self.verify((missing,), data)

    def test_selected_tool_target_cannot_hide_data_in_any_image_layer(self):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=home))
        self.enterContext(state_lock("test"))
        container = Container()

        def save(args, **kwargs):
            path = args[args.index("--output") + 1]
            self.assertEqual(path.parent.parent, Path.home() / ".sbx/state/operations")
            path.write_bytes(container.saved_image)
            return subprocess.CompletedProcess(args, 0)

        self.enterContext(patch("subprocess.run", side_effect=save))
        skill = BindMount("/skill", "/home/sandbox/.claude/skills/demo", "directory")
        parent = ("home/sandbox/.claude/skills", tarfile.DIRTYPE, "")

        def check(lower, upper):
            layers = [archive(lower), archive(upper)]
            container.set_image_layers(*layers)
            digests = ["sha256:" + hashlib.sha256(layer).hexdigest() for layer in layers]
            identity = GENERATION["identity"] | {"manifest": container.manifest, "layers": digests}
            instance = replace(INSTANCE, generation=GENERATION | {"identity": identity}, mounts=(skill,))
            verify_image_targets(CONTAINER, instance)

        check([parent], [])
        with self.assertRaisesRegex(SystemExit, "share"):
            check([parent, (parent[0] + "/demo/SKILL.md", tarfile.REGTYPE, b"image")], [])
        with self.assertRaisesRegex(SystemExit, "share"):
            check([("via", tarfile.SYMTYPE, "/")], [("bin/tool", tarfile.SYMTYPE, "/via" + skill.destination)])

    def test_new_targets_can_be_absent_including_parents(self):
        self.verify((FILE, DIRECTORY), [MNT, ("mnt/notes", tarfile.REGTYPE, b"unrelated")])
