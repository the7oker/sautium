"""MetaBrainz's word on the checksums of its dumps, told from anybody else's.

A dump's archives may come from any hand (mb_dump_load takes them from the
project's own mirror): what makes them MetaBrainz's is SHA256SUMS, and what
makes that MetaBrainz's is SHA256SUMS.asc, a detached OpenPGP signature by the
key it signs every dump with. Read here as GnuPG writes one, by `cryptography`
alone: no gpg program and no GPL library. What cannot be read is no signature
(`NotSigned`), and who asked goes to MetaBrainz's own server.

The key is pinned. MetaBrainz names it, its fingerprint in full, at
https://musicbrainz.org/doc/MusicBrainz_Database/Download and offers it at no
address of its own; the numbers below are keyserver.ubuntu.com's of 2026-12-27,
and tests/test_metabrainz_key.py computes the fingerprint from them.
"""

import base64
from datetime import datetime, timedelta, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

FINGERPRINT = "D5E63B4BDCCE195642948684B8FC2375C777580F"
MADE_AT = 1347989918            # the key's own time, which its fingerprint covers
_KEY = serialization.load_pem_public_key(b"""\
-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAnar+TqKzWfYDtSZMC8b4
BP/f5Xal0FALqdBy/QJbfRjxdETT9uaTg6wlwuAAEM13AZxOTv0ctGPK2a8JRYdd
HpuGenC8p5TxxAmNIvN8cukyjC3Gq6Vtg0XS4gBAPajMk5ZifTBrA60Zz1F8Gb72
4f2wIu1I0+UiYgzaLbZGdKlyTbO9ZKqcyG9Cr2cEVg5SQ9eo1zmIdSWFo93i4nIb
U1QHa+9fOvcmeioQZ9Ufpxz5hFS3b7++t0Il70gv+k3B9PjkxmmGENYL1QCITNrc
tDAAR3yDORRENyPVVZBJeHMEr5ofbtjTtX6oFF9AiH1WNi0fN3pEEW+ypwgwx7e7
QQIDAQAB
-----END PUBLIC KEY-----
""")

# A version is the time its export began, and it is signed as the export ends,
# hours later. The sums name files and no version: without this a copy could
# offer an old dump, rightly signed, under a new version's name
SIGNED_WITHIN = timedelta(days=3)

_BEGIN, _END = b"-----BEGIN PGP SIGNATURE-----", b"-----END PGP SIGNATURE-----"
_HASHES = {8: hashes.SHA256(), 9: hashes.SHA384(), 10: hashes.SHA512()}
_SIGNED_AT = 2                  # the subpacket that holds the signature's time


class NotSigned(ValueError):
    """The checksums do not bear MetaBrainz's signature, of this version."""


def version_time(version: str) -> datetime:
    """When the export of `version`, a dump's name, began."""
    return datetime.strptime(version, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)


def verify(sums: bytes, signature: bytes, version: str) -> None:
    """NotSigned, unless `signature`, the text of an .asc file, is
    MetaBrainz's of `sums`, made as the export of `version` ended."""
    try:
        signed_at, covered, digest, value = _read(signature)
    except (ValueError, IndexError, KeyError) as e:
        raise NotSigned(f"no signature that can be read: {e!r}") from e
    try:
        _KEY.verify(value.rjust(_KEY.key_size // 8, b"\0"), sums + covered, padding.PKCS1v15(), digest)
    except InvalidSignature as e:
        raise NotSigned("not signed by MetaBrainz's key") from e
    if not timedelta(0) <= signed_at - version_time(version) <= SIGNED_WITHIN:
        raise NotSigned(f"signed {signed_at:%Y-%m-%d %H:%M}: the checksums of another version than {version}")


def _read(signature: bytes):
    """(when it was made, the bytes of its own it covers beside the file's,
    the hash, the RSA value) of an armoured version 4 signature of a file."""
    armour = signature.replace(b"\r\n", b"\n").partition(_BEGIN)[2].partition(_END)[0]
    raw = base64.b64decode(armour.partition(b"\n\n")[2].partition(b"\n=")[0])       # "=": the armour's own checksum
    size_bytes = {0x88: 1, 0x89: 2}[raw[0]]
    packet = raw[1 + size_bytes:]
    if len(packet) != int.from_bytes(raw[1:1 + size_bytes], "big"):
        raise ValueError("cut short, or more than one")
    version, kind, algorithm = packet[:3]
    if (version, kind, algorithm) != (4, 0, 1):
        raise ValueError(f"version {version}, kind {kind}, algorithm {algorithm}")
    head = 6 + int.from_bytes(packet[4:6], "big")
    signed_at, at = None, 6
    while at < head:
        length = packet[at]
        if packet[at + 1] & 0x7F == _SIGNED_AT:
            if length != 5:
                raise ValueError(f"a time of {length - 1} bytes")
            signed_at = datetime.fromtimestamp(int.from_bytes(packet[at + 2:at + 1 + length], "big"), timezone.utc)
        at += 1 + length
    if signed_at is None:
        raise ValueError("it names no time")
    unhashed = int.from_bytes(packet[head:head + 2], "big")
    value = packet[head + 2 + unhashed + 2 + 2:]        # past the hash's first two bytes and the value's bit count
    return signed_at, packet[:head] + b"\x04\xff" + head.to_bytes(4, "big"), _HASHES[packet[3]], value
