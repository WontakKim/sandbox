from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import zlib

from ..runtime.container import Instance, require_unique_keys
from ..state import get_private_root


@contextmanager
def _archive(container: Path, command: list[str], reference: str) -> Iterator[tarfile.TarFile]:
    try:
        # Both commands stage archives on disk. Keep their temporary files inside private state.
        with TemporaryDirectory(dir=get_private_root() / "state") as directory:
            output = Path(directory) / "archive.tar"
            result = subprocess.run(
                [container, *command, "--output", output, reference], env={**os.environ, "TMPDIR": directory},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, umask=0o077,
            )
            if result.returncode:
                raise ValueError
            with tarfile.open(output, "r:") as archive:
                yield archive
    except (OSError, ValueError, EOFError, KeyError, TypeError, RecursionError, tarfile.TarError, zlib.error):
        raise SystemExit(f"sbx: cannot verify share targets for {reference}; check disk space and Apple Container") from None


def _check_targets(archive: tarfile.TarFile, instance: Instance, *, stopped: bool) -> None:
    targets = {PurePosixPath(mount.destination): mount.kind for mount in instance.mounts if mount.is_additional}
    parents = {parent for target in targets for parent in target.parents if parent != PurePosixPath("/")}
    pending = parents | targets.keys()
    # An earlier redirected mount could replace an otherwise safe parent before this mount is prepared.
    companions = {PurePosixPath("/workspace"), *(PurePosixPath(m.destination) for m in instance.mounts)}
    routes = companions | {parent for target in companions for parent in target.parents}
    # Keep the archive seekable for the end-marker check without caching every header.
    while member := archive.next():
        archive.members.clear()
        path = PurePosixPath("/" + member.name.lstrip("/"))
        if ".." in path.parts:
            raise ValueError
        if member.issym() or member.islnk():
            base = path.parent if member.issym() else PurePosixPath("/")
            link = PurePosixPath("/" + os.path.normpath(base / member.linkname).lstrip("/"))
            if path in routes or link in targets or link in parents or not targets.keys().isdisjoint(link.parents):
                raise SystemExit("sbx: a guest link redirects or aliases a share target")
        if path in parents:
            if not member.isdir() or member.mode & 0o022:
                raise SystemExit("sbx: share target requires safe guest directories without links")
        elif path in targets:
            # Container 1.8 leaves empty root-owned mount points on a previously started disk.
            matches = member.isdir() if targets[path] == "directory" else member.isreg()
            if not stopped or not matches or member.uid or member.size or member.mode & 0o022:
                raise SystemExit("sbx: unsafe or occupied share target; cannot hide existing guest data")
        elif not targets.keys().isdisjoint(path.parents):
            raise SystemExit("sbx: share target would hide existing guest data")
        else:
            continue
        pending.remove(path)
    if stopped and pending:
        raise SystemExit("sbx: missing share mount point on stopped disk; check the disk before retrying")
    # tarfile also stops on a bad header after the first member. Require a real end marker.
    archive.fileobj.seek(archive.offset)
    if archive.fileobj.read(1024) != bytes(1024):
        raise ValueError
    while padding := archive.fileobj.read(65536):
        if any(padding):
            raise ValueError


def verify_image_targets(container: Path, instance: Instance) -> None:
    generation = instance.generation
    with _archive(container, ["image", "save", "--platform", "linux/arm64"], generation["stage"]) as image:
        def blob(digest: str):
            if not isinstance(digest, str):
                raise ValueError
            member = image.getmember("blobs/" + digest.replace(":", "/"))
            if not member.isreg():
                raise ValueError
            data = image.extractfile(member)
            if "sha256:" + hashlib.file_digest(data, "sha256").hexdigest() != digest:
                raise ValueError
            data.seek(0)
            return data

        identity = generation["identity"]
        with blob(identity["manifest"]) as manifest:
            layers = json.load(manifest, object_pairs_hook=require_unique_keys)["layers"]
        if not isinstance(layers, list) or len(layers) != len(identity["layers"]):
            raise ValueError
        # Reject collisions even in lower layers rather than replaying overlay operations on the host.
        for layer in layers:
            with blob(layer["digest"]) as data, tarfile.open(fileobj=data, mode="r:*") as archive:
                _check_targets(archive, instance, stopped=False)


def verify_stopped_targets(container: Path, instance: Instance) -> None:
    if not any(mount.is_additional for mount in instance.mounts):
        return
    with _archive(container, ["export"], instance.name) as archive:
        _check_targets(archive, instance, stopped=True)
