"""An OpenPGP detached signature as GnuPG writes one over a dump's checksums,
made with a throwaway key: what tests of backend/metabrainz_key.py sign with,
the ones GnuPG would not write among them."""

import base64
from datetime import datetime
from typing import Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa


def new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def made(at: datetime, size: int = 4) -> bytes:
    """The subpacket that says when a signature was made."""
    return bytes([1 + size, 2]) + int(at.timestamp()).to_bytes(size, "big")


def sign(key: rsa.RSAPrivateKey, data: bytes, at: datetime, headers: str = "", *, kind: int = 0,
         digest=(10, hashes.SHA512()), hashed: Optional[bytes] = None, unhashed: bytes = b"\x09\x10" + bytes(8),
         after: bytes = b"") -> bytes:
    """`hashed` and `unhashed`: the subpackets the signature covers and those anybody may change; `after`: what
    follows it."""
    hashed = made(at) if hashed is None else hashed
    head = bytes([4, kind, 1, digest[0]]) + len(hashed).to_bytes(2, "big") + hashed
    value = key.sign(data + head + b"\x04\xff" + len(head).to_bytes(4, "big"), padding.PKCS1v15(), digest[1])
    packet = head + len(unhashed).to_bytes(2, "big") + unhashed + b"\0\0" + (2048).to_bytes(2, "big") + value
    body = base64.encodebytes(b"\x89" + len(packet).to_bytes(2, "big") + packet + after).decode()
    return f"-----BEGIN PGP SIGNATURE-----\n{headers}\n{body}=AAAA\n-----END PGP SIGNATURE-----\n".encode()
