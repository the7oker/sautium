"""ARTIST-CASE-1: an artist bound to an MBID is written in MusicBrainz's capitals.

An artist's id folds the case, so "PINK FLOYD" bound to MusicBrainz's "Pink
Floyd" was no rename to any pass, and every mint left the row it found: the
name stayed as the first tag wrote it. canon.content.write_mb_capitals is the
one writer now, at every canon pass's end over all bound artists and after the
phantom layer's own binds. On a real PostgreSQL built from the migrations;
MusicBrainz is made up (mb_fakes); skipped without a cluster."""

import itertools
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import mb_fakes  # noqa: E402
from mb_fakes import FakeMusicBrainz, Slice, dump_fed, drain, mbid, record  # noqa: E402

VARIOUS = "89ad4ac3-39f7-470e-963a-56509c546377"
SONGS = [("Ember", 200.0), ("Glass", 211.0), ("Pulses", 222.0), ("Parade", 180.0)]
OTHERS = [("Static", 190.0), ("Mirror", 205.0), ("Red Line", 260.0)]


@pytest.fixture
def node(scratch_dsn, monkeypatch, tmp_path):
    """A node with the MusicBrainz dump and a folder a scan can read."""
    import scanner
    from config import settings
    (tmp_path / "music").mkdir()
    monkeypatch.setattr(settings, "music_library_path", str(tmp_path / "music"))
    monkeypatch.setattr(settings, "music_host_path", (tmp_path / "host").as_posix())
    monkeypatch.setattr(scanner, "folder_unreachable", lambda path, wake=True: False)
    for conn in dump_fed(scratch_dsn, monkeypatch):
        with conn.cursor() as cur:
            cur.execute("TRUNCATE listening_history, similar_artists, artist_name_aliases CASCADE")
        yield conn


@pytest.fixture
def slice_node(scratch_dsn, monkeypatch):
    """A node with slices and no dump, and what MusicBrainz answers it."""
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    import mb_answers
    monkeypatch.setattr(mb_answers, "_wakers", {})
    yield conn, FakeMusicBrainz().install(monkeypatch)
    conn.close()
    pool.closeall()
    engine.dispose()


def rip(by: str, album: str, songs) -> None:
    """A folder of files, brought in by the scanner."""
    from test_canon_pass_db import World, bring
    bring([World._file(f"{by}/{album}", n, len(songs), t, by, by, album, sec)
           for n, (t, sec) in enumerate(songs, 1)])


def row(cur, name: str) -> str:
    from uuid_utils import artist_uuid
    aid = str(artist_uuid(name))
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (aid, name))
    return aid


def bind(cur, artist_id: str, gid: str, confidence: str = "overlap_verified") -> None:
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, %s)",
                (gid, artist_id, confidence))


def bound(cur, name: str, mb_name: str, confidence: str = "overlap_verified") -> str:
    gid = mbid()
    Slice(cur).artist(gid, mb_name)
    aid = row(cur, name)
    bind(cur, aid, gid, confidence)
    return aid


def name_of(cur, artist_id: str) -> str:
    cur.execute("SELECT name FROM artists WHERE id = %s", (artist_id,))
    return cur.fetchone()[0]


def rows_as_written(cur) -> dict:
    """Every artist row with the transaction that wrote it last."""
    cur.execute("SELECT id::text, name, xmin::text FROM artists")
    return {r[0]: r[1:] for r in cur.fetchall()}


# -- a library's artists ---------------------------------------------------------

@pytest.mark.parametrize("tag, theirs", (
    ("kilnworks", "Kilnworks"), ("PINK FLOYD", "Pink Floyd"), ("the beatles", "The Beatles"),
    ("DEADMAU5", "deadmau5"), ("BJÖRK", "Björk"), ("СПЛИН", "Сплин")))
def test_a_scanned_artist_takes_musicbrainzs_capitals_and_keeps_them(node, tag, theirs):
    from canon.content import canonicalize_pending
    from uuid_utils import artist_uuid
    with node.cursor() as cur:
        s = Slice(cur)
        by = s.credit((s.artist(mbid(), theirs), theirs))
        record(s, by, "First Light", SONGS)
        record(s, by, "Second Sun", OTHERS)
        rip(tag, "First Light", SONGS)
        assert name_of(cur, artist_uuid(tag).hex) == tag

        canonicalize_pending()
        assert name_of(cur, artist_uuid(tag).hex) == theirs
        cur.execute("SELECT count(*) FROM track_artists WHERE artist_id = %s", (str(artist_uuid(tag)),))
        assert cur.fetchone() == (len(SONGS),)

        # a second pass writes nothing, and the next album of the same tag
        # gives the old capitals back at no step of its import or its canon
        written = rows_as_written(cur)
        canonicalize_pending()
        assert rows_as_written(cur) == written
        rip(tag, "Second Sun", OTHERS)
        assert name_of(cur, artist_uuid(tag).hex) == theirs
        canonicalize_pending()
        cur.execute("SELECT DISTINCT a.name FROM artists a JOIN track_artists ta ON ta.artist_id = a.id")
        assert cur.fetchall() == [(theirs,)]


@pytest.mark.parametrize("ours, theirs", (
    ("Sinead O'Connor", "Sinéad O’Connor"),        # an accent and an apostrophe
    ("BJORK", "Björk"),                            # an accent beside the capitals
    ("guns n' roses", "Guns N’ Roses"),            # an apostrophe beside them
    ("AC-DC", "AC/DC"),
    ("METIN ILHAN", "Metin İlhan"),                # a dotted İ is no I: another id
    ("Metin ilhan", "Metin İlhan"),
    ("Kraftwerk", "Kraftwerk")))
def test_nothing_but_capitals_is_written(node, ours, theirs):
    from canon.content import canonicalize_pending
    with node.cursor() as cur:
        aid = bound(cur, ours, theirs)
        before = rows_as_written(cur)
        assert canonicalize_pending()["capitals"] == 0
        assert name_of(cur, aid) == ours and rows_as_written(cur) == before


def test_an_artist_nobody_bound_keeps_his_tags_form(node):
    from canon.content import canonicalize_pending
    with node.cursor() as cur:
        Slice(cur).artist(mbid(), "Pink Floyd")
        aid = row(cur, "PINK FLOYD")
        canonicalize_pending()
        assert name_of(cur, aid) == "PINK FLOYD"


@pytest.mark.parametrize("confidence", ("overlap_verified", "alias_exact", "name_exact", "phantom", "ai"))
def test_a_node_already_there_is_healed_by_a_pass_with_nobody_due(node, confidence):
    from canon.content import canonicalize_pending
    with node.cursor() as cur:
        aid = bound(cur, "PINK FLOYD", "Pink Floyd", confidence)
        cur.execute("UPDATE artists SET last_mb_sync = now(), name_latin = 'old', alias_read_rev = 1 "
                    "RETURNING last_mb_sync")
        mark = cur.fetchone()[0]
        st = canonicalize_pending()
        assert (st["pending"], st["capitals"]) == (0, 1)
        cur.execute("SELECT name, name_latin, alias_read_rev, last_mb_sync FROM artists WHERE id = %s", (aid,))
        assert cur.fetchone() == ("Pink Floyd", "pink floyd", None, mark)
        before = rows_as_written(cur)
        assert canonicalize_pending()["capitals"] == 0
        assert rows_as_written(cur) == before


# -- an artist of two MBIDs ------------------------------------------------------

@pytest.mark.parametrize("ours, theirs, written", (
    ("SPACE", ("Space", "SPACE"), "SPACE"),                    # one of them has it
    ("space", ("Space", "SPACE"), "SPACE"),                    # the first by its code points
    ("Nova", ("NOVA", "Nova Reed"), "Nova"),                   # the other is another name: two people
    ("Nova", ("Nova", "NOVA", "Nova Reed"), "Nova")))
def test_two_mbids_name_him_the_same_in_every_order(node, ours, theirs, written):
    from canon.content import canonicalize_pending
    with node.cursor() as cur:
        s = Slice(cur)
        for order in itertools.permutations(theirs):
            cur.execute("TRUNCATE artists, mb_artist CASCADE")
            aid = row(cur, ours)
            for name in order:
                gid = mbid()
                s.artist(gid, name)
                bind(cur, aid, gid)
            canonicalize_pending()
            assert name_of(cur, aid) == written, order
            assert canonicalize_pending()["capitals"] == 0


# -- a node fed by slices --------------------------------------------------------

def test_a_node_fed_by_slices_takes_musicbrainzs_answer_never_a_peers_row(slice_node):
    import mb_answers
    from canon.content import canonicalize_pending
    conn, mb = slice_node
    gid, gone, target = mbid(), mbid(), mbid()
    with conn.cursor() as cur:
        s = Slice(cur)
        s.artist(gid, "pInK fLoYd")
        s.artist(gone, "THE beatles")
        floyd, beatles = row(cur, "PINK FLOYD"), row(cur, "the beatles")
        bind(cur, floyd, gid)
        bind(cur, beatles, gone)
        canonicalize_pending()
        assert (name_of(cur, floyd), name_of(cur, beatles)) == ("PINK FLOYD", "the beatles")

        mb.artist(gid, "Pink Floyd")
        mb.artist(target, "The Beatles")
        mb.merge("artist", gone, target)
        for key, m in ((floyd, gid), (beatles, gone)):
            asks = mb_answers.Asks("owned_artist", key, mb_answers.PRIORITY_OWNED)
            asks.need("artist", m)
            asks.flush()
        drain()
        assert canonicalize_pending()["capitals"] == 2
        assert (name_of(cur, floyd), name_of(cur, beatles)) == ("Pink Floyd", "The Beatles")
        assert canonicalize_pending()["capitals"] == 0


def test_the_second_of_two_mbids_is_waited_for(slice_node):
    """Written on the first answer alone, the name would be the first one's to come."""
    import mb_answers
    from canon.content import canonicalize_pending
    conn, mb = slice_node
    first, second = mbid(), mbid()
    mb.artist(first, "Space")
    mb.artist(second, "SPACE")
    with conn.cursor() as cur:
        aid = row(cur, "space")
        bind(cur, aid, first)
        bind(cur, aid, second)
        for gid, written in ((first, "space"), (second, "SPACE")):
            asks = mb_answers.Asks("owned_artist", aid, mb_answers.PRIORITY_OWNED)
            asks.need("artist", gid)
            asks.flush()
            drain()
            canonicalize_pending()
            assert name_of(cur, aid) == written


def test_various_artists_needs_no_answer(slice_node):
    from canon.content import canonicalize_pending
    conn, mb = slice_node
    with conn.cursor() as cur:
        Slice(cur).artist(VARIOUS, "vArIoUs aRtIsTs")
        aid = row(cur, "VARIOUS ARTISTS")
        canonicalize_pending()
        assert name_of(cur, aid) == "Various Artists"
    assert mb.asked == []


# -- the phantom layer, which runs with no pass over the library -----------------

def test_a_similar_artist_bound_by_name_takes_them_at_once(node):
    from canon.phantom import canonize_phantom_similars
    with node.cursor() as cur:
        Slice(cur).artist(mbid(), "Pink Floyd")
        seed, stub = row(cur, "Nova"), row(cur, "PINK FLOYD")
        cur.execute("INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source) "
                    "VALUES (%s, %s, 0.9, 'lastfm')", (seed, stub))
        assert canonize_phantom_similars()["canonized"] == 1
        assert name_of(cur, stub) == "Pink Floyd"


def test_a_credit_head_someone_heard_takes_them_at_once(node):
    from canon.phantom import canonize_engaged_credit_heads
    rec, album, track = mbid(), str(uuid.uuid4()), str(uuid.uuid4())
    with node.cursor() as cur:
        s = Slice(cur)
        by = s.credit((s.artist(mbid(), "Pink Floyd"), "Pink Floyd"))
        s.release(mbid(), "Comp", s.release_group(mbid(), "Comp", by), by, [("Tune", 200000, rec)])
        head = row(cur, "pink floyd")
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Comp')", (album,))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Tune')", (track,))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (track, head))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, position, recording_mbid, length_ms) "
                    "VALUES (%s, %s, 1, %s, 200000)", (album, track, rec))
        cur.execute("INSERT INTO listening_history (track_id, started_at, ended_at, duration_listened, completed, "
                    "skipped) VALUES (%s, %s, %s, 200, TRUE, FALSE)",
                    (track, datetime(2026, 9, 1, tzinfo=timezone.utc), datetime(2026, 9, 1, 0, 4, tzinfo=timezone.utc)))
        assert canonize_engaged_credit_heads()["canonized"] == 1
        assert name_of(cur, head) == "Pink Floyd"


# -- who else reads the letters --------------------------------------------------

def test_what_the_owner_said_of_a_name_follows_it(node):
    from canon.content import canonicalize_pending
    refused = mbid()
    with node.cursor() as cur:
        bound(cur, "PINK FLOYD", "Pink Floyd")
        # ... and a word kept under the new letters already stays as it is
        bound(cur, "the beatles", "The Beatles")
        for name in ("PINK FLOYD", "the beatles", "The Beatles"):
            cur.execute("INSERT INTO ai_artist_refusals (name, mbid) VALUES (%s, %s)", (name, refused))
            cur.execute("INSERT INTO ai_artist_abstentions (name, digest, kind, conf, mbid) "
                        "VALUES (%s, %s, 'unsure', 'med', %s)", (name, f"of {name}", refused))
            cur.execute("INSERT INTO ai_artist_verdicts (name, mbid, mb_name) VALUES (%s, %s, 'Pink Floyd')",
                        (name, refused))
        canonicalize_pending()
        cur.execute("SELECT name, digest FROM ai_artist_abstentions ORDER BY name COLLATE \"C\"")
        assert cur.fetchall() == [("Pink Floyd", "of PINK FLOYD"), ("The Beatles", "of The Beatles"),
                                  ("the beatles", "of the beatles")]
        for memo in ("ai_artist_refusals", "ai_artist_verdicts"):
            cur.execute(f"SELECT name FROM {memo} ORDER BY name COLLATE \"C\"")
            assert [r[0] for r in cur.fetchall()] == ["Pink Floyd", "The Beatles", "the beatles"], memo


@pytest.fixture
def ai(node, monkeypatch):
    """The AI canon beside two MusicBrainz artists named Nova, the owner's files
    tagged "NOVA"; `ai.says(pick, conf, meanwhile)` is what the model answers."""
    from types import SimpleNamespace
    import database
    from canon import ai_canon
    monkeypatch.setattr(ai_canon, "SessionLocal", database.SessionLocal)
    monkeypatch.setattr(ai_canon, "_provider", lambda: SimpleNamespace(name="anthropic", models=lambda: ["m"]))
    one, other = mbid(), mbid()

    def says(pick, conf, meanwhile=lambda: None):
        def ask(prompt, model, provider):
            meanwhile()
            return [{"n": 1, "pick": pick, "conf": conf, "why": "x"}]
        monkeypatch.setattr(ai_canon, "_ask", ask)

    with node.cursor() as cur:
        s = Slice(cur)
        s.artist(one, "Nova")
        s.artist(other, "Nova")
        rip("NOVA", "Demo", SONGS)
        yield SimpleNamespace(cur=cur, one=one, other=other, says=says, run=ai_canon.ai_canonize, canon=ai_canon)


def kept(cur) -> dict:
    out = {}
    for what, sql in (("artist", "SELECT name FROM artists"), ("bound", "SELECT mbid::text FROM artist_mbids"),
                      ("verdict", "SELECT name FROM ai_artist_verdicts"), ("refused", "SELECT name FROM ai_artist_refusals"),
                      ("memo", "SELECT name || ' ' || kind || ' ' || (approved_at IS NOT NULL)::text "
                               "FROM ai_artist_abstentions")):
        cur.execute(sql)
        out[what] = [r[0] for r in cur.fetchall()]
    return out


def test_the_owners_undo_finds_what_he_applied_under_the_old_capitals(ai):
    """The toast names the artist as the page drew him; a pass came between."""
    from canon.content import canonicalize_pending
    ai.says(ai.one, "med")
    ai.run()
    assert [p["name"] for p in ai.canon.not_sure_picks()] == ["NOVA"]
    assert ai.canon.apply_pick("NOVA", ai.one)["outcome"] == "applied"
    canonicalize_pending()
    assert kept(ai.cur) == {"artist": ["Nova"], "bound": [ai.one], "verdict": ["Nova"], "refused": [],
                            "memo": ["Nova unsure true"]}
    ai.canon.undo_apply("NOVA", ai.one)
    assert kept(ai.cur) == {"artist": ["Nova"], "bound": [], "verdict": [], "refused": [],
                            "memo": ["Nova unsure false"]}
    assert [p["name"] for p in ai.canon.not_sure_picks()] == ["Nova"]
    # and his other words, said to the page as it was
    ai.canon.refuse_pick("NOVA", ai.one)
    assert (kept(ai.cur)["refused"], kept(ai.cur)["memo"]) == (["Nova"], ["Nova refused false"])
    ai.canon.undo_refuse("NOVA", ai.one)
    assert (kept(ai.cur)["refused"], kept(ai.cur)["memo"]) == ([], ["Nova unsure false"])
    assert ai.canon.apply_pick("NOVA", ai.one)["outcome"] == "applied"


def test_what_he_refused_while_the_model_thought_is_not_applied_after_a_pass(ai):
    from canon.content import canonicalize_pending
    from uuid_utils import artist_uuid
    bind(ai.cur, str(artist_uuid("NOVA")), ai.other, "ai")

    def meanwhile():
        ai.canon.refuse_pick("NOVA", ai.one)
        assert canonicalize_pending()["capitals"] == 1
    ai.says(ai.one, "high", meanwhile)
    assert ai.run()["canonized"] == 0
    now = kept(ai.cur)
    assert (now["bound"], now["verdict"], now["refused"]) == ([ai.other], [], ["Nova"])
    assert [m.split()[0] for m in now["memo"]] == ["Nova"]


def test_a_row_a_scan_holds_is_the_next_passs_and_no_pass_waits_for_it(node, scratch_dsn):
    import psycopg2
    from canon.content import canonicalize_pending
    with node.cursor() as cur:
        floyd, beatles = bound(cur, "PINK FLOYD", "Pink Floyd"), bound(cur, "the beatles", "The Beatles")
        scan, done = psycopg2.connect(scratch_dsn), []
        run = threading.Thread(target=lambda: done.append(canonicalize_pending()["capitals"]), daemon=True)
        try:
            with scan.cursor() as other:
                other.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Ember') RETURNING id", (str(uuid.uuid4()),))
                other.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                              (other.fetchone()[0], floyd))
            run.start()
            run.join(20)
            assert done == [1]
            assert (name_of(cur, floyd), name_of(cur, beatles)) == ("PINK FLOYD", "The Beatles")
            scan.commit()
        finally:
            scan.close()
            run.join(20)
        assert canonicalize_pending()["capitals"] == 1
        assert name_of(cur, floyd) == "Pink Floyd"


def test_an_artist_merged_into_a_row_of_other_capitals_ends_in_musicbrainzs(node):
    """The merge keeps the row it finds: "Beach Boys" onto "THE BEACH BOYS"."""
    import database
    from canon.content import canonicalize_pending
    from canon.identity import recanonicalize_artist
    with node.cursor() as cur:
        gid = mbid()
        Slice(cur).artist(gid, "The Beach Boys")
        old, held = row(cur, "Beach Boys"), row(cur, "THE BEACH BOYS")
        with database.SessionLocal() as db:
            assert recanonicalize_artist(db, old, "The Beach Boys") == held
            db.commit()
        bind(cur, held, gid)
        canonicalize_pending()
        assert name_of(cur, held) == "The Beach Boys"
