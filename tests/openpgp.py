"""An OpenPGP detached signature as GnuPG writes one over a dump's checksums,
made with a throwaway key: what tests of backend/metabrainz_key.py sign with."""

import base64
from datetime import datetime

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa


def new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def sign(key: rsa.RSAPrivateKey, data: bytes, at: datetime, headers: str = "") -> bytes:
    hashed = b"\x05\x02" + int(at.timestamp()).to_bytes(4, "big")
    head = bytes([4, 0, 1, 10]) + len(hashed).to_bytes(2, "big") + hashed
    value = key.sign(data + head + b"\x04\xff" + len(head).to_bytes(4, "big"), padding.PKCS1v15(), hashes.SHA512())
    unhashed = b"\x09\x10" + bytes(8)
    packet = head + len(unhashed).to_bytes(2, "big") + unhashed + b"\0\0" + (2048).to_bytes(2, "big") + value
    body = base64.encodebytes(b"\x89" + len(packet).to_bytes(2, "big") + packet).decode()
    return f"-----BEGIN PGP SIGNATURE-----\n{headers}\n{body}=AAAA\n-----END PGP SIGNATURE-----\n".encode()
