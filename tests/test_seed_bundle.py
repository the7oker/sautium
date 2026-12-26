"""The seed bundle's download-and-check path, with a file:// URL standing in
for the release asset: the digest gate, the landing under seed_dir, the
retry semantics of a failed fetch."""

import gzip
import hashlib
import json

import pytest

import backend.seed_import as seed_import


def _write_bundle(path, payload) -> str:
    with gzip.open(path, "wb") as gz:
        gz.write(json.dumps(payload).encode("utf-8"))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_download_checks_the_digest_and_lands_under_seed_dir(tmp_path, monkeypatch):
    src = tmp_path / "asset.json.gz"
    sha = _write_bundle(src, {"format": "sautium-seed", "version": 9})
    monkeypatch.setattr(seed_import.settings, "seed_dir", str(tmp_path / "seed"))
    info = {"version": 9, "url": src.as_uri(), "sha256": sha, "size": src.stat().st_size}

    landed = seed_import.ensure_bundle(info)

    assert landed == tmp_path / "seed" / "seed_v9.json.gz"
    assert landed.read_bytes() == src.read_bytes()
    assert seed_import._read_head(landed)["version"] == 9
    monkeypatch.setattr(seed_import.urllib.request, "urlopen",
                        lambda *a, **k: pytest.fail("a present bundle was fetched again"))
    assert seed_import.ensure_bundle(info) == landed


def test_digest_mismatch_discards_the_download(tmp_path, monkeypatch):
    src = tmp_path / "asset.json.gz"
    _write_bundle(src, {"version": 9})
    monkeypatch.setattr(seed_import.settings, "seed_dir", str(tmp_path / "seed"))
    info = {"version": 9, "url": src.as_uri(), "sha256": "0" * 64, "size": 1}

    assert seed_import.ensure_bundle(info) is None
    assert list((tmp_path / "seed").iterdir()) == []


class _Cut:
    """An answer that ends after `data`, or fails there with `error`."""

    def __init__(self, data: bytes, error: Exception | None = None):
        self.data, self.error = data, error

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def read(self, _n: int) -> bytes:
        data, self.data = self.data, b""
        if not data and self.error is not None:
            raise self.error
        return data


@pytest.mark.parametrize("error", [None, TimeoutError("timed out"), ConnectionResetError("reset")])
def test_a_transfer_cut_on_its_way_is_the_networks(tmp_path, monkeypatch, error):
    """A connection closed early ends the body with no error: it is no bundle
    of another digest, and is fetched again once the network answers."""
    monkeypatch.setattr(seed_import.settings, "seed_dir", str(tmp_path / "seed"))
    monkeypatch.setattr(seed_import, "_unreached", False)
    monkeypatch.setattr(seed_import.urllib.request, "urlopen", lambda *a, **k: _Cut(b"the bun", error))
    info = {"version": 9, "url": "https://example.invalid/seed", "sha256": "0" * 64, "size": 10}

    assert seed_import.ensure_bundle(info) is None
    assert seed_import._unreached
    assert list((tmp_path / "seed").iterdir()) == []


def test_unreachable_url_is_a_retry_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(seed_import.settings, "seed_dir", str(tmp_path / "seed"))
    info = {"version": 9, "url": (tmp_path / "missing.json.gz").as_uri(),
            "sha256": "0" * 64, "size": 1}

    assert seed_import.ensure_bundle(info) is None
    assert list((tmp_path / "seed").iterdir()) == []


def test_the_manifest_gives_a_rank_to_one_album_and_never_a_spent_one_again():
    """seed_picks.rank is unique and a node keeps the picks of the seeds it
    took: a new pick at an old one's rank would never land there, and its
    import never end. Out of the seed: 12, 15, 19, 26, 40."""
    import uuid

    from backend import seed_manifest
    from backend.uuid_utils import album_uuid
    picks = seed_manifest.load()["picks"]
    ranks = [p["rank"] for p in picks]
    assert len(set(ranks)) == len(picks) == 48
    assert not {12, 15, 19, 26, 40} & set(ranks)
    assert len({str(album_uuid(p["title"], p["artist"])) for p in picks}) == len(picks)
    named = seed_manifest.releases()
    assert len(named) == sum("release" in p for p in picks)
    assert all(str(uuid.UUID(r)) == r for r in named.values())
    assert {k for p in picks for k in p} <= {"rank", "tier", "artist", "title", "year", "owned_on_master",
                                              "release", "description", "analysis_waiver"}
