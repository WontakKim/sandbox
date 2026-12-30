from dataclasses import dataclass, field
from hashlib import sha256
import os
from pathlib import Path
import shutil
import ssl
import subprocess


@dataclass(frozen=True)
class HostCAs:
    certificates: tuple[bytes, ...] = field(repr=False)

    @property
    def fingerprint(self) -> str:
        return sha256(b"".join(self.certificates)).hexdigest()


def capture_host_cas() -> HostCAs:
    builder = shutil.which("sbx-builder")
    if not builder:
        raise ValueError("install sbx-builder on PATH to read host CAs")
    env = {key: os.environ[key] for key in ("HOME", "CFFIXED_USER_HOME", "TMPDIR") if key in os.environ}
    try:
        result = subprocess.run(
            [Path(builder).absolute(), "host-cas"], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("sbx-builder timed out reading macOS trust settings") from None
    if result.returncode:
        raise ValueError("sbx-builder could not read macOS trust settings")
    end = b"-----END CERTIFICATE-----\n"
    *parts, trailer = result.stdout.split(end)
    if trailer:
        raise ValueError("incomplete host CA bundle")
    certificates = tuple(part + end for part in parts)
    for pem in certificates:
        # Match the helper's canonical envelope and exactly one CA: OpenSSL accepts trailing data.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        try:
            der = ssl.PEM_cert_to_DER_cert(pem.decode("ascii"))
            context.load_verify_locations(cadata=der)
        except (ValueError, ssl.SSLError):
            raise ValueError("invalid host CA certificate") from None
        if ssl.DER_cert_to_PEM_cert(der).encode() != pem or context.get_ca_certs(binary_form=True) != [der]:
            raise ValueError("expected one public host CA per PEM block")
    return HostCAs(certificates)


def get_host_cas(defaults: dict, use_config: bool) -> HostCAs | None:
    if use_config and defaults.get("trust_host_cas", True):
        return capture_host_cas()
    return None


def has_current_host_cas(snapshot: HostCAs | None) -> bool:
    if snapshot is None:
        return True
    try:
        return capture_host_cas() == snapshot
    except (OSError, ValueError):
        return False
