"""LASTFM-LAZY-1 (2026-12-09, the owner's word): Last.fm's rewritten terms cap
the whole network at 50 000 requests a month, so a node fetches ahead only
its top set (sql_queries.LASTFM_TOP_SET) and asks the rest when a person is
shown them — an opened page the full three calls, Now Playing and the
queue's next item the bio alone — within a monthly budget of its own
(lastfm.MONTHLY_BUDGET, counted in `lastfm_calls` by the one pace). An
artist's gender and type come from MusicBrainz where it states them.

Last.fm is a fake at pylast's one door to the network
(`_Request._download_response`), which still goes through the network's
`_delay_call` — the lane, the pace and the ledger are the product's; the
database is real (conftest.scratch_dsn)."""

import sys
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pylast = pytest.importorskip("pylast")

import background_enrichment  # noqa: E402
import database  # noqa: E402
import lastfm  # noqa: E402

pytestmark = pytest.mark.lastfm_asks

_EMPTY = {"artist.getTopTags": '<lfm status="ok"><toptags artist="x">'
                               '<tag><name>shoegaze</name><count>100</count></tag></toptags></lfm>',
          "artist.getSimilar": '<lfm status="ok"><similarartists artist="x"></similarartists></lfm>'}
_NOT_FOUND = ('<?xml version="1.0" encoding="UTF-8"?>\n<lfm status="failed">'
              '<error code="6">The artist you supplied could not be found</error></lfm>')


def _info(name: str) -> str:
    content = f"{name} is a band from Oulu. They play long songs."
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<lfm status="ok"><artist>'
            f"<name>{escape(name)}</name><mbid></mbid>"
            f"<url>https://www.last.fm/music/{escape(name)}</url>"
            "<stats><listeners>12</listeners><playcount>40</playcount></stats>"
            "<tags><tag><name>weightless</name></tag></tags>"
            f"<bio><summary>{escape(name)} is a band.</summary><content>{escape(content)}</content></bio>"
            "</artist></lfm>")


def _tag_info(name: str) -> str:
    return (f'<lfm status="ok"><tag><name>{escape(name)}</name><wiki>'
            f"<summary>{escape(name)} is a genre.</summary>"
            f"<content>{escape(name)} is a genre of loud guitars.</content></wiki></tag></lfm>")


@pytest.fixture
def cur(scratch_dsn, monkeypatch):
    import psycopg2
    import psycopg2.pool
    import db_pool
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal",
                        sessionmaker(autocommit=False, autoflush=False, bind=engine))
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(lastfm, "_PACE_S", 0.0)
    monkeypatch.setattr(lastfm, "_asked", set())
    monkeypatch.setattr(lastfm, "_asking", set())
    monkeypatch.setattr(lastfm, "_said_spent", set())
    monkeypatch.setattr(lastfm.settings, "lastfm_api_key", "k")
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("TRUNCATE artists, tracks, albums, genres, tags, external_metadata, lastfm_calls, "
                  "listening_history, mb_artist CASCADE")
        yield c
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def sent(monkeypatch):
    """Every request that reached Last.fm, (method, artist or tag), after
    its lane's slot; answers by name in `sent.answers` (artist.getInfo's
    or tag.getInfo's XML), "not found" for the rest."""
    log = []
    log_answers = {}

    def download(request):
        request.network._delay_call()
        method = request.params.get("method")
        name = request.params.get("artist") or request.params.get("tag")
        log.append((method, name))
        body = _EMPTY.get(method) or log_answers.get(name) or _NOT_FOUND
        request._check_response_for_errors(body)
        return body
    monkeypatch.setattr(pylast._Request, "_download_response", download)
    out = SimpleNamespace(log=log, answers=log_answers)
    return out


@pytest.fixture
def woken(monkeypatch):
    """The fetch's end: the 'artist' event every open page re-reads on."""
    from routers import artists as artists_router
    done = threading.Semaphore(0)
    monkeypatch.setattr(artists_router, "wake_artist_clients", done.release)
    return lambda: done.acquire(timeout=30)


def _artist(cur, name: str, owned_secs=None, listened_secs=None, days_ago=1) -> str:
    """An artist: a primary credit on a track, a file of it when
    `owned_secs`, a completed listen of it `days_ago` when `listened_secs`."""
    artist, track = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, name))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"{name} song"))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (track, artist))
    if owned_secs is not None:
        album = str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (album, f"{name} album"))
        cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) "
                    "RETURNING id", (album, f"/music/{name}"))
        cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, "
                    "duration_seconds) VALUES (%s, %s, %s, %s)",
                    (track, cur.fetchone()[0], f"/music/{name}/01.flac", owned_secs))
    if listened_secs is not None:
        cur.execute("INSERT INTO listening_history (track_id, started_at, duration_listened, "
                    "completed, skipped) VALUES (%s, now() - make_interval(days => %s), %s, "
                    "TRUE, FALSE)", (track, days_ago, listened_secs))
    return artist


def _stub(cur, name: str) -> str:
    """A name the node holds with no track: a similar artist's stub."""
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, name))
    return artist


def _ledger(cur) -> dict:
    cur.execute("SELECT lane::text, calls FROM lastfm_calls "
                "WHERE month = date_trunc('month', now() AT TIME ZONE 'UTC')::date")
    return dict(cur.fetchall())


def _spend(cur, lane: str, calls: int) -> None:
    cur.execute("INSERT INTO lastfm_calls (month, lane, calls) VALUES "
                "(date_trunc('month', now() AT TIME ZONE 'UTC')::date, %s, %s) "
                "ON CONFLICT (month, lane) DO UPDATE SET calls = EXCLUDED.calls", (lane, calls))


def _info_marker(cur, artist: str) -> bool:
    cur.execute("SELECT 1 FROM external_metadata WHERE entity_type = 'artist' AND entity_id = %s "
                "AND source = 'lastfm' AND metadata_type = 'info'", (artist,))
    return cur.fetchone() is not None


def _tags(cur, artist: str) -> list:
    cur.execute("SELECT t.name FROM artist_tags at JOIN tags t ON t.id = at.tag_id "
                "WHERE at.artist_id = %s", (artist,))
    return [r[0] for r in cur.fetchall()]


def _top(cur, sql=None) -> list:
    from sql_queries import LASTFM_TOP_SET
    cur.execute(f"SELECT a.name FROM ({sql or LASTFM_TOP_SET}) top JOIN artists a "
                f"ON a.id = top.artist_id ORDER BY top.rank")
    return [r[0] for r in cur.fetchall()]


# -- the budget -----------------------------------------------------------------

def test_each_request_is_counted_in_its_lanes_row_and_refused_at_its_ceiling(cur):
    _spend(cur, "background", 2)
    cur.execute("INSERT INTO lastfm_calls (month, lane, calls) VALUES "
                "((date_trunc('month', now() AT TIME ZONE 'UTC') - interval '1 month')::date, "
                "'person', 9999)")      # last month's: spent nothing of this one's
    small = lastfm.Lane("background", 2, 4)

    for _ in range(2):
        lastfm._count(small)
    with pytest.raises(lastfm.BudgetSpent):
        lastfm._count(small)
    lastfm._count(lastfm.Lane("person", 0, 5))
    with pytest.raises(lastfm.BudgetSpent):
        lastfm._count(lastfm.Lane("person", 0, 5))
    lastfm._count(lastfm.CONNECT)           # counted, never refused

    assert _ledger(cur) == {"background": 4, "person": 2}
    assert lastfm.month_spent() == 6
    assert lastfm.budget_left(lastfm.PERSON) == lastfm.MONTHLY_BUDGET - 6
    assert lastfm.budget_left(small) == 0


def test_the_scrobble_takes_its_slot_and_is_never_counted(cur):
    _spend(cur, "person", lastfm.MONTHLY_BUDGET)
    lastfm._PacedNetwork(lastfm.SCROBBLE, api_key="k", api_secret="s")._delay_call()
    assert _ledger(cur) == {"person": lastfm.MONTHLY_BUDGET}


def test_the_spent_month_is_said_once_at_info(cur, caplog):
    import logging
    _spend(cur, "person", lastfm.MONTHLY_BUDGET)
    with caplog.at_level(logging.DEBUG, logger=lastfm.logger.name):
        for lane in (lastfm.PERSON, lastfm.PERSON, lastfm.BACKGROUND, lastfm.BACKGROUND):
            with pytest.raises(lastfm.BudgetSpent):
                lastfm._count(lane)
    infos = [r for r in caplog.records if r.levelname == "INFO"]
    assert len(infos) == 1 and "500" in infos[0].getMessage()
    assert all(r.levelname in ("INFO", "DEBUG") for r in caplog.records)


# -- the top set ----------------------------------------------------------------

def test_the_top_set_ranks_by_recent_listening_then_owned_duration(cur):
    _artist(cur, "Owned Long", owned_secs=9000)
    _artist(cur, "Heard Most", owned_secs=100, listened_secs=3000)
    _artist(cur, "Heard Some", listened_secs=600)
    _artist(cur, "Owned Short", owned_secs=200)
    _artist(cur, "Heard Long Ago", listened_secs=9000, days_ago=200)
    _artist(cur, "Phantom Tracklist")              # credited, neither owned nor heard
    _stub(cur, "A Similar Artist")

    assert _top(cur) == ["Heard Most", "Heard Some", "Owned Long", "Owned Short"]


def test_the_top_set_takes_the_artists_holding_its_share_of_listening(cur):
    """K is the smallest count whose artists hold LASTFM_TOP_COVER of the
    window's listening — here one, with the floor lowered to see it; the
    floor and the ceiling clamp it on a node."""
    from sql_queries import LASTFM_TOP_FLOOR, LASTFM_TOP_SET
    _artist(cur, "Nine Tenths", listened_secs=900)
    _artist(cur, "One Tenth", listened_secs=100)
    _artist(cur, "Owned Only", owned_secs=5000)
    floor_one = LASTFM_TOP_SET.replace(f"GREATEST({LASTFM_TOP_FLOOR},", "GREATEST(1,")
    assert floor_one != LASTFM_TOP_SET

    assert _top(cur, floor_one) == ["Nine Tenths"]
    assert _top(cur) == ["Nine Tenths", "One Tenth", "Owned Only"]   # the floor: all three


def test_the_background_asks_the_top_set_alone_the_full_set_in_its_lane(cur, sent):
    top = _artist(cur, "Heard Most", listened_secs=3000)
    sent.answers["Heard Most"] = _info("Heard Most")
    _stub(cur, "A Similar Artist")
    _artist(cur, "Phantom Tracklist")

    out = background_enrichment._step_missing_artists(30)

    assert out["success"] == 1
    assert sorted(sent.log) == [("artist.getInfo", "Heard Most"), ("artist.getSimilar", "Heard Most"),
                                ("artist.getTopTags", "Heard Most")]
    assert _tags(cur, top) == ["shoegaze"] and not _info_marker(cur, top)
    assert _ledger(cur) == {"background": 3}


def test_the_background_completes_a_bio_only_fetch_and_stops_at_its_share(cur, sent, woken):
    """The share is the month's total (every lane's) up to
    BACKGROUND_CEILING: what pages spent leaves the background less, and
    the pages keep the rest. An artist's full set is begun only whole."""
    shown = _artist(cur, "Shown Once", listened_secs=3000)
    _artist(cur, "Heard Some", listened_secs=600)
    sent.answers.update({"Shown Once": _info("Shown Once"), "Heard Some": _info("Heard Some")})
    lastfm.ask_shown(shown, "Shown Once")
    assert woken()
    assert _info_marker(cur, shown) and _tags(cur, shown) == []
    _spend(cur, "background", lastfm.BACKGROUND_CEILING - 3)

    out = background_enrichment._step_missing_artists(30)

    # the two calls he lacks, and the share has fewer than three left for the next
    assert out == {"processed": 1, "success": 1, "not_found": 0, "errors": 0, "unavailable": True}
    assert sorted(sent.log[1:]) == [("artist.getSimilar", "Shown Once"),
                                    ("artist.getTopTags", "Shown Once")]
    assert _tags(cur, shown) == ["shoegaze"] and not _info_marker(cur, shown)
    assert _ledger(cur) == {"person": 1, "background": lastfm.BACKGROUND_CEILING - 1}
    assert background_enrichment._background_spent() is True


# -- on request -------------------------------------------------------------------

def test_an_opened_page_asks_the_full_set_once_and_wakes_the_page(cur, sent, woken):
    artist = _stub(cur, "Never Heard")           # in no top set: asked because he is looked at
    sent.answers["Never Heard"] = _info("Never Heard")

    assert lastfm.ask_page(artist, "Never Heard") == "pending"
    assert woken()

    assert sorted(m for m, _ in sent.log) == ["artist.getInfo", "artist.getSimilar",
                                              "artist.getTopTags"]
    assert _tags(cur, artist) == ["shoegaze"] and not _info_marker(cur, artist)
    assert _ledger(cur) == {"person": 3}
    lastfm._asked.clear()                       # a new process: the stored rows answer
    assert lastfm.ask_page(artist, "Never Heard") is None
    assert len(sent.log) == 3


def test_playback_asks_the_bio_alone_and_a_page_completes_it(cur, sent, woken):
    artist = _artist(cur, "On Now", owned_secs=300)
    sent.answers["On Now"] = _info("On Now")

    assert lastfm.ask_shown(artist, "On Now") == "pending"
    assert woken()

    assert sent.log == [("artist.getInfo", "On Now")]
    cur.execute("SELECT summary FROM artist_bios WHERE artist_id = %s", (artist,))
    assert cur.fetchone() == ("On Now is a band.",)
    # getInfo's own tags and similars carry no weights: not stored (Q4 (a))
    assert _tags(cur, artist) == [] and _info_marker(cur, artist)
    assert lastfm.ask_shown(artist, "On Now") is None

    assert lastfm.ask_page(artist, "On Now") == "pending"
    assert woken()
    # what he lacks, and only that: the bio is there
    assert sorted(sent.log[1:]) == [("artist.getSimilar", "On Now"), ("artist.getTopTags", "On Now")]
    assert _tags(cur, artist) == ["shoegaze"] and not _info_marker(cur, artist)


def test_a_name_last_fm_does_not_know_is_not_asked_again_by_a_page(cur, sent, woken):
    artist = _stub(cur, "Nobody Knows")
    assert lastfm.ask_page(artist, "Nobody Knows") == "pending"
    assert woken()
    lastfm._asked.clear()

    assert lastfm.ask_page(artist, "Nobody Knows") is None
    assert lastfm.ask_shown(artist, "Nobody Knows") is None
    assert sent.log == [("artist.getInfo", "Nobody Knows")]


def test_a_spent_month_asks_nothing_and_the_page_says_next_month(cur, sent):
    from routers.artists import get_artist
    artist = _artist(cur, "Late Arrival", owned_secs=300)
    _spend(cur, "person", 300)
    _spend(cur, "background", lastfm.MONTHLY_BUDGET - 300)

    assert lastfm.ask_shown(artist, "Late Arrival") == "next_month"
    page = get_artist(artist, sort="release_year", mbid=None)

    assert page["bio_pending"] is False and page["bio_next_month"] is True
    assert sent.log == [] and lastfm._asked == set()


def test_a_page_with_two_requests_left_takes_what_fits_and_the_rest_waits(cur, sent, woken):
    artist = _stub(cur, "Almost Spent")
    sent.answers["Almost Spent"] = _info("Almost Spent")
    _spend(cur, "person", lastfm.MONTHLY_BUDGET - 2)

    assert lastfm.ask_page(artist, "Almost Spent") == "pending"
    assert woken()

    assert sent.log == [("artist.getInfo", "Almost Spent"), ("artist.getTopTags", "Almost Spent")]
    cur.execute("SELECT last_similar_sync FROM artists WHERE id = %s", (artist,))
    assert cur.fetchone() == (None,)               # still lacking: the 1st's page asks it
    assert ("page", artist) not in lastfm._asked   # cut short is not done
    assert lastfm.ask_page(artist, "Almost Spent") == "next_month"


def test_a_page_asks_only_the_call_he_lacks(cur, sent, woken):
    """The design session's word on Q4: the full set, fetched as whichever
    calls are still missing — an artist the 2026-08-28 rule gave a bio and
    tags but never similars gets one getSimilar."""
    artist = _stub(cur, "Bio And Tags")
    cur.execute("INSERT INTO artist_bios (artist_id, source, summary, content, listeners) "
                "VALUES (%s, 'lastfm', 'A duo.', 'A duo from Turku.', 8)", (artist,))
    cur.execute("INSERT INTO tags (id, name) VALUES (%s, 'dream pop') RETURNING id",
                (str(uuid.uuid4()),))
    cur.execute("INSERT INTO artist_tags (artist_id, tag_id, weight, source) "
                "VALUES (%s, %s, 100, 'lastfm')", (artist, cur.fetchone()[0]))

    assert lastfm.ask_page(artist, "Bio And Tags") == "pending"
    assert woken()

    assert sent.log == [("artist.getSimilar", "Bio And Tags")] and _ledger(cur) == {"person": 1}
    cur.execute("SELECT last_similar_sync IS NOT NULL FROM artists WHERE id = %s", (artist,))
    assert cur.fetchone() == (True,)               # an empty answer is an answer
    lastfm._asked.clear()
    assert lastfm.ask_page(artist, "Bio And Tags") is None


def test_one_fetch_of_an_artist_at_a_time_whoever_asks(cur, sent, woken):
    """A page opened while playback's or the background's fetch of him is
    in flight waits for its end, then asks for what it still lacks; the
    background passes over an artist a page is fetching."""
    artist = _artist(cur, "In Flight", listened_secs=3000)
    sent.answers["In Flight"] = _info("In Flight")
    entity = ("artist", artist)

    assert lastfm.claim(entity)
    assert lastfm.ask_page(artist, "In Flight") == "pending"
    assert background_enrichment._step_missing_artists(30)["processed"] == 0
    assert sent.log == []
    lastfm.release(entity)
    assert woken()

    assert lastfm.ask_page(artist, "In Flight") == "pending"
    assert woken()
    assert len(sent.log) == 3 and not _info_marker(cur, artist)


def test_a_fetch_the_budget_cut_short_is_asked_again_within_what_is_left(cur, sent, woken, monkeypatch):
    """Three left when the page asked; a request elsewhere took one before
    its getTopTags: nothing of it is stored, and the page's re-read finds
    the month spent rather than a fetch marked done."""
    artist = _stub(cur, "Cut Short")
    sent.answers["Cut Short"] = _info("Cut Short")
    _spend(cur, "person", lastfm.MONTHLY_BUDGET - 3)
    download = pylast._Request._download_response

    def elsewhere_too(request):
        body = download(request)
        if request.params.get("method") == "artist.getInfo":
            _spend(cur, "person", lastfm.MONTHLY_BUDGET)
        return body
    monkeypatch.setattr(pylast._Request, "_download_response", elsewhere_too)

    assert lastfm.ask_page(artist, "Cut Short") == "pending"
    assert woken()

    assert ("page", artist) not in lastfm._asked
    assert lastfm.ask_page(artist, "Cut Short") == "next_month"


def test_an_error_verdict_holds_a_bio_only_artist_for_its_window(cur, sent):
    """The `info` row owes the full set, but not past Last.fm's own verdict
    on it: an error waits its 7 days, as a bio does."""
    artist = _artist(cur, "Erring", listened_secs=3000)
    cur.execute("INSERT INTO artist_bios (artist_id, source, summary, content, listeners) "
                "VALUES (%s, 'lastfm', 'A duo.', 'A duo from Turku.', 8)", (artist,))
    for kind, status, days in (("info", "success", 3), ("bio", "error", 2)):
        cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, "
                    "data, fetch_status, updated_at) VALUES ('artist', %s, 'lastfm', %s, '{}', %s, "
                    "now() - make_interval(days => %s))", (artist, kind, status, days))

    assert background_enrichment._step_missing_artists(30)["processed"] == 0
    assert lastfm.ask_page(artist, "Erring") is None
    # its window past (written anew: an UPDATE's trigger stamps updated_at now)
    cur.execute("DELETE FROM external_metadata WHERE entity_id = %s AND metadata_type = 'bio'",
                (artist,))
    cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, "
                "data, fetch_status, updated_at) VALUES ('artist', %s, 'lastfm', 'bio', '{}', "
                "'error', now() - interval '8 days')", (artist,))
    sent.answers["Erring"] = _info("Erring")
    assert background_enrichment._step_missing_artists(30)["success"] == 1


def test_an_opened_genre_page_asks_its_text_once(cur, sent, woken):
    genre = str(uuid.uuid4())
    cur.execute("INSERT INTO genres (id, name) VALUES (%s, 'shoegaze')", (genre,))
    sent.answers["shoegaze"] = _tag_info("shoegaze")

    assert lastfm.ask_genre(genre, "shoegaze") == "pending"
    assert woken()

    cur.execute("SELECT summary FROM genre_descriptions WHERE genre_id = %s", (genre,))
    assert cur.fetchone() == ("shoegaze is a genre.",)
    lastfm._asked.clear()
    assert lastfm.ask_genre(genre, "shoegaze") is None
    assert sent.log == [("tag.getInfo", "shoegaze")] and _ledger(cur) == {"person": 1}


_NOTICE = ("Read more on Last.fm. User-contributed text is available under the Creative "
           "Commons By-SA License; additional terms may apply.")
_LINK = '<a href="https://www.last.fm/{kind}/{name}">Read more on Last.fm</a>'
_LICENCE = (". User-contributed text is available under the Creative Commons By-SA License; "
            "additional terms may apply.")


def test_the_pages_show_last_fms_notices_under_its_text(cur, sent):
    """Last.fm's terms (4.2.4, the legal read of 2026-12-09) ask its licence
    notices kept, and the text's own CC BY-SA its attribution: the artist
    and genre pages carry them as the text's notice, the stored rows whole."""
    from routers.artists import get_artist
    from routers.genres import get_genre
    artist = _artist(cur, "Noticed", owned_secs=300)
    cur.execute("INSERT INTO artist_bios (artist_id, source, summary, content, listeners) "
                "VALUES (%s, 'lastfm', %s, %s, 8)",
                (artist, "A duo. " + _LINK.format(kind="music", name="Noticed"),
                 "A duo from Turku. " + _LINK.format(kind="music", name="Noticed") + _LICENCE))
    genre = str(uuid.uuid4())
    cur.execute("INSERT INTO genres (id, name) VALUES (%s, 'shoegaze')", (genre,))
    cur.execute("INSERT INTO genre_descriptions (genre_id, source, summary, content) "
                "VALUES (%s, 'lastfm', %s, %s)",
                (genre, "Loud and dreamy. " + _LINK.format(kind="tag", name="shoegaze"),
                 "Loud and dreamy guitars. " + _LINK.format(kind="tag", name="shoegaze") + _LICENCE))
    _spend(cur, "person", lastfm.MONTHLY_BUDGET)          # nothing asked: the stored rows alone

    page = get_artist(artist, sort="release_year", mbid=None)
    assert page["bio_notice"] == _NOTICE
    assert page["bio"].endswith(_LICENCE)
    assert get_genre(genre)["text_notice"] == _NOTICE
    assert sent.log == []


@pytest.fixture
def coverless(cur, monkeypatch):
    """An owned folder no file of which carries art, its album bound to a
    release group, resolved through its route (/api/covers/by-media): every
    outside image the node fetched (`urls`), the Cover Art Archive
    answering `caa` ("art", "none" or "down"); the route's outside-art
    breaker closed and its cache empty."""
    import io
    from collections import OrderedDict
    import covers
    from PIL import Image
    from routers import covers as covers_route
    image = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 40, 40)).save(image, "JPEG")
    folder = SimpleNamespace(urls=[], caa="art")
    _artist(cur, "Coverless", owned_secs=300)
    folder.rg = str(uuid.uuid4())
    cur.execute("UPDATE albums SET musicbrainz_id = %s", (folder.rg,))
    cur.execute("SELECT id FROM media_files")
    folder.media_file = cur.fetchone()[0]
    monkeypatch.setattr(covers, "resolve_cover_for_media_file", lambda db, mid: None)
    for name, fresh in (("_art_cache", OrderedDict()), ("_art_misses", OrderedDict()),
                        ("_art_inflight", {}), ("_art_failures", {}), ("_art_open", set()),
                        ("_folder_locks", {})):
        monkeypatch.setattr(covers_route, name, fresh)

    async def fetch_art(source, url, quiet=False):
        folder.urls.append(url)
        return {"art": (200, "image/jpeg", image.getvalue()), "none": (404, "", b""),
                "down": (502, "", b"")}[folder.caa]
    monkeypatch.setattr(covers_route, "fetch_art", fetch_art)
    return folder


def _resolve(folder) -> int:
    """The route's status for the folder's file; the cover it pinned is
    media_files.cover_id."""
    import asyncio
    from routers.covers import get_cover_by_media
    return asyncio.run(get_cover_by_media(folder.media_file)).status_code


def _cover_id(cur):
    cur.execute("SELECT cover_id::text FROM media_files")
    return cur.fetchone()[0]


def test_a_folder_cover_comes_from_the_cover_art_archive_and_never_last_fm(cur, coverless, sent):
    """Last.fm's terms forbid storing its images (4.1, 5.1.8, the legal
    read of 2026-12-09): a folder's outside cover is the Cover Art
    Archive's front of its release group, else the sentinel."""
    import covers
    assert _resolve(coverless) == 200
    assert coverless.urls == [f"https://coverartarchive.org/release-group/{coverless.rg}/front-500"]
    cur.execute("SELECT source_path FROM covers WHERE id = %s", (_cover_id(cur),))
    assert cur.fetchone() == (f"caa:{coverless.rg}",)

    coverless.caa = "none"
    coverless.rg = str(uuid.uuid4())
    cur.execute("UPDATE albums SET musicbrainz_id = %s", (coverless.rg,))
    cur.execute("UPDATE media_files SET cover_id = NULL")
    assert _resolve(coverless) == 404
    assert _cover_id(cur) == str(covers.SENTINEL_COVER_ID)
    assert sent.log == [] and _ledger(cur) == {}
    assert not hasattr(lastfm.LastFmService, "get_album_cover_url")


def test_a_cover_art_archive_that_does_not_answer_pins_nothing_and_trips_the_breaker(cur, coverless):
    """A folder's fetch is the phantom covers' own (routers/covers
    ._art_lookup): failures pin nothing, and once the breaker is open with
    its probe out a folder defers at once, no worker held on a timeout."""
    from routers import covers as covers_route
    coverless.caa = "down"
    for _ in range(covers_route._ART_TRIP_FAILURES):
        assert _resolve(coverless) == 404 and _cover_id(cur) is None
    assert "caa" in covers_route._art_open
    asked = len(coverless.urls)

    covers_route._art_inflight["probe"] = ("caa", None)
    assert _resolve(coverless) == 404 and _cover_id(cur) is None
    assert len(coverless.urls) == asked


def test_playback_asks_for_the_playing_and_the_next_tracks_once_a_pair(monkeypatch):
    from playback.manager import PlaybackManager
    asked = []
    monkeypatch.setattr(lastfm, "ask_for_tracks", asked.append)
    nexts = {2: SimpleNamespace(track_id="t2"), 3: None}
    m = PlaybackManager.__new__(PlaybackManager)
    m.queue = SimpleNamespace(item_at=nexts.get)
    m._shown_key = None
    one = SimpleNamespace(track_id="t1")

    m._ask_shown(one, 1)
    m._ask_shown(one, 1)                  # the 1 Hz tick: the same pair
    m._ask_shown(SimpleNamespace(track_id="t2"), 2)

    assert asked == [["t1", "t2"], ["t2"]]


# -- MusicBrainz's word on type and gender ---------------------------------------

_PERSON, _GROUP = 1, 2
_MALE, _FEMALE, _NON_BINARY = 1, 2, 5


def _mb_row(cur, gid: str, type_, gender=None) -> list:
    """An mb_artist row as a slice carries it (SLICE_TABLES' columns)."""
    from desktop.p2p.mb_slice_queries import SLICE_TABLES
    cur.execute("SELECT coalesce(max(id), 0) + 1 FROM mb_artist")
    row = dict.fromkeys(SLICE_TABLES["mb_artist"])
    row.update(id=cur.fetchone()[0], gid=gid, name="x", sort_name="x", type=type_, gender=gender)
    return [row[c] for c in SLICE_TABLES["mb_artist"]]


def _mb(cur, gid: str, type_, gender=None) -> None:
    from desktop.p2p.mb_slice_queries import SLICE_TABLES
    cols = SLICE_TABLES["mb_artist"]
    cur.execute(f"INSERT INTO mb_artist ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                _mb_row(cur, gid, type_, gender))


def _bind(cur, artist: str, gid: str) -> None:
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                "VALUES (%s, %s, 'name_exact')", (gid, artist))


def _facts(cur, artist: str) -> tuple:
    cur.execute("SELECT artist_type::text, gender::text FROM artists WHERE id = %s", (artist,))
    return cur.fetchone()


def _bio_says(cur, artist: str, gender: str) -> None:
    cur.execute("UPDATE artists SET bio_gender = %s, gender = %s WHERE id = %s",
                (gender, gender, artist))


def test_a_bound_mbid_gives_a_person_her_gender_and_a_group_keeps_the_bios(cur):
    singer, band, other = _stub(cur, "Adele"), _stub(cur, "ABBA"), _stub(cur, "Someone")
    _bio_says(cur, band, "mixed")
    _bio_says(cur, other, "male")
    for artist, type_, gender in ((singer, _PERSON, _FEMALE), (band, _GROUP, None),
                                  (other, _PERSON, _NON_BINARY)):
        gid = str(uuid.uuid4())
        _mb(cur, gid, type_, gender)
        _bind(cur, artist, gid)

    assert _facts(cur, singer) == ("solo", "female")
    assert _facts(cur, band) == ("band", "mixed")
    assert _facts(cur, other) == ("solo", "male")     # no honest place: the bio's word stays


def test_a_word_musicbrainz_withdraws_goes_with_it(cur):
    """A namesake bound later, or one this node has no row for, leaves the
    name no word of MusicBrainz's; a binding removed gives the word back."""
    name = _stub(cur, "Basil")
    he, she, unseen = (str(uuid.uuid4()) for _ in range(3))
    _mb(cur, he, _PERSON, _MALE)
    _mb(cur, she, _PERSON, _FEMALE)

    _bind(cur, name, he)
    assert _facts(cur, name) == ("solo", "male")
    _bind(cur, name, she)
    assert _facts(cur, name) == ("solo", "unknown")
    cur.execute("DELETE FROM artist_mbids WHERE mbid = %s", (she,))
    assert _facts(cur, name) == ("solo", "male")
    _bind(cur, name, unseen)
    assert _facts(cur, name) == ("unknown", "unknown")


def test_a_statement_applies_once_over_every_binding_it_changed(cur):
    """The triggers fire once a statement (a bulk bind is one apply): every
    artist it bound takes his word, a binding moved to another artist gives
    the word to him and takes it from the first, and a statement that moves
    no binding (a confidence) applies nothing."""
    she, he = _stub(cur, "Bulk One"), _stub(cur, "Bulk Two")
    g1, g2 = str(uuid.uuid4()), str(uuid.uuid4())
    _mb(cur, g1, _PERSON, _FEMALE)
    _mb(cur, g2, _PERSON, _MALE)
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES "
                "(%s, %s, 'name_exact'), (%s, %s, 'name_exact')", (g1, she, g2, he))
    assert (_facts(cur, she), _facts(cur, he)) == (("solo", "female"), ("solo", "male"))

    cur.execute("SELECT updated_at FROM artists WHERE id = %s", (she,))
    stamped = cur.fetchone()[0]
    cur.execute("UPDATE artist_mbids SET confidence = 'phantom' WHERE mbid = %s", (g1,))
    cur.execute("SELECT updated_at FROM artists WHERE id = %s", (she,))
    assert cur.fetchone()[0] == stamped

    cur.execute("UPDATE artist_mbids SET artist_id = %s WHERE mbid = %s", (he, g1))
    assert (_facts(cur, she), _facts(cur, he)) == (("unknown", "unknown"), ("solo", "unknown"))


def test_a_removed_dump_takes_musicbrainzs_word_back(cur, monkeypatch, tmp_path):
    import mb_dump_load
    monkeypatch.setattr(mb_dump_load, "_DATA", str(tmp_path))
    monkeypatch.setattr(mb_dump_load, "VERSION_PATH", str(tmp_path / "VERSION"))
    singer = _stub(cur, "Dump Singer")
    _bio_says(cur, singer, "male")
    gid = str(uuid.uuid4())
    _mb(cur, gid, _PERSON, _FEMALE)
    _bind(cur, singer, gid)
    assert _facts(cur, singer) == ("solo", "female")

    mb_dump_load.delete_dump()

    assert _facts(cur, singer) == ("unknown", "male")


def test_a_collaboration_made_and_unmade_derives_its_type_and_gender_again(cur):
    """canon.split makes a collaboration (the bio's gender alone); a demotion
    makes it a whole artist again (MusicBrainz's word holds)."""
    duo = _stub(cur, "Split Duo")
    _bio_says(cur, duo, "mixed")
    gid = str(uuid.uuid4())
    _mb(cur, gid, _PERSON, _MALE)
    _bind(cur, duo, gid)
    assert _facts(cur, duo) == ("solo", "male")
    cur.execute("UPDATE artists SET artist_type = 'collaboration' WHERE id = %s", (duo,))
    cur.execute("SELECT apply_mb_artist_facts(ARRAY[%s::uuid])", (duo,))
    assert _facts(cur, duo) == ("collaboration", "mixed")
    cur.execute("UPDATE artists SET artist_type = 'unknown' WHERE id = %s", (duo,))
    cur.execute("SELECT apply_mb_artist_facts(ARRAY[%s::uuid])", (duo,))
    assert _facts(cur, duo) == ("solo", "male")


def test_rows_that_arrive_after_the_binding_give_their_word(cur, scratch_dsn):
    """A dump-less node binds an MBID before the slice brings its row
    (the seed's bindings, a canon tier's): the slice's insert applies it."""
    import psycopg2
    from desktop import mb_slice_client
    late = _stub(cur, "Late Row")
    gid = str(uuid.uuid4())
    _bind(cur, late, gid)
    assert _facts(cur, late) == ("unknown", "unknown")

    conn = psycopg2.connect(scratch_dsn)
    try:
        received, inserted, clashes = mb_slice_client.insert_rows(
            conn, "late row", {"mb_artist": [_mb_row(cur, gid, _PERSON, _FEMALE)]})
        conn.commit()
    finally:
        conn.close()

    assert (inserted, clashes) == (1, [])
    assert _facts(cur, late) == ("solo", "female")


def test_a_collaboration_keeps_its_type_and_the_bios_gender(cur):
    duo = _stub(cur, "Basil & Rosemary")
    cur.execute("UPDATE artists SET artist_type = 'collaboration' WHERE id = %s", (duo,))
    _bio_says(cur, duo, "mixed")
    gid = str(uuid.uuid4())
    _mb(cur, gid, _PERSON, _MALE)
    _bind(cur, duo, gid)
    assert _facts(cur, duo) == ("collaboration", "mixed")


def test_the_bios_pronouns_never_overrule_musicbrainz_and_are_kept_apart(cur):
    from database import get_db_context
    singer, nameless = _stub(cur, "Sade Adu"), _stub(cur, "No MBID")
    gid = str(uuid.uuid4())
    _mb(cur, gid, _PERSON, _FEMALE)
    _bind(cur, singer, gid)
    bio = ("He was born in a town. He moved; his band, his songs, his voice. " * 4)

    with get_db_context() as db:
        for artist in (singer, nameless):
            lastfm.LastFmService._update_artist_gender(db, artist, bio)
        db.commit()

    assert _facts(cur, singer)[1] == "female" and _facts(cur, nameless)[1] == "male"
    cur.execute("SELECT bio_gender::text FROM artists WHERE id = %s", (singer,))
    assert cur.fetchone() == ("male",)
    cur.execute("DELETE FROM artist_mbids WHERE artist_id = %s", (singer,))
    assert _facts(cur, singer)[1] == "male"
