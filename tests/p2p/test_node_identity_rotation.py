"""Pure-logic tests for the identity rotation core (desktop/node_identity)."""
import base64
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from desktop import node_identity as ni

pytestmark = pytest.mark.skipif(not ni.HAS_CRYPTO, reason="cryptography missing")


def _key(username, password):
    return ni.key_from_seed(ni.derive_seed(username, password))


def _rotate(tmp: Path, username, password, anonymous=False):
    """A rotation as device_auth runs it: the key made from the pair (a
    random one with no password), the new sign-in hash beside it."""
    if not password:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        return ni.rotate_identity(tmp, username, Ed25519PrivateKey.generate(), True, None)
    return ni.rotate_identity(tmp, username, _key(username, password), anonymous,
                              ni.signin_hash(password))


def _mint(tmp: Path, username="first", password="hunter2xx", email="v@example.com"):
    private = _key(username, password)
    pub_hex = ni.public_hex(private)
    info = {**ni.account_info(username, private, email=email, email_verified=True)}
    ni._save_keypair(private, info, tmp)
    ni.write_account(tmp, {**ni.new_account(username, password, source="form", email=email),
                           "pubkey": pub_hex})
    (tmp / "birth_certificate.json").write_text('{"pubkey": "%s"}' % pub_hex)
    (tmp / "identity_proof.json").write_text('{"pubkey": "%s"}' % pub_hex)
    return pub_hex


def test_rotation_archives_the_old_identity_and_signs_the_notice(tmp_path):
    old_pub = _mint(tmp_path)
    account_id = ni.read_account(tmp_path)["account_id"]
    result = _rotate(tmp_path, "second", "correct-horse")
    info, rotation = result["info"], result["rotation"]
    account = ni.read_account(tmp_path)
    assert account["account_id"] == account_id and account["username"] == "second"
    assert account["pubkey"] == info["public_key_hex"] and ni.signin_matches(account["signin"], "correct-horse")

    assert info["public_key_hex"] != old_pub
    assert info["username"] == "second" and info["invite_code"].startswith("second#")
    assert info["email"] == "v@example.com" and info["email_verified"] is False
    assert info["previous"][0]["public_key_hex"] == old_pub
    assert json.loads((tmp_path / "node_info.json").read_text()) == info

    archive = tmp_path / ni.PREVIOUS_DIRNAME / info["previous"][0]["dir"]
    for name in ni._ARCHIVED_FILES:
        assert (archive / name).exists(), name
        assert not (tmp_path / name).exists() or name.startswith("node_"), name
    assert not (tmp_path / "birth_certificate.json").exists()   # the new key fetches its own
    assert not (tmp_path / "identity_proof.json").exists()

    message = base64.b64decode(rotation["message"])
    notice = ni.parse_rotation_notice(
        message, bytes.fromhex(rotation["old_signature"]),
        bytes.fromhex(rotation["new_signature"]))
    assert notice["old_public_key"] == old_pub
    assert notice["new_public_key"] == info["public_key_hex"]
    assert notice["new_invite_code"] == info["invite_code"]
    assert ni.rotation_record(old_pub, tmp_path) == rotation


def test_notice_needs_both_keys_and_untouched_bytes(tmp_path):
    _mint(tmp_path)
    rotation = _rotate(tmp_path, "second", "correct-horse")["rotation"]
    message = base64.b64decode(rotation["message"])
    old_sig = bytes.fromhex(rotation["old_signature"])
    new_sig = bytes.fromhex(rotation["new_signature"])

    assert ni.parse_rotation_notice(message, old_sig, new_sig) is not None
    assert ni.parse_rotation_notice(message, new_sig, old_sig) is None      # swapped
    assert ni.parse_rotation_notice(message, old_sig, old_sig) is None      # no possession
    tampered = json.loads(message)
    tampered["new_public_key"] = "ab" * 32
    assert ni.parse_rotation_notice(
        json.dumps(tampered, separators=(",", ":"), sort_keys=True).encode(),
        old_sig, new_sig) is None
    # a body re-serialised differently is not the signed message
    assert ni.parse_rotation_notice(json.dumps(json.loads(message)).encode(),
                                    old_sig, new_sig) is None


def test_retired_seeds_come_newest_first_and_chain(tmp_path):
    first = _mint(tmp_path)
    second = _rotate(tmp_path, "second", "correct-horse")["info"]["public_key_hex"]
    third = _rotate(tmp_path, "third", "", True)

    assert third["info"]["anonymous"] is True
    previous = ni.previous_identities(tmp_path)
    assert [e["public_key_hex"] for e in previous] == [first, second]
    seeds = ni.load_previous_seeds(tmp_path)
    assert len(seeds) == 2 and all(len(s) == 32 for s in seeds)
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    newest = Ed25519PrivateKey.from_private_bytes(seeds[0]).public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw).hex()
    assert newest == second
    assert ni.rotation_record(second, tmp_path)["new_public_key"] == third["info"]["public_key_hex"]
    assert ni.rotation_record("00" * 32, tmp_path) is None


def test_same_pair_is_refused_and_nothing_moves(tmp_path):
    _mint(tmp_path, "first", "hunter2xx")
    before = sorted(p.name for p in tmp_path.iterdir())
    with pytest.raises(ValueError):
        _rotate(tmp_path, "first", "hunter2xx")
    assert sorted(p.name for p in tmp_path.iterdir()) == before


# ── A rotation cut on its way (OWNER-DATA-1) ───────────────────────────────

def _whole(d: Path):
    """The identity the folder holds, every file of it naming one key."""
    key = ni.pubkey_on_disk(d)
    info, account = json.loads((d / "node_info.json").read_text()), ni.read_account(d)
    assert info["public_key_hex"] == key == account["pubkey"] and info["username"] == account["username"]
    for name in ("birth_certificate.json", "identity_proof.json"):
        assert not (d / name).exists() or ni._document_key(d / name) == key
    assert not list(d.glob("rotating*"))
    archives = sorted(p.name for p in (d / ni.PREVIOUS_DIRNAME).glob("*"))
    assert archives == sorted(e["dir"] for e in info.get("previous", []))
    return info["username"]


def _files(d: Path) -> dict:
    return {str(p.relative_to(d)): p.read_bytes() for p in d.rglob("*") if p.is_file()}


NEW_KEY = b"\x07" * 32


def _turn(d: Path):
    return ni.rotate_identity(d, "second", ni.key_from_seed(NEW_KEY), False, "$argon2id$the new one")


@pytest.mark.skipif(not hasattr(os, "fork"), reason="the cut is a child that dies")
def test_a_rotation_cut_at_any_step_leaves_the_old_identity_or_is_finished(tmp_path):
    """The power goes at the n-th change of a file or a name, for every n: the
    start after it holds one whole identity — the old one, or the new one
    with the old one's key and notice in the archive."""
    minted = tmp_path / "minted"
    minted.mkdir()
    old = _mint(minted)
    old_key = (minted / "node_ed25519.key").read_bytes()
    seen, steps = set(), 0
    for n in range(200):
        d = tmp_path / f"cut{n}"
        shutil.copytree(minted, d)
        pid = os.fork()
        if pid == 0:
            left = [n]

            def step(event, args):
                changes = event in ("os.rename", "os.remove", "os.rmdir", "os.mkdir") or (
                    event == "open" and isinstance(args[2], int) and args[2] & os.O_CREAT)
                if changes and str(d) in str(args[0]):
                    if left[0] == 0:
                        os._exit(9)
                    left[0] -= 1
            sys.addaudithook(step)
            _turn(d)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        ended = os.waitstatus_to_exitcode(status) == 0
        # a start, which may itself be cut, and the one after it
        for _ in range(2):
            ni.finish_rotation(d)
            who = _whole(d)
        seen.add(who)
        if who == "second":
            info = json.loads((d / "node_info.json").read_text())
            archive = d / ni.PREVIOUS_DIRNAME / info["previous"][0]["dir"]
            assert (archive / "node_ed25519.key").read_bytes() == old_key
            assert ni.rotation_record(old, d)["new_public_key"] == info["public_key_hex"]
            assert len(ni.load_previous_seeds(d)) == 1
        else:
            assert _files(d) == _files(minted)
            _turn(d)                                     # asked again, it is made
            assert _whole(d) == "second"
        if ended:
            steps = n
            break
    assert seen == {"first", "second"} and steps > 15 and who == "second"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="the cut is a child that dies")
def test_the_start_that_finishes_a_rotation_may_be_cut_as_well(tmp_path, monkeypatch):
    ready = tmp_path / "ready"
    ready.mkdir()
    _mint(ready)
    with monkeypatch.context() as m:
        m.setattr(ni, "finish_rotation", lambda d: False)
        _turn(ready)
    assert (ready / ni.ROTATING_DIRNAME).is_dir() and ni.read_account(ready)["username"] == "first"
    for n in range(60):
        d = tmp_path / f"cut{n}"
        shutil.copytree(ready, d)
        pid = os.fork()
        if pid == 0:
            left = [n]

            def step(event, args):
                if event in ("os.rename", "os.remove", "os.rmdir", "os.mkdir") and str(d) in str(args[0]):
                    if left[0] == 0:
                        os._exit(9)
                    left[0] -= 1
            sys.addaudithook(step)
            ni.finish_rotation(d)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        ni.finish_rotation(d)
        assert _whole(d) == "second"
        if os.waitstatus_to_exitcode(status) == 0:
            break
    assert n > 8


def test_a_full_disk_at_any_write_of_a_rotation_leaves_the_old_identity(tmp_path, monkeypatch):
    from desktop import config_manager
    _mint(tmp_path)
    before = _files(tmp_path)
    room = [0]

    def sync(fd):
        if room[0] == 0:
            raise OSError(28, "No space left on device")
        room[0] -= 1
    monkeypatch.setattr(config_manager, "sync_file", sync)
    for n in range(40):
        room[0] = n
        try:
            _turn(tmp_path)
        except OSError as e:
            assert e.errno == 28 and _files(tmp_path) == before and _whole(tmp_path) == "first"
        else:
            break
    assert n == 10 and _whole(tmp_path) == "second"      # the notice, five files kept, four made
