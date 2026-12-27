"""MetaBrainz's signature of a dump's checksums (backend/metabrainz_key.py):
the real one of a real dump holds under the pinned key, and nothing else does."""

import hashlib
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

metabrainz_key = pytest.importorskip("metabrainz_key")
from tests import openpgp  # noqa: E402

# As MetaBrainz's server gave them on 2026-12-27
VERSION = "20261226-002605"
SUMS = b"""\
ad425e2112cf728ce8e3611aab76415886715735d7aeb2d53e262a1fc1f23e98 *mbdump-cdstubs.tar.bz2
ada4934bb8e57ca0496803518f708cb69379ca41d4f6e7e26d61bf7f127e296c *mbdump-cover-art-archive.tar.bz2
67dd9761a30fa2ba2d57aae88d81e2ff942440420d65d05f3925305f9815c310 *mbdump-derived.tar.bz2
87ba6ed98b3faaf49056a1c163c8d8f611144231feaafb3b9616f1687e23bd24 *mbdump-documentation.tar.bz2
6e53644ca55c5e32fed6a15f1a57eb745d578547b85cbb35da23ff6cf76cc151 *mbdump-editor.tar.bz2
3990d4d6c1cba6e70cb86f7bb1cde864a923b2ac35e7dbd64a1765df303b3fe9 *mbdump-edit.tar.bz2
5bbee471aaa7bf8d64a70e86b1ddb91a8b30ed87e13a0a4f2168942351af42e3 *mbdump-event-art-archive.tar.bz2
77d7308f2df57ad616e8e86f53ad80d9b4fc9530aafff7eec0c0eafc757741d1 *mbdump-stats.tar.bz2
d1dc8b31acdb7f6ff2de41c3e9483e6696752911ef89c85374fc7dfe649071c0 *mbdump.tar.bz2
6600a7e03f1951e4843b6656ce8b6da255098fdd7deb6ccfa5236c6eb964bbab *mbdump-wikidocs.tar.bz2
"""
SIGNATURE = b"""\
-----BEGIN PGP SIGNATURE-----

iQEzBAABCgAdFiEE1eY7S9zOGVZClIaEuPwjdcd3WA8FAmsvTPoACgkQuPwjdcd3
WA97Fgf/ZGLVF+xWb63L2eKHqvH16md0ODKTIyy74rNsYLaA5eQYgUq/RaGXUq17
lDWfejkHsr7EXbi5lA/Ytc/fNxJ1crw3j5+pzzEhQ65nL+R6MW3lybTrXyFWmU1/
wmygJcGE7euTf8HJX6VJMXrjd77vRqMvmRQ54UaxKI+7EmlcLZGslq8Fm5/NoWx8
9YObGV3fFMo4w1ogf1pyx+4LrV/cGczI3OuIechJufw23FobwVr5R07tBoTP8oyK
j6CxRjuu/0JyuPDHH6R16RUKpu+euvG29w61bDja5iky1eC3JHk/qkeZxMjabnFx
51afX6xio8bd2oXwvFf2nG4SeIB+nw==
=lxk6
-----END PGP SIGNATURE-----
"""
SIGNED_AT = datetime(2026, 12, 26, 5, 13, 30, tzinfo=timezone.utc)
LONG_AGO = SIGNED_AT - timedelta(days=365)


def test_the_pinned_key_is_the_one_whose_fingerprint_metabrainz_publishes():
    """An OpenPGP fingerprint is the SHA-1 of the key's time, its algorithm and its numbers."""
    numbers = metabrainz_key._KEY.public_numbers()

    def mpi(value):
        return value.bit_length().to_bytes(2, "big") + value.to_bytes((value.bit_length() + 7) // 8, "big")
    packet = b"\x04" + metabrainz_key.MADE_AT.to_bytes(4, "big") + b"\x01" + mpi(numbers.n) + mpi(numbers.e)
    printed = "D5E6 3B4B DCCE 1956 4294  8684 B8FC 2375 C777 580F"        # musicbrainz.org's page of the downloads
    assert hashlib.sha1(b"\x99" + len(packet).to_bytes(2, "big") + packet).hexdigest().upper() \
        == metabrainz_key.FINGERPRINT == printed.replace(" ", "")


def test_the_signature_of_a_real_dump_holds():
    metabrainz_key.verify(SUMS, SIGNATURE, VERSION)
    metabrainz_key.verify(SUMS, SIGNATURE.replace(b"\n", b"\r\n"), VERSION)


@pytest.mark.parametrize("sums, signature, version", [
    (SUMS.replace(b"d1dc8b31", b"d1dc8b32"), SIGNATURE, VERSION),
    (SUMS + b"\n", SIGNATURE, VERSION),
    (b"", SIGNATURE, VERSION),
    (SUMS, SIGNATURE.replace(b"iQEz", b"iQEy"), VERSION),
    (SUMS, SIGNATURE.replace(b"ZGLVF", b"ZGLVE"), VERSION),
    (SUMS, SIGNATURE[:300], VERSION),
    (SUMS, b"", VERSION),
    (SUMS, b"<html>404</html>", VERSION),
    (SUMS, b"\xff\xfe" * 200, VERSION),
    (SUMS, SIGNATURE, "20270126-002605"),
    (SUMS, SIGNATURE, "20261227-002605"),
    (SUMS, SIGNATURE, "20261222-002605"),
], ids=["another sum", "a byte more", "nothing signed", "its length", "its value", "cut short", "empty", "a page",
        "no text", "a month later's name", "a day later's name", "four days before's name"])
def test_nothing_else_does(sums, signature, version):
    with pytest.raises(metabrainz_key.NotSigned):
        metabrainz_key.verify(sums, signature, version)


def test_another_key_signs_for_nobody(monkeypatch):
    mine, at = openpgp.new_key(), SIGNED_AT
    signature = openpgp.sign(mine, SUMS, at)
    with pytest.raises(metabrainz_key.NotSigned, match="not signed by MetaBrainz's key"):
        metabrainz_key.verify(SUMS, signature, VERSION)
    monkeypatch.setattr(metabrainz_key, "_KEY", mine.public_key())          # and what the tests sign with is one
    metabrainz_key.verify(SUMS, signature, VERSION)
    metabrainz_key.verify(SUMS, openpgp.sign(mine, SUMS, at, "Version: GnuPG v1\n"), VERSION)


@pytest.mark.parametrize("after, holds", [
    (timedelta(0), True), (timedelta(days=3), True), (timedelta(seconds=-1), False), (timedelta(days=3, seconds=1), False)])
def test_the_checksums_are_signed_as_their_export_ends(monkeypatch, after, holds):
    mine = openpgp.new_key()
    monkeypatch.setattr(metabrainz_key, "_KEY", mine.public_key())
    signature = openpgp.sign(mine, SUMS, metabrainz_key.version_time(VERSION) + after)
    if holds:
        return metabrainz_key.verify(SUMS, signature, VERSION)
    with pytest.raises(metabrainz_key.NotSigned, match="another version"):
        metabrainz_key.verify(SUMS, signature, VERSION)


@pytest.mark.parametrize("forged", [
    {"hashed": openpgp.made(LONG_AGO), "unhashed": openpgp.made(SIGNED_AT)},
    {"hashed": b"", "unhashed": openpgp.made(SIGNED_AT)},
    {"kind": 1},
    {"digest": (2, hashes.SHA1())},
    {"after": b"\x89\0\0"},
    {"hashed": openpgp.made(SIGNED_AT, size=8)},
    {"hashed": b"\x09\x02" + b"\xff" * 8},
    {"hashed": b"\x01\x02"},
], ids=["its time where nothing vouches for it, beside an old one", "its time only there", "of a text", "by SHA-1",
        "two of them", "a time of eight bytes", "a time that cannot be", "a time of no bytes"])
def test_only_the_form_metabrainz_signs_in_counts(monkeypatch, forged):
    """Each rightly signed by the key: an old list under a new name, or a door nobody needs open."""
    mine = openpgp.new_key()
    monkeypatch.setattr(metabrainz_key, "_KEY", mine.public_key())
    metabrainz_key.verify(SUMS, openpgp.sign(mine, SUMS, SIGNED_AT), VERSION)
    with pytest.raises(metabrainz_key.NotSigned):
        metabrainz_key.verify(SUMS, openpgp.sign(mine, SUMS, SIGNED_AT, **forged), VERSION)
