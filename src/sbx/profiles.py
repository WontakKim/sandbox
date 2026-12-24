import base64
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, field
from hashlib import sha256
import os
from pathlib import Path
import re
import ssl
import stat

from .settings import (
    get_file_version,
    open_private_directory,
    validate_private_permissions,
    validate_user_name,
)


@dataclass(frozen=True)
class Profile:
    name: str
    certificates: tuple[tuple[str, bytes], ...] = field(repr=False)

    @property
    def fingerprint(self) -> str:
        # Neither names nor public PEM data can contain a NUL.
        digest = sha256(self.name.encode())
        for filename, data in self.certificates:
            digest.update(b"\0" + filename.encode() + b"\0" + data)
        return digest.hexdigest()


def read_certificate(certs: int, filename: str) -> bytes:
    def open_file(path: str, flags: int) -> int:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=certs)

    with open(filename, "rb", opener=open_file) as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"{filename!r} must be a regular file without links")
        validate_private_permissions(filename, info)
        data = file.read()

    invalid = f"{filename!r} must contain one public PEM CA certificate"
    lines = data.replace(b"\r\n", b"\n").removesuffix(b"\n").split(b"\n")
    if (
        not all(lines)
        or lines[0] != b"-----BEGIN CERTIFICATE-----"
        or lines[-1] != b"-----END CERTIFICATE-----"
    ):
        raise ValueError(invalid)
    body = b"".join(lines[1:-1])
    # Use an empty store per file. OpenSSL can accept trailing data after a certificate.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        der = base64.b64decode(body, validate=True)
        context.load_verify_locations(cadata=der)
    except (ValueError, ssl.SSLError):
        raise ValueError(invalid) from None
    if base64.b64encode(der) != body or context.get_ca_certs(binary_form=True) != [der]:
        raise ValueError(invalid)
    return data


def validate_certificate_names(filenames: list[str]) -> None:
    if not filenames:
        raise ValueError("expected a public CA certificate in certs/")
    if len(set(map(str.casefold, filenames))) != len(filenames):
        raise ValueError("ambiguous certificate filenames: names must differ by more than case")
    for filename in filenames:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*\.crt", filename):
            raise ValueError(f"unsafe certificate filename: {filename!a}")


def get_certificate_versions(certs: int, filenames: list[str]) -> list[tuple[int, ...]]:
    return [get_file_version(os.stat(file, dir_fd=certs, follow_symlinks=False)) for file in filenames]


def _capture_profile(profiles: int, name: str) -> Profile:
    validate_user_name(name)
    with open_private_directory(name, profiles) as profile:
        if os.listdir(profile) != ["certs"]:
            raise ValueError(f"profile {name!r} must contain only a certs/ directory")
        with open_private_directory("certs", profile) as certs:
            filenames = sorted(os.listdir(certs))
            validate_certificate_names(filenames)
            before = get_certificate_versions(certs, filenames)
            certificates = tuple((file, read_certificate(certs, file)) for file in filenames)
            if get_certificate_versions(certs, filenames) != before:
                raise ValueError(f"profile {name!r} changed during capture; retry")
            return Profile(name, certificates)


@contextmanager
def open_profiles() -> Iterator[int]:
    with open_private_directory(Path.home() / ".sandbox", check_entries=False) as root:
        with open_private_directory("profiles", root) as profiles:
            yield profiles


def capture_profile(name: str) -> Profile:
    with open_profiles() as profiles:
        if [entry for entry in os.listdir(profiles) if entry.casefold() == name] != [name]:
            raise ValueError(f"unknown or ambiguous profile: {name!r}")
        return _capture_profile(profiles, name)


def get_profile_inventory(*, include_invalid: bool) -> tuple[list[tuple[str, str, str]], list[str]]:
    with ExitStack() as stack:
        try:
            profiles = stack.enter_context(open_profiles())
        except FileNotFoundError:
            return [], []
        names = sorted(os.listdir(profiles))
        spellings = Counter(map(str.casefold, names))
        rows = []
        warnings = []
        for name in names:
            try:
                if include_invalid and spellings[name] > 1:
                    raise ValueError("ambiguous profile name: names must differ by more than case")
                profile = _capture_profile(profiles, name)
            except (OSError, ValueError) as error:
                cause = str(error)
                if not include_invalid:
                    raise ValueError(f"profile {name!a}: {cause}") from None
                if not cause.startswith(("invalid name ", "reserved name: ", "profile ")):
                    cause = f"profile {name!a}: {cause}"
                warnings.append(cause)
                display_name = ascii(name) if " " in name or not name.isascii() else name
                rows.append((display_name, "?", "invalid"))
            else:
                rows.append((name, str(len(profile.certificates)), "valid"))
        return rows, warnings
