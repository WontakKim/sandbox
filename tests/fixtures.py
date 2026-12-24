from contextlib import contextmanager
import os
import stat
from unittest.mock import patch


# Synthetic public test certificates; the signing keys were discarded at generation.
CA = b"""-----BEGIN CERTIFICATE-----
MIIBPzCB5qADAgECAgkArgUxcDOuwLEwCgYIKoZIzj0EAwIwGzEZMBcGA1UEAwwQ
c2J4LVRSVUUuaW52YWxpZDAeFw0yNjEyMjIwNzQ3MTZaFw0zNjEyMTkwNzQ3MTZa
MBsxGTAXBgNVBAMMEHNieC1UUlVFLmludmFsaWQwWTATBgcqhkjOPQIBBggqhkjO
PQMBBwNCAARa1p1BVmmKifqeihHddBCkmYiL2TeAuTGazffK+a7eFi/4/SGLPVDt
YGrInNN1E1B1+vRxEqNFx0KKD1v3MSopoxMwETAPBgNVHRMBAf8EBTADAQH/MAoG
CCqGSM49BAMCA0gAMEUCIEc5pV3r7CenU/DBk7uG+QqMyfXCm9RcBircraccwtq8
AiEA6g7CIePK16GHrb9d5659cZK5wz7Gh4QjZ/LEhmqdk44=
-----END CERTIFICATE-----
"""

OTHER_CA = b"""-----BEGIN CERTIFICATE-----
MIIBMjCB2KADAgECAgEqMAoGCCqGSM49BAMCMA8xDTALBgNVBAMMBHJvb3QwIBcN
MjYxMjI0MTc1MzE5WhgPMjEwOTAyMTIxNzUzMTlaMA8xDTALBgNVBAMMBHJvb3Qw
WTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAARhGg0dcUrznZ/eruzqq8irAbFLrCKq
SwxbVSJJFMy3CYGGc5SfNpe3PXSzREtc8vllZBj+S5iWBqF09Nv2H+GPoyMwITAP
BgNVHRMBAf8EBTADAQH/MA4GA1UdDwEB/wQEAwIBBjAKBggqhkjOPQQDAgNJADBG
AiEAwvtdi7SBZ3WCmjbtENMikuKnev6jTxSPHFNXJbXJemICIQDLixBF8LDRbQVB
twH6Vw/SZlNn0kgYNNN9xaf2p7v0RA==
-----END CERTIFICATE-----
"""

LEAF = b"""-----BEGIN CERTIFICATE-----
MIIBPjCB5aADAgECAgkAmZqs43dGI4YwCgYIKoZIzj0EAwIwHDEaMBgGA1UEAwwR
c2J4LUZBTFNFLmludmFsaWQwHhcNMjYxMjIyMDc0NzE2WhcNMzYxMjE5MDc0NzE2
WjAcMRowGAYDVQQDDBFzYngtRkFMU0UuaW52YWxpZDBZMBMGByqGSM49AgEGCCqG
SM49AwEHA0IABH68GWKcmvForDoi0zrjNKuoDVPKmE5yXWvFKNuWVJ4oL+fkSUdS
huFHjwhLiGhzvBgpox6dV0uQv8p6+EUzOROjEDAOMAwGA1UdEwEB/wQCMAAwCgYI
KoZIzj0EAwIDSAAwRQIhALcEI47LQPF3WJAwDkhrUoCxUNi0bjVsZwMvYxaH9vyh
AiAmWf77NLmxreSppH7MESZQOQ6zjPTQrJFtkhzCfPnpXQ==
-----END CERTIFICATE-----
"""


@contextmanager
def simulate_owner(path, uid):
    target = path.stat()

    def with_owner(read_stat):
        def get_status(*args, **kwargs):
            info = read_stat(*args, **kwargs)
            if not os.path.samestat(info, target):
                return info
            # The pickle arguments preserve nanosecond timestamps without duplicating tuple fields.
            values, metadata = info.__reduce__()[1]
            fields = list(values)
            fields[stat.ST_UID] = uid
            return os.stat_result(fields, metadata)

        return get_status

    with patch("os.stat", with_owner(os.stat)), patch("os.fstat", with_owner(os.fstat)):
        yield
