"""The Last.fm bio step (background_enrichment._step_missing_artists) asks
about an artist once a window: a not-found verdict is kept 90 days, and the
step reads the verdict's time (external_metadata.updated_at). Until
2026-11-28 a verdict written again over an expired one of the same words
left that time where it was — the ORM sends no UPDATE for a row whose values
did not change, so the table's updated_at trigger never ran: the step asked
the same owned artists Last.fm has no page for on every pass (the master,
2026-11-28: 43 artists, ~1 900 calls an hour), and the 30 first in its order
held every batch, so an artist behind them was never asked (B-176).

Last.fm is a fake at pylast's one door to the network
(`_Request._download_response`), answering as Last.fm answers an artist it
has no page for; the ledger is a real PostgreSQL — the module's scratch
database (conftest.scratch_dsn)."""

import sys
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pylast = pytest.importorskip("pylast")

import background_enrichment  # noqa: E402
import database  # noqa: E402

# What Last.fm answers for an artist it has no page for (status 6)
_NOT_FOUND = ('<?xml version="1.0" encoding="UTF-8"?>\n<lfm status="failed">'
              '<error code="6">The artist you supplied could not be found</error></lfm>')


@pytest.fixture
def cur(scratch_dsn, monkeypatch):
    import psycopg2
    from sqlalchemy.orm import sessionmaker
    import psycopg2.pool
    import db_pool
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal",
                        sessionmaker(autocommit=False, autoflush=False, bind=engine))
    # the node's Last.fm budget is read through db_pool (lastfm.budget_left)
    pool = psycopg2.pool.ThreadedConnectionPool(1, 3, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("TRUNCATE artists, tracks, albums, external_metadata CASCADE")
        yield c
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def asked(monkeypatch):
    """Every Last.fm request, (method, artist), each answered "not found"."""
    sent = []

    def download(request):
        sent.append((request.params.get("method"), request.params.get("artist")))
        request._check_response_for_errors(_NOT_FOUND)
    monkeypatch.setattr(pylast._Request, "_download_response", download)
    return sent


def _owned_artist(cur, name: str) -> str:
    """An artist with a file in the library: engaged."""
    artist, track, album = (str(uuid.uuid4()) for _ in range(3))
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, name))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"{name} song"))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (track, artist))
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (album, f"{name} album"))
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) RETURNING id",
                (album, f"/music/{name}"))
    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path) VALUES (%s, %s, %s)",
                (track, cur.fetchone()[0], f"/music/{name}/01.flac"))
    return artist


def _verdict(cur, artist: str):
    cur.execute("SELECT fetch_status, now() - updated_at FROM external_metadata "
                "WHERE entity_type = 'artist' AND entity_id = %s AND source = 'lastfm' "
                "AND metadata_type = 'bio'", (artist,))
    return cur.fetchone()


def test_an_artist_lastfm_does_not_know_is_asked_once_a_window(cur, asked):
    from datetime import timedelta
    unknown = _owned_artist(cur, "Ninth Lantern")
    # The verdict of an earlier ask, its window over
    cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, "
                "data, fetch_status, error_message, updated_at) VALUES ('artist', %s, 'lastfm', "
                "'bio', '{}', 'not_found', 'Artist not found on Last.fm', now() - interval '100 days')",
                (unknown,))

    first = background_enrichment._step_missing_artists(30)

    assert first["not_found"] == 1 and asked == [("artist.getInfo", "Ninth Lantern")]
    status, age = _verdict(cur, unknown)
    assert status == "not_found" and age < timedelta(minutes=5)

    again = background_enrichment._step_missing_artists(30)

    assert again["processed"] == 0 and len(asked) == 1


def test_the_artists_last_fm_does_not_know_hold_no_batch_from_one_it_was_never_asked_about(
        cur, asked):
    for n in range(3):
        cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, "
                    "data, fetch_status, error_message, updated_at) VALUES ('artist', %s, "
                    "'lastfm', 'bio', '{}', 'not_found', 'Artist not found on Last.fm', "
                    "now() - interval '100 days')", (_owned_artist(cur, f"A{n}"),))
    _owned_artist(cur, "Quiet Atlas")

    for _ in range(3):
        background_enrichment._step_missing_artists(3)

    assert sorted(artist for _, artist in asked) == ["A0", "A1", "A2", "Quiet Atlas"]
