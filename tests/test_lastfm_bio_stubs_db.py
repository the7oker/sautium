"""A Last.fm bio that is none (B-27). An artist Last.fm knows and no one
wrote about is answered with a summary of its link line alone, `Read more on
Last.fm`; until 2026-12-05 that line was stored as the artist's bio (the
store tested a dict that is never empty), shown as one, and embedded as a
chunk `Artist: X. Read more on Last.fm` — 19 % of a library's bio chunks,
near the top of every bio search.

Now the answer's text is stored only where it holds a bio (lastfm.bio_text),
the row keeps Last.fm's page and counts either way, and the verdict "found,
no bio" waits out its window like a "not found". The data step
(`db_migrate._clear_bio_stubs`, `lastfm_bio_stubs_v1`) takes the stored
stubs' text and chunks once, and each such artist is due again.

Last.fm is a fake at pylast's one door to the network
(`_Request._download_response`); the database is real — the module's scratch
database (conftest.scratch_dsn)."""

import sys
import uuid
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pylast = pytest.importorskip("pylast")

import background_enrichment  # noqa: E402
import database  # noqa: E402

LINK = '<a href="https://www.last.fm/music/{name}">Read more on Last.fm</a>'
TAIL = (". User-contributed text is available under the Creative Commons By-SA License; "
        "additional terms may apply.")


def _info(name: str, summary=None, content=None, listeners=12) -> str:
    """artist.getInfo as Last.fm answers it."""
    def field(tag, value):
        return f"<{tag}>{escape(value)}</{tag}>" if value is not None else f"<{tag}></{tag}>"
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<lfm status="ok"><artist>'
            f"<name>{escape(name)}</name><mbid></mbid>"
            f"<url>https://www.last.fm/music/{escape(name)}</url>"
            f"<stats><listeners>{listeners}</listeners><playcount>40</playcount></stats>"
            f"<bio>{field('summary', summary)}{field('content', content)}</bio>"
            "</artist></lfm>")


_EMPTY = {"artist.getTopTags": '<lfm status="ok"><toptags artist="x"></toptags></lfm>',
          "artist.getSimilar": '<lfm status="ok"><similarartists artist="x"></similarartists></lfm>'}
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
        c.execute("TRUNCATE artists, tracks, albums, external_metadata, embedding_models CASCADE")
        yield c
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def lastfm(monkeypatch):
    """The answers by artist name (getInfo's XML, or None for "not found"),
    and every request sent, (method, artist)."""
    answers, sent = {}, []

    def download(request):
        method, artist = request.params.get("method"), request.params.get("artist")
        sent.append((method, artist))
        body = _EMPTY.get(method) or answers.get(artist) or _NOT_FOUND
        request._check_response_for_errors(body)
        return body
    monkeypatch.setattr(pylast._Request, "_download_response", download)
    return answers, sent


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


def _bio(cur, artist: str):
    cur.execute("SELECT summary, content, url, listeners FROM artist_bios "
                "WHERE artist_id = %s AND source = 'lastfm'", (artist,))
    return cur.fetchone()


def _page(row) -> tuple:
    """A bio row with its page as a page (pylast spells the URL itself)."""
    summary, content, url, listeners = row
    return summary, content, url.startswith("https://www.last.fm/music/"), listeners


def _verdict(cur, artist: str):
    cur.execute("SELECT fetch_status FROM external_metadata WHERE entity_type = 'artist' "
                "AND entity_id = %s AND source = 'lastfm' AND metadata_type = 'bio'", (artist,))
    row = cur.fetchone()
    return row[0] if row else None


def _asked_info(sent) -> list:
    return sorted(a for m, a in sent if m == "artist.getInfo")


def test_bio_text_is_the_text_before_the_notices_and_a_link_line_alone_is_none():
    from lastfm import bio_text
    link = LINK.format(name="121569")
    assert bio_text(link, None) == ""
    assert bio_text(link, link + TAIL) == ""
    assert bio_text("Short.", "Adele is a singer. " + LINK.format(name="Adele") + TAIL) == (
        "Adele is a singer.")
    assert bio_text("A band from Kuopio. " + LINK.format(name="A.C.E."), None) == (
        "A band from Kuopio.")
    assert bio_text(None, "From Wikipedia. This article uses material from the Wikipedia "
                          "article X") == "From Wikipedia."
    assert bio_text(None, None) == ""


def test_bio_notice_is_what_the_page_shows_under_the_text():
    """Last.fm's terms (4.2.4) ask its licence notices kept intact where its
    text is shown, and the text's own CC BY-SA asks its attribution: the
    notices bio_text cuts are the page's, under the text (LASTFM-LAZY-1,
    the legal read of 2026-12-09)."""
    from lastfm import bio_notice
    adele = "Adele is a singer. " + LINK.format(name="Adele")
    assert bio_notice("Short. " + LINK.format(name="Adele"), adele + TAIL) == (
        "Read more on Last.fm" + TAIL)
    assert bio_notice("A band from Kuopio. " + LINK.format(name="A.C.E."), None) == (
        "Read more on Last.fm")
    wiki = ("This article uses material from the Wikipedia article \"X\", which is released "
            "under the Creative Commons Attribution-Share-Alike License 3.0.")
    assert bio_notice(None, "From Wikipedia. " + wiki) == wiki
    assert bio_notice("No notice here.", None) == ""
    assert bio_notice(None, None) == ""


def test_a_stub_answer_stores_no_bio_keeps_the_page_and_counts_and_waits_its_window(cur, lastfm):
    answers, sent = lastfm
    artist = _owned_artist(cur, "Tea Rockers")
    answers["Tea Rockers"] = _info("Tea Rockers", summary=LINK.format(name="Tea Rockers"))

    first = background_enrichment._step_missing_artists(30)

    assert first["success"] == 1 and _asked_info(sent) == ["Tea Rockers"]
    assert _page(_bio(cur, artist)) == (None, None, True, 12)
    assert _verdict(cur, artist) == "success"

    again = background_enrichment._step_missing_artists(30)

    assert again["processed"] == 0 and _asked_info(sent) == ["Tea Rockers"]


def test_a_no_bio_verdict_past_its_window_is_asked_again(cur, lastfm):
    answers, sent = lastfm
    artist = _owned_artist(cur, "Airily")
    cur.execute("INSERT INTO artist_bios (artist_id, source, url, listeners) "
                "VALUES (%s, 'lastfm', 'https://www.last.fm/music/Airily', 3)", (artist,))
    cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, "
                "data, fetch_status, updated_at) VALUES ('artist', %s, 'lastfm', 'bio', "
                "'{\"found\": true, \"no_bio\": true}', 'success', now() - interval '100 days')",
                (artist,))
    answers["Airily"] = _info("Airily", summary="An ambient project. " + LINK.format(name="Airily"),
                              content="An ambient project from Leeds. "
                                      + LINK.format(name="Airily") + TAIL, listeners=5)

    background_enrichment._step_missing_artists(30)

    assert _asked_info(sent) == ["Airily"]
    summary, content, _, listeners = _bio(cur, artist)
    assert content.startswith("An ambient project from Leeds.") and listeners == 5


def _asked_at(cur, artist: str, status: str, days: int, data: str = "{}"):
    """A verdict of Last.fm's on the artist's bio, asked `days` ago."""
    cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, data, "
                "fetch_status, updated_at) VALUES ('artist', %s, 'lastfm', 'bio', %s, %s, "
                "now() - make_interval(days => %s))", (artist, data, status, days))


def test_the_bio_step_asks_by_its_own_windows(cur, lastfm):
    """The bio step reads ARTIST_BIO_DUE: a row of counts alone is no bio, a
    "not found" and a "found, no bio" wait 90 days, an error 7 — before
    P2-CODE-1 a not-found was never asked again by the CLI's run (whose
    Last.fm half went with LASTFM-PACE-1) and a counts row read as a bio. A
    name no one engaged with is not asked at all."""
    answers, sent = lastfm
    due, waiting = {}, {}
    due["Counts Only"] = _owned_artist(cur, "Counts Only")
    cur.execute("INSERT INTO artist_bios (artist_id, source, url, listeners) "
                "VALUES (%s, 'lastfm', 'https://www.last.fm/music/Counts+Only', 4)", (due["Counts Only"],))
    due["Lost Long Ago"] = _owned_artist(cur, "Lost Long Ago")
    _asked_at(cur, due["Lost Long Ago"], "not_found", 100)
    waiting["Lost Lately"] = _owned_artist(cur, "Lost Lately")
    _asked_at(cur, waiting["Lost Lately"], "not_found", 10)
    due["Failed Last Week"] = _owned_artist(cur, "Failed Last Week")
    _asked_at(cur, due["Failed Last Week"], "error", 8)
    waiting["Failed Lately"] = _owned_artist(cur, "Failed Lately")
    _asked_at(cur, waiting["Failed Lately"], "error", 3)
    waiting["Unwritten"] = _owned_artist(cur, "Unwritten")
    cur.execute("INSERT INTO artist_bios (artist_id, source, url, listeners) "
                "VALUES (%s, 'lastfm', 'https://www.last.fm/music/Unwritten', 2)", (waiting["Unwritten"],))
    _asked_at(cur, waiting["Unwritten"], "success", 30, '{"found": true, "no_bio": true}')
    due["Unwritten Long Ago"] = _owned_artist(cur, "Unwritten Long Ago")
    cur.execute("INSERT INTO artist_bios (artist_id, source, url, listeners) "
                "VALUES (%s, 'lastfm', 'https://www.last.fm/music/Unwritten+Long+Ago', 2)",
                (due["Unwritten Long Ago"],))
    _asked_at(cur, due["Unwritten Long Ago"], "success", 100, '{"found": true, "no_bio": true}')
    waiting["Written"] = _owned_artist(cur, "Written")
    cur.execute("INSERT INTO artist_bios (artist_id, source, summary, content, listeners) "
                "VALUES (%s, 'lastfm', 'A duo.', 'A duo from Turku.', 8)", (waiting["Written"],))
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Only Credited')", (str(uuid.uuid4()),))
    for name in due:
        answers[name] = _info(name, summary=f"{name} is a band. " + LINK.format(name=name),
                              content=f"{name} is a band from Oulu. " + LINK.format(name=name) + TAIL)

    out = background_enrichment._step_missing_artists(30)

    assert _asked_info(sent) == sorted(due)
    assert out == {"processed": 4, "success": 4, "not_found": 0, "errors": 0}
    for name, artist in due.items():
        assert _bio(cur, artist)[1].startswith(f"{name} is a band from Oulu.")
    assert _bio(cur, waiting["Written"])[0] == "A duo."


def test_a_stub_answer_leaves_a_bio_stored_before(cur, lastfm):
    from lastfm import ARTIST_PARTS, BACKGROUND, LastFmService
    from database import get_db_context
    answers, _ = lastfm
    artist = _owned_artist(cur, "Anekka")
    cur.execute("INSERT INTO artist_bios (artist_id, source, summary, content, listeners) "
                "VALUES (%s, 'lastfm', 'The lead singer.', 'The lead singer of a band.', 1)",
                (artist,))
    answers["Anekka"] = _info("Anekka", summary=LINK.format(name="Anekka"), listeners=7)

    with get_db_context() as db:
        result = LastFmService(BACKGROUND).enrich_artist(db, artist, "Anekka", ARTIST_PARTS)

    assert result["status"] == "success" and result["stored"]["bio"] is False
    assert _page(_bio(cur, artist)) == ("The lead singer.", "The lead singer of a band.", True, 7)
    assert _verdict(cur, artist) is None


def _chunk(cur, artist: str, text: str, model: str, rule: int = 1):
    cur.execute("INSERT INTO artist_bio_embeddings (artist_id, model_id, vector, chunk_index, "
                "chunk_text, text_rule) VALUES (%s, %s, %s, 0, %s, %s)",
                (artist, model, "[" + ",".join(["0.03125"] * 1024) + "]", text, rule))


def test_the_data_step_takes_the_text_and_chunks_of_bios_that_are_none_and_nothing_else(
        scratch_dsn, cur, lastfm):
    import psycopg2
    import db_migrate
    answers, sent = lastfm
    model = str(uuid.uuid4())
    cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'm', 1024)",
                (model,))
    counted = _owned_artist(cur, "121569")      # a stub with Last.fm's counts
    bare = _owned_artist(cur, "[data]")         # a stub of an older store, no counts
    real = _owned_artist(cur, "Art Tatum")
    cur.execute("INSERT INTO artist_bios (artist_id, source, summary, url, listeners, playcount) "
                "VALUES (%s, 'lastfm', %s, 'https://www.last.fm/music/121569', 9, 30)",
                (counted, LINK.format(name="121569")))
    cur.execute("INSERT INTO artist_bios (artist_id, source, summary, content) "
                "VALUES (%s, 'lastfm', %s, %s)",
                (bare, LINK.format(name="[data]"), LINK.format(name="[data]") + TAIL))
    cur.execute("INSERT INTO artist_bios (artist_id, source, summary, content, listeners) "
                "VALUES (%s, 'lastfm', 'A pianist.', %s, 99)",
                (real, "Art Tatum was a jazz pianist. " + LINK.format(name="Art Tatum") + TAIL))
    _chunk(cur, counted, "Artist: 121569. Read more on Last.fm", model)
    _chunk(cur, bare, "Artist: [data]. Read more on Last.fm", model)
    _chunk(cur, real, "Artist: Art Tatum. Art Tatum was a jazz pianist. Read more on Last.fm",
           model)

    conn = psycopg2.connect(scratch_dsn)
    try:
        counts = db_migrate._clear_bio_stubs(conn)
    finally:
        conn.close()

    assert counts == {"stubs": 2, "texts_cleared": 1, "rows_removed": 1, "chunks_removed": 2}
    assert _bio(cur, counted) == (None, None, "https://www.last.fm/music/121569", 9)
    assert _bio(cur, bare) is None
    assert _bio(cur, real)[1].startswith("Art Tatum was a jazz pianist.")
    cur.execute("SELECT artist_id::text FROM artist_bio_embeddings")
    assert [r[0] for r in cur.fetchall()] == [real]

    # each is due again by the bio step's own precondition; the real bio is not
    background_enrichment._step_missing_artists(30)

    assert _asked_info(sent) == ["121569", "[data]"]


def test_delta_088_brings_an_older_database_to_001s_and_runs_twice(cur):
    """A database made before 2026-03-24 holds the check "summary OR content"
    (001 widened it with no delta); the store of a no-bio answer and the
    data step write a row of counts alone. 088 widens it, idempotently."""
    import psycopg2
    delta = (Path(__file__).resolve().parent.parent / "desktop" / "migrations"
             / "088_bio_text_rule.sql").read_text(encoding="utf-8")
    artist = _owned_artist(cur, "Tia London")
    cur.execute("ALTER TABLE artist_bios DROP CONSTRAINT chk_has_bio")
    cur.execute("ALTER TABLE artist_bios ADD CONSTRAINT chk_has_bio "
                "CHECK (summary IS NOT NULL OR content IS NOT NULL)")
    with pytest.raises(psycopg2.errors.CheckViolation):
        cur.execute("INSERT INTO artist_bios (artist_id, source, listeners) VALUES (%s, 'lastfm', 6)", (artist,))
    # and a database with no text_rule: its chunks are of rule 1, the column left with no default
    model = str(uuid.uuid4())
    cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'm', 1024)", (model,))
    cur.execute("ALTER TABLE artist_bio_embeddings DROP COLUMN text_rule")
    cur.execute("INSERT INTO artist_bio_embeddings (artist_id, model_id, vector, chunk_index, chunk_text) "
                "VALUES (%s, %s, %s, 0, 'Artist: Tia London.')",
                (artist, model, "[" + ",".join(["0.03125"] * 1024) + "]"))
    for _ in range(2):
        cur.execute(delta)
    cur.execute("SELECT text_rule FROM artist_bio_embeddings")
    assert cur.fetchall() == [(1,)]
    cur.execute("SELECT is_nullable, column_default FROM information_schema.columns "
                "WHERE table_name = 'artist_bio_embeddings' AND column_name = 'text_rule'")
    assert cur.fetchone() == ("NO", None)
    cur.execute("INSERT INTO artist_bios (artist_id, source, listeners) VALUES (%s, 'lastfm', 6)", (artist,))
    with pytest.raises(psycopg2.errors.CheckViolation):
        cur.execute("INSERT INTO artist_bios (artist_id, source) VALUES (%s, 'lastfm')", (str(uuid.uuid4()),))
