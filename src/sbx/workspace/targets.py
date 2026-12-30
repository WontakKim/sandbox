from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
import zlib

from ..runtime.container import Instance, require_unique_keys
from ..state import operation_export


_ARCHIVE_ERRORS = (OSError, ValueError, EOFError, KeyError, TypeError, RecursionError, tarfile.TarError, zlib.error)


@contextmanager
def _archive(container: Path, reference: str) -> Iterator[tarfile.TarFile]:
    try:
        with operation_export("archive.tar") as (output, folder):
            result = subprocess.run(
                [container, "image", "save", "--platform", "linux/arm64", "--output", output, reference],
                env={**os.environ, "TMPDIR": str(output.parent)},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, umask=0o077,
            )
            if result.returncode:
                raise ValueError
            fd = os.open(output.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            with os.fdopen(fd, "rb") as file, tarfile.open(fileobj=file, mode="r:") as archive:
                yield archive
    except _ARCHIVE_ERRORS:
        raise SystemExit(f"sbx: cannot verify share targets for {reference}; check disk space and Apple Container") from None


def target_kinds(instance: Instance) -> dict[str, str]:
    return {mount.destination: "directory" if mount.kind == "transcripts" else mount.kind for mount in instance.mounts}


def _check_targets(
    archive: tarfile.TarFile, instance: Instance, destinations: dict[str, str],
    *, links: dict[PurePosixPath, PurePosixPath] | None = None,
) -> None:
    targets = {PurePosixPath(path): kind for path, kind in destinations.items()}
    parents = {parent for target in targets for parent in target.parents if parent != PurePosixPath("/")}
    pending = parents | targets.keys()
    # An earlier redirected mount could replace an otherwise safe parent before this mount is prepared.
    companions = {PurePosixPath("/workspace"), *(PurePosixPath(m.destination) for m in instance.mounts)}
    routes = companions | {parent for target in companions for parent in target.parents}
    if links is None:
        links = {}
    # Keep the archive seekable for the end-marker check without caching every header.
    while member := archive.next():
        archive.members.clear()
        path = PurePosixPath("/" + member.name.lstrip("/"))
        if ".." in path.parts:
            raise ValueError
        if member.issym() or member.islnk():
            base = path.parent if member.issym() else PurePosixPath("/")
            links[path] = PurePosixPath("/" + str(base / member.linkname).lstrip("/"))
            link = PurePosixPath(os.path.normpath(links[path]))
            if path in routes or link in targets or link in parents or not targets.keys().isdisjoint(link.parents):
                raise SystemExit("sbx: a guest link redirects or aliases a share target")
        if path in parents:
            if not member.isdir() or member.mode & 0o022:
                raise SystemExit("sbx: share target requires safe guest directories without links")
        elif path in targets:
            raise SystemExit("sbx: occupied share target; cannot hide existing guest data")
        elif not targets.keys().isdisjoint(path.parents):
            raise SystemExit("sbx: share target would hide existing guest data")
        else:
            continue
        pending.remove(path)
    # Linux resolves up to 40 symlinks, following each hop before interpreting '..'.
    for link in links.values():
        path = PurePosixPath("/")
        parts = list(reversed(link.parts))
        hops = 0
        while parts and hops < 40:
            part = parts.pop()
            path = path.parent if part == ".." else path / part
            if path in targets or (not parts and path in parents):
                raise SystemExit("sbx: a guest link redirects or aliases a share target")
            if path in links:
                parts.extend(reversed(links[path].parts))
                hops += 1
    # tarfile also stops on a bad header after the first member. Require a real end marker.
    archive.fileobj.seek(archive.offset)
    if archive.fileobj.read(1024) != bytes(1024):
        raise ValueError
    while padding := archive.fileobj.read(65536):
        if any(padding):
            raise ValueError


def verify_image_targets(container: Path, instance: Instance) -> None:
    generation = instance.generation
    with _archive(container, generation["stage"]) as image:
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
        links = {}
        targets = target_kinds(instance)
        for layer in layers:
            with blob(layer["digest"]) as data, tarfile.open(fileobj=data, mode="r:*") as archive:
                _check_targets(archive, instance, targets, links=links)
