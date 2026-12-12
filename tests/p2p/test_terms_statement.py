"""The terms statement a lyric pull carries (desktop/p2p/terms.py,
LEGAL-TERMS-1 § 4): one per version the owner accepted, signed by the
node's key; a holder takes the newest that its own code holds the text of,
signed by the request's key over that text's hash — no state. Pure logic."""

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from desktop.p2p import terms
from tests.p2p.sealed_records import TERMS_TEXT, pub

OLDER = "ef" * 32


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setattr(terms, "TEXTS", {1: OLDER, 2: TERMS_TEXT})
    return Ed25519PrivateKey.generate()


def test_the_statement_is_the_version_the_texts_hash_and_the_time():
    assert terms.statement(2, TERMS_TEXT, 1765500000) == (
        f"sautium-terms:v1:2:{TERMS_TEXT}:1765500000").encode()


def test_a_holder_takes_the_newest_version_it_holds_the_text_of(key):
    header = terms.header_value(key.sign, [(3, "12" * 32, 1765600000), (2, TERMS_TEXT, 1765500000),
                                           (1, OLDER, 1765400000)])
    assert header.count(",") == 2
    # version 3 is a text this release does not hold: its statement is not checked
    assert terms.verified_version(header, pub(key)) == 2


def test_no_statement_checks_out_for_another_key_or_another_text(key):
    other = Ed25519PrivateKey.generate()
    header = terms.header_value(key.sign, [(2, TERMS_TEXT, 1765500000)])
    assert terms.verified_version(header, pub(other)) is None
    assert terms.verified_version(header, None) is None             # an unsigned request
    forged = terms.header_value(key.sign, [(2, OLDER, 1765500000)])  # the hash of another text
    assert terms.verified_version(forged, pub(key)) is None
    assert terms.verified_version("2:" + TERMS_TEXT + ":1:" + "00" * 64, pub(key)) is None
    assert terms.verified_version("garbage", pub(key)) is None
    assert terms.verified_version(None, pub(key)) is None


def test_no_accepted_version_makes_no_header(key):
    assert terms.header_value(key.sign, []) is None


def test_the_code_holds_no_terms_text_until_the_terms_slice():
    """Until LEGAL-TERMS-1 ships its text no owner can accept one: no node
    signs, serves or pulls a lyric vector."""
    assert terms.TEXTS == {}
