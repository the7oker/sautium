"""Imported scrobbles on a node with catalogue slices and no MusicBrainz
database (backend/canon/scrobbles.py, canon/confirm.py): a name is anchored
only on recordings MusicBrainz itself credits to the artist under a heard
title, the anchor is named by MusicBrainz, and a listen placed through the
catalogue rests on MusicBrainz's answer for its recording — the slice only
nominates. A node with the dump decides as before, asking nothing.

On the module's scratch database; MusicBrainz is tests/mb_fakes.py's fake."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import mb_fakes  # noqa: E402
from mb_fakes import FakeMusicBrainz, Slice, credit, drain, mbid  # noqa: E402

T0 = datetime(2026, 9, 20, 18, 0, tzinfo=timezone.utc)
SADE, KISS, SMOOTH, FORGED = mbid(), mbid(), mbid(), mbid()


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    fake = FakeMusicBrainz().install(monkeypatch)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE pending_scrobbles, pending_scrobble_artists, listening_history, "
                    "mb_slice_fetches CASCADE")
        # The slice the node holds for the name: Sade's songs on Love Deluxe,
        # and a third the slice credits to her that MusicBrainz does not have.
        s = Slice(cur)
        a = s.artist(SADE, "Sade")
        c = s.credit((a, "Sade"))
        g = s.release_group(mbid(), "Love Deluxe", c)
        s.release(mbid(), "Love Deluxe", g, c, [("Kiss of Life", 330000, KISS),
                                                ("Smooth operator", 298000, SMOOTH),
                                                ("Nothing Like Hers", 200000, FORGED)])
        cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES ('sade', 1)")
    yield conn, fake
    conn.close()
    pool.closeall()
    engine.dispose()


def _wait(cur, minutes, title, artist="Sade"):
    import lastfm_history
    nk = lastfm_history.name_key(artist)
    cur.execute("INSERT INTO pending_scrobble_artists (name_key) VALUES (%s) ON CONFLICT DO NOTHING",
                (nk,))
    cur.execute("INSERT INTO pending_scrobbles (played_at, artist, title, name_key) "
                "VALUES (%s, %s, %s, %s)", (T0 + timedelta(minutes=minutes), artist, title, nk))


def _musicbrainz_has_sade(fake, name="Sade"):
    fake.artist(SADE, name)
    fake.recording(KISS, "Kiss of Life", 330000, credit((name, SADE)))
    fake.recording(SMOOTH, "Smooth Operator", 298000, credit((name, SADE)))


def _anchored(cur):
    cur.execute("""SELECT a.name, am.mbid::text FROM pending_scrobble_artists n
                     JOIN artists a ON a.id = n.artist_id
                     JOIN artist_mbids am ON am.artist_id = a.id""")
    return cur.fetchall()


def test_a_name_waits_for_musicbrainz_then_anchors_on_the_recordings_it_confirms(node):
    from canon import scrobbles
    conn, fake = node
    _musicbrainz_has_sade(fake)
    with conn.cursor() as cur:
        _wait(cur, 0, "Kiss of Life")
        _wait(cur, 5, "Smooth Operator")

    first = scrobbles.resolve_names()

    assert first["resolved"] == 0 and first["waiting"] == 1
    with conn.cursor() as cur:
        cur.execute("SELECT checked_at, artist_id FROM pending_scrobble_artists")
        assert cur.fetchall() == [(None, None)]
        assert _anchored(cur) == []
    assert drain() >= 2
    assert scrobbles.resolve_names()["resolved"] == 1
    with conn.cursor() as cur:
        assert _anchored(cur) == [("Sade", SADE)]


def test_the_anchor_row_is_named_by_musicbrainz_not_by_the_slice(node):
    from canon import scrobbles
    conn, fake = node
    _musicbrainz_has_sade(fake, name="Sadé")
    with conn.cursor() as cur:
        _wait(cur, 0, "Kiss of Life")

    scrobbles.resolve_names()
    drain()
    scrobbles.resolve_names()

    with conn.cursor() as cur:
        assert _anchored(cur) == [("Sadé", SADE)]


def test_recordings_musicbrainz_does_not_have_anchor_nothing(node):
    from canon import scrobbles
    conn, fake = node
    fake.artist(SADE, "Sade")        # the artist is real; the heard song is not hers on MusicBrainz
    with conn.cursor() as cur:
        _wait(cur, 0, "Nothing Like Hers")

    scrobbles.resolve_names()
    drain()
    stats = scrobbles.resolve_names()

    assert stats["resolved"] == 0
    with conn.cursor() as cur:
        assert _anchored(cur) == []
        cur.execute("SELECT checked_at IS NOT NULL FROM pending_scrobble_artists")
        assert cur.fetchone() == (True,)


def _resolved_artist(cur) -> str:
    from uuid_utils import artist_uuid
    artist = str(artist_uuid("Sade"))
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Sade') ON CONFLICT DO NOTHING", (artist,))
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'phantom')",
                (SADE, artist))
    cur.execute("UPDATE pending_scrobble_artists SET artist_id = %s, checked_at = NULL", (artist,))
    return artist


def test_listens_are_placed_only_on_recordings_musicbrainz_confirms(node):
    from canon import scrobbles
    from uuid_utils import track_uuid
    conn, fake = node
    _musicbrainz_has_sade(fake)
    with conn.cursor() as cur:
        _wait(cur, 0, "Smooth Operator - Single Version")
        _wait(cur, 5, "Nothing Like Hers")
        artist = _resolved_artist(cur)

    first = scrobbles.bind_catalogue([artist])

    assert first["bound"] == 0 and first["waiting"] == 2
    drain()
    second = scrobbles.bind_catalogue([artist])
    assert second["bound"] == 1 and second["tracks_minted"] == 1
    assert second["not_in_catalogue"] == 1
    smooth = str(track_uuid("Smooth Operator", "Sade"))
    with conn.cursor() as cur:
        # The recording's own track, under MusicBrainz's title and length.
        cur.execute("SELECT title FROM tracks WHERE id = %s", (smooth,))
        assert cur.fetchone() == ("Smooth Operator",)
        cur.execute("SELECT track_id::text, duration_listened FROM listening_history")
        assert cur.fetchall() == [(smooth, 298)]
        cur.execute("SELECT title FROM pending_scrobbles")
        assert cur.fetchall() == [("Nothing Like Hers",)]


def test_a_recording_answered_inside_a_release_needs_no_request_of_its_own(node):
    import mb_answers
    from canon import scrobbles
    conn, fake = node
    rg = fake.release_group(mbid(), "Love Deluxe", credit(("Sade", SADE)))
    rel = fake.release(mbid(), "Love Deluxe", rg, credit(("Sade", SADE)),
                       [{"title": "Kiss of Life", "length": 330000, "recording": KISS}])
    mb_answers.store("release", rel, fake.lookup("release", rel))
    fake.asked.clear()
    with conn.cursor() as cur:
        _wait(cur, 0, "Kiss of Life")
        artist = _resolved_artist(cur)

    stats = scrobbles.bind_catalogue([artist])

    assert stats["bound"] == 1
    assert ("recording", KISS) not in fake.asked


def test_a_node_with_the_dump_decides_without_asking(node):
    from canon import scrobbles
    conn, fake = node
    with conn.cursor() as cur:
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"x\"')")
        _wait(cur, 0, "Kiss of Life")

    assert scrobbles.resolve_names()["resolved"] == 1
    assert fake.asked == []
    with conn.cursor() as cur:
        assert _anchored(cur) == [("Sade", SADE)]


def test_a_heard_name_the_slice_hangs_on_another_real_artist_anchors_nothing(node):
    """The heard credit's head must name the artist on MusicBrainz's own
    strings: a real cover act's real recordings carry the heard titles, and
    the slice gives it the heard name as an alias."""
    from canon import scrobbles
    conn, fake = node
    covers, creep, karma = mbid(), mbid(), mbid()
    with conn.cursor() as cur:
        s = Slice(cur)
        a = s.artist(covers, "Karaoke Kings", aliases=["Radiohead"])
        c = s.credit((a, "Karaoke Kings"))
        g = s.release_group(mbid(), "Karaoke Hits", c)
        s.release(mbid(), "Karaoke Hits", g, c, [("Creep", 238000, creep),
                                                ("Karma Police", 264000, karma)])
        cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES ('radiohead', 1)")
        _wait(cur, 0, "Creep", artist="Radiohead")
        _wait(cur, 5, "Karma Police", artist="Radiohead")
    fake.artist(covers, "Karaoke Kings")
    fake.recording(creep, "Creep", 238000, credit(("Karaoke Kings", covers)))
    fake.recording(karma, "Karma Police", 264000, credit(("Karaoke Kings", covers)))

    scrobbles.resolve_names()
    drain()
    scrobbles.resolve_names()

    with conn.cursor() as cur:
        assert _anchored(cur) == []


def test_a_listen_is_not_placed_on_a_track_a_wrong_binding_names(node):
    """A local track bound to the recording (a peer's sealed binding, a
    slice's stamp) takes the listen only when it is MusicBrainz's recording by
    title: a binding of "Kiss of Life" onto another song places nothing there."""
    from canon import scrobbles
    from mb_fakes import Library
    from uuid_utils import track_uuid
    conn, fake = node
    _musicbrainz_has_sade(fake)
    with conn.cursor() as cur:
        Library(cur, "Sade").album("Promise", [("Is It a Crime", 380)])
        other = str(track_uuid("Is It a Crime", "Sade"))
        cur.execute("INSERT INTO track_mbids (recording_mbid, track_id, confidence) "
                    "VALUES (%s, %s, 'overlap_verified')", (KISS, other))
        _wait(cur, 0, "Kiss of Life")
        artist = _resolved_artist(cur)

    scrobbles.bind_catalogue([artist])
    drain()
    scrobbles.bind_catalogue([artist])

    with conn.cursor() as cur:
        cur.execute("SELECT track_id::text FROM listening_history")
        assert cur.fetchall() == [(str(track_uuid("Kiss of Life", "Sade")),)]


def test_a_listen_waiting_on_its_recording_is_placed_when_the_answer_wakes_its_name(node, monkeypatch):
    """The waker names the scrobble name, not its artist: a placement that
    waited is taken again by that pass, though the name's attempt was stamped
    before (stage B decided it, its shelf was minted) and no stage hands the
    pass its artist."""
    import lastfm_history
    from canon import scrobbles
    conn, fake = node
    monkeypatch.setattr(scrobbles, "_after_binding", lambda **kw: None)
    monkeypatch.setattr(lastfm_history, "resume_below_budget", lambda: None)
    _musicbrainz_has_sade(fake)
    with conn.cursor() as cur:
        _wait(cur, 0, "Kiss of Life")
        artist = _resolved_artist(cur)
        cur.execute("UPDATE artists SET last_album_sync = now() - interval '1 day' WHERE id = %s",
                    (artist,))
        cur.execute("UPDATE pending_scrobble_artists SET checked_at = now()")

    assert scrobbles.bind_catalogue([artist])["waiting"] == 1
    drain()
    # What the answer's waker runs: a pass over the woken name.
    scrobbles.run_pass({"full": False, "names": ["sade"], "artists": []})

    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM listening_history")
        assert cur.fetchone() == (1,)


def _listening(dsn, *channels):
    import psycopg2
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        for ch in channels:
            cur.execute(f"LISTEN {ch}")
    return conn


def _heard(conn) -> set:
    import select
    got = set()
    while select.select([conn], [], [], 0.3) != ([], [], []):
        conn.poll()
        got |= {n.channel for n in conn.notifies}
        conn.notifies.clear()
    return got


def test_listens_that_land_wake_no_network_lane(node, scratch_dsn, monkeypatch):
    """Placed listens wake what feeds on them here — the enrichment loop, the
    DB steps, the notary — and no network lane of their own: the walk and
    both slice cycles hear of an import only through what those bring (the
    similar artists' stubs, minted albums), at their own pace and mixed with
    everything else, and nothing at all while its session reads, when the
    canon places nothing (test_lastfm_history.py) and draws the names it
    decides at random (test_scrobble_canon.py)."""
    import background_enrichment
    import notary
    from canon import scrobbles
    from playback import sessions
    from routers import settings
    woken = []
    monkeypatch.setattr(background_enrichment, "wake", lambda why: woken.append(("enrich", why)))
    monkeypatch.setattr(background_enrichment, "wake_db_steps", lambda why: woken.append(("db", why)))
    monkeypatch.setattr(notary, "wake", lambda why, full=False: woken.append(("notary", why)))
    monkeypatch.setattr(sessions, "rebuild_imported_sessions", lambda cur, touched: None)
    monkeypatch.setattr(settings, "notify_library_subscribers", lambda: None)
    listener = _listening(scratch_dsn, "sautium_sync_request", "sautium_lb_pending",
                          "sautium_enrich_done", "sautium_mb_pending")
    try:
        scrobbles._after_binding(minted=True, newest=T0)
        assert _heard(listener) == set()
    finally:
        listener.close()
    assert ("notary", "scrobble canon") in woken and ("enrich", "history import") in woken


def _resolved(cur, i: int, *, source: bool = True) -> tuple:
    """A resolved artist of the history, never shelved, a scrobble of his
    waiting: (his id, his MBID, his MusicBrainz credit in the slice)."""
    from uuid_utils import artist_uuid
    name, gid = f"Heard Band {i}", mbid()
    s = Slice(cur)
    c = s.credit((s.artist(gid, name), name))
    if source:
        cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES (%s, 1)", (name.lower(),))
    _wait(cur, i * 5, f"Other Song {i}", artist=name)
    aid = str(artist_uuid(name))
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (aid, name))
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'phantom')", (gid, aid))
    cur.execute("UPDATE pending_scrobble_artists SET artist_id = %s, checked_at = now() WHERE name_key = %s",
                (aid, name.lower()))
    return aid, gid, c


@pytest.fixture
def consumer(node, monkeypatch):
    """The scrobble canon's own consumer thread; `passes` is what each of its
    passes returned."""
    import threading
    import lastfm_history
    from canon import scrobbles
    monkeypatch.setattr(lastfm_history, "resume_below_budget", lambda: None)
    monkeypatch.setattr(scrobbles, "_after_binding", lambda **kw: None)
    # its own event: another file's test may have left the module's set
    monkeypatch.setattr(scrobbles, "_wake_event", threading.Event())
    passes, over = [], threading.Event()
    real = scrobbles.run_pass

    def counted(scope):
        if over.is_set():
            raise SystemExit
        passes.append(real(scope))
        return passes[-1]

    def consume():
        with pytest.raises(SystemExit):
            scrobbles._consume()

    monkeypatch.setattr(scrobbles, "run_pass", counted)
    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    yield passes
    over.set()
    scrobbles.wake(names=())
    thread.join(10)
    assert not thread.is_alive()


def _passes_settle(passes, at_least: int) -> int:
    """How many passes ran once no more come — for half a second none did."""
    import time
    until = time.monotonic() + 20
    while len(passes) < at_least and time.monotonic() < until:
        time.sleep(0.05)
    seen = -1
    while seen != len(passes) and time.monotonic() < until:
        seen = len(passes)
        time.sleep(0.5)
    return len(passes)


def test_artists_whose_answers_are_on_their_way_are_no_work_left(node, consumer):
    """More artists wait for MusicBrainz than a pass mints (B-623): each is
    asked for once and the matching rests — not a pass after a pass, each for
    nothing, for as long as MusicBrainz takes to answer."""
    from canon import scrobbles
    conn, _fake = node
    n = scrobbles._MINT_PER_PASS + 15
    with conn.cursor() as cur:
        for i in range(n):
            _resolved(cur, i)

    scrobbles.wake(names=())

    assert _passes_settle(consumer, 2) == 2        # 25 artists, then the 15 left
    assert consumer == [True, False]
    with conn.cursor() as cur:
        cur.execute("SELECT count(DISTINCT subject_key) FROM mbws_waiters WHERE subject = 'discography'")
        assert cur.fetchone() == (n,)


def test_the_answers_of_a_shelf_wake_the_matching_that_asked_for_them(node, consumer, monkeypatch):
    """An imported artist's shelf goes on in the scrobble canon when its
    answers come, round after round, with no other wake; what the import did
    not ask is the background steps'."""
    import background_enrichment
    import mb_answers
    from canon import scrobbles
    monkeypatch.chdir(BACKEND)
    import main
    conn, fake = node
    steps = []
    monkeypatch.setattr(background_enrichment, "wake_db_steps", steps.append)
    monkeypatch.setattr(mb_answers, "_wakers", {})
    mb_answers.on_ready("discography", main._wake_shelves)
    with conn.cursor() as cur:
        aid, gid, c = _resolved(cur, 0)
        # placed as soon as its own recording is answered; this one never is,
        # and keeps the artist the import's to the end
        _wait(cur, 100, "A Song MusicBrainz Does Not Have", artist="Heard Band 0")
        rec, rg, rel = mbid(), mbid(), mbid()
        s = Slice(cur)
        s.release(rel, "First Record", s.release_group(rg, "First Record", c), c, [("Other Song 0", 200000, rec)])
    his = credit(("Heard Band 0", gid))
    fake.artist(gid, "Heard Band 0")
    fake.release_group(rg, "First Record", his)
    fake.release(rel, "First Record", rg, his, [{"title": "Other Song 0", "length": 200000, "recording": rec}])

    scrobbles.wake(names=())
    _passes_settle(consumer, 1)
    for _ in range(6):
        drain()
        _passes_settle(consumer, 1)

    with conn.cursor() as cur:
        cur.execute("SELECT last_album_sync IS NOT NULL FROM artists WHERE id = %s", (aid,))
        assert cur.fetchone() == (True,)
        cur.execute("SELECT count(*) FROM listening_history")
        assert cur.fetchone() == (1,)
    assert steps == []
    main._wake_shelves([mbid()])
    assert steps == ["MusicBrainz answers"]


def test_a_failed_pass_leaves_its_scope_to_the_next(node, monkeypatch):
    """What a scan brought is tried against the waiting scrobbles though the
    pass it woke failed (a database restarted in the middle)."""
    from canon import scrobbles
    monkeypatch.setitem(scrobbles._scope, "full", False)
    monkeypatch.setitem(scrobbles._scope, "names", set())
    monkeypatch.setitem(scrobbles._scope, "artists", set())
    scopes = []

    def failing(scope):
        scopes.append(scope)
        if len(scopes) == 1:
            scrobbles._wake_event.set()     # the next wake, whatever it is for
            raise RuntimeError("the database went away")
        raise SystemExit

    monkeypatch.setattr(scrobbles, "run_pass", failing)
    scrobbles.wake()
    scrobbles.wake(names=["sade"], artist_ids=[SADE])
    with pytest.raises(SystemExit):
        scrobbles._consume()

    assert scopes == [{"full": True, "names": ["sade"], "artists": [SADE]}] * 2


def test_an_artist_whose_slice_is_not_here_is_not_taken_up_and_wakes_no_slice_cycle(node, scratch_dsn):
    """A resolved artist whose discography has no source here is canonized
    and never shelved: the MB slice stream asks for it at its own pace, and
    its arrival wakes the pass."""
    from canon import scrobbles
    conn, _fake = node
    with conn.cursor() as cur:
        _resolved(cur, 0, source=False)
    listener = _listening(scratch_dsn, "sautium_mb_pending")
    try:
        stats = scrobbles.mint_resolved(limit=1)
        assert not stats["statuses"] and not stats["drain"]
        assert _heard(listener) == set()
    finally:
        listener.close()


def _with_the_dump(cur) -> None:
    cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"x\"') "
                "ON CONFLICT DO NOTHING")


def _live_band(cur, fake, takes) -> tuple:
    """A resolved band whose one heard song has a recording for each length of
    `takes` (ms, None: MusicBrainz has none), in the order of their MBIDs:
    (its id, the recordings)."""
    from uuid_utils import artist_uuid
    name, gid, recs = "Road Band", mbid(), sorted(mbid() for _ in takes)
    s = Slice(cur)
    c = s.credit((s.artist(gid, name), name))
    fake.artist(gid, name)
    for i, (rec, ms) in enumerate(zip(recs, takes)):
        fake.recording(rec, "Jack Straw", ms, credit((name, gid)))
        s.release(mbid(), f"Night {i}", s.release_group(mbid(), f"Night {i}", c), c, [("Jack Straw", ms, rec)])
    aid = str(artist_uuid(name))
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (aid, name))
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'phantom')", (gid, aid))
    _wait(cur, 0, "Jack Straw", artist=name)
    cur.execute("UPDATE pending_scrobble_artists SET artist_id = %s", (aid,))
    return aid, recs


def _rounds(artist: str) -> int:
    """Rounds of asking and answering until the one waiting scrobble is a listen."""
    from canon import scrobbles
    for n in range(1, 40):
        if scrobbles.bind_catalogue([artist])["bound"]:
            return n
        drain()
    raise AssertionError("never placed")


def test_a_live_bands_song_asks_for_one_recording_not_for_each(node):
    conn, fake = node
    with conn.cursor() as cur:
        artist, recs = _live_band(cur, fake, [300000 + i for i in range(30)])
    assert _rounds(artist) == 2
    assert fake.asked == [("recording", recs[0])]


def test_the_recording_a_track_here_carries_is_asked_first(node):
    """The song is on an album here as the last of its thirty recordings: that
    one is asked, and the listen is on that track."""
    from mb_fakes import Library
    from uuid_utils import track_uuid
    conn, fake = node
    with conn.cursor() as cur:
        artist, recs = _live_band(cur, fake, [300000 + i for i in range(30)])
        here = str(track_uuid("Jack Straw (Live)", "Road Band"))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Jack Straw (Live)')", (here,))
        cur.execute("INSERT INTO track_artists (track_id, artist_id) VALUES (%s, %s)", (here, artist))
        cur.execute("INSERT INTO albums (id, title) VALUES (gen_random_uuid(), 'Night 29') RETURNING id")
        cur.execute("INSERT INTO album_tracks (album_id, track_id, position, recording_mbid, length_ms) "
                    "VALUES (%s, %s, 1, %s, 300029)", (cur.fetchone()[0], here, recs[-1]))
    assert _rounds(artist) == 2
    assert fake.asked == [("recording", recs[-1])]


@pytest.mark.parametrize("dump", [True, False])
@pytest.mark.parametrize("takes", [[None, None, 301000, 302000], [301000, None, None, None]])
def test_a_recording_without_a_length_never_holds_a_song_that_has_one(node, dump, takes):
    conn, fake = node
    with conn.cursor() as cur:
        if dump:
            _with_the_dump(cur)
        artist, _recs = _live_band(cur, fake, takes)
    assert _rounds(artist) == (1 if dump else 2)
    assert len(fake.asked) == (0 if dump else 1)
    with conn.cursor() as cur:
        cur.execute("SELECT duration_listened FROM listening_history")
        assert cur.fetchall() == [(301,)]


@pytest.mark.parametrize("dump", [True, False])
def test_a_song_musicbrainz_never_timed_waits(node, dump):
    from canon import scrobbles
    conn, fake = node
    with conn.cursor() as cur:
        if dump:
            _with_the_dump(cur)
        artist, _recs = _live_band(cur, fake, [None, None])
    for _ in range(4):
        stats = scrobbles.bind_catalogue([artist])
        drain()
    assert stats["bound"] == 0 and stats["not_minted"] == 1 and stats.get("waiting", 0) == 0


def _duo(cur, *, whole=None) -> None:
    """What the slice of Mary brings: her song with John, both artists'
    rows. `whole`: MusicBrainz registers the duo as one artist too."""
    s = Slice(cur)
    a, b = s.artist(MARY, "Mary Main"), s.artist(JOHN, "John Other")
    both = s.credit((a, "Mary Main"), (b, "John Other"))
    s.release(mbid(), "Together", s.release_group(mbid(), "Together", both), both, [("Tune", 200000, TUNE)])
    if whole:
        s.artist(DUO, whole)


MARY, JOHN, DUO, TUNE = mbid(), mbid(), mbid(), mbid()


def _musicbrainz_has_the_duo(fake) -> None:
    fake.artist(MARY, "Mary Main")
    fake.artist(JOHN, "John Other")
    fake.recording(TUNE, "Tune", 200000, credit(("Mary Main", MARY), ("John Other", JOHN)))


def _asked_for(cur, *names) -> None:
    for n in names:
        cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES (%s, 0)", (n,))


def _on(cur) -> list:
    cur.execute("SELECT t.id::text FROM listening_history h JOIN tracks t ON t.id = h.track_id")
    return [r[0] for r in cur.fetchall()]


def _slot(cur, title: str, artist: str) -> str:
    """The song here, on the track a file of that tag would be on."""
    from uuid_utils import track_uuid
    track = str(track_uuid(title, artist))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, title))
    cur.execute("INSERT INTO albums (id, title) VALUES (gen_random_uuid(), 'Together') RETURNING id")
    cur.execute("INSERT INTO album_tracks (album_id, track_id, position, length_ms) VALUES (%s, %s, 1, 200000)",
                (cur.fetchone()[0], track))
    return track


def _passes(monkeypatch, n: int = 4, full: bool = True) -> None:
    """Passes with MusicBrainz's answers between them, as its waker runs them;
    `full` off, as the end of a slice cycle asks for them."""
    import lastfm_history
    from canon import scrobbles
    monkeypatch.setattr(scrobbles, "_after_binding", lambda **kw: None)
    monkeypatch.setattr(lastfm_history, "resume_below_budget", lambda: None)
    for _ in range(n):
        scrobbles.run_pass({"full": full, "names": [], "artists": []})
        drain()


def test_a_joined_credit_is_read_by_what_the_slices_here_hold(node, monkeypatch):
    """Mary's slice alone, asked for as an artist heard is: it brings John's
    row, MusicBrainz confirms both, and the song is on the track a file tagged
    "Mary Main & John Other" would be on. No slice of a part is asked for."""
    from uuid_utils import track_uuid
    conn, fake = node
    _musicbrainz_has_the_duo(fake)
    with conn.cursor() as cur:
        _duo(cur)
        _asked_for(cur, "mary main & john other")
        _wait(cur, 0, "Tune", artist="Mary Main & John Other")

    _passes(monkeypatch)

    with conn.cursor() as cur:
        assert _on(cur) == [str(track_uuid("Tune", "Mary Main"))]


def test_a_joined_credit_is_not_cut_before_its_whole_name_was_asked_for(node, monkeypatch):
    """Nobody asked the pool for "Mary Main & John Other" yet, so nobody
    knows it is no band: the song here under Mary takes no listen."""
    conn, fake = node
    _musicbrainz_has_the_duo(fake)
    with conn.cursor() as cur:
        _duo(cur)
        tune = _slot(cur, "Tune", "Mary Main")
        _wait(cur, 0, "Tune", artist="Mary Main & John Other")

    _passes(monkeypatch)
    with conn.cursor() as cur:
        assert _on(cur) == []
        assert fake.asked == []
        _asked_for(cur, "mary main & john other")
    _passes(monkeypatch)
    with conn.cursor() as cur:
        assert _on(cur) == [tune]


@pytest.mark.parametrize("word", ["feat.", "ft.", "vs.", "pres.", "meets"])
def test_a_credit_joined_by_a_word_needs_no_slice(node, monkeypatch, word):
    """A file's tag is cut there by its words, and so is the credit."""
    conn, fake = node
    with conn.cursor() as cur:
        tune = _slot(cur, "Tune", "Mary Main")
        _wait(cur, 0, "Tune", artist=f"Mary Main {word} John Other")
    _passes(monkeypatch, 1)
    with conn.cursor() as cur:
        assert _on(cur) == [tune]
    assert fake.asked == []


def test_a_slice_that_lands_has_the_credits_naming_it_read_again(node, monkeypatch):
    """The song is here by a title MusicBrainz does not have, so only its
    credit places it, and the credit is readable once Mary's slice is here:
    MusicBrainz answered for both long ago, so no answer wakes it."""
    import mb_answers
    from desktop import mb_slice_client
    conn, fake = node
    _musicbrainz_has_the_duo(fake)
    for gid in (MARY, JOHN):
        mb_answers.store("artist", gid, fake.lookup("artist", gid))
    with conn.cursor() as cur:
        _asked_for(cur, "mary main & john other")
        tape = _slot(cur, "Home Tape", "Mary Main")
        _wait(cur, 0, "Home Tape", artist="Mary Main & John Other")
    _passes(monkeypatch)
    with conn.cursor() as cur:
        assert _on(cur) == []
        _duo(cur)
    mb_slice_client._wake_naming(conn, ["mary main"])
    _passes(monkeypatch, full=False)
    with conn.cursor() as cur:
        assert _on(cur) == [tape]


def test_a_part_whose_slice_comes_later_makes_its_credits_due_again(node, monkeypatch):
    """The credit was tried before either part's rows were here and was
    stamped; the slice of one of them, landing, has it read again."""
    from desktop import mb_slice_client
    from uuid_utils import track_uuid
    conn, fake = node
    _musicbrainz_has_the_duo(fake)
    with conn.cursor() as cur:
        _asked_for(cur, "mary main & john other")
        _wait(cur, 0, "Tune", artist="Mary Main & John Other")
        _wait(cur, 9, "Tune", artist="Rosemary Maine")
        _asked_for(cur, "rosemary maine")
    _passes(monkeypatch)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM pending_scrobble_artists WHERE checked_at >= touched_at")
        assert cur.fetchone() == (2,)
        _duo(cur)
    mb_slice_client._wake_naming(conn, ["mary main"])
    with conn.cursor() as cur:
        cur.execute("SELECT name_key FROM pending_scrobble_artists WHERE checked_at < touched_at")
        assert cur.fetchall() == [("mary main & john other",)]
    _passes(monkeypatch)
    with conn.cursor() as cur:
        assert _on(cur) == [str(track_uuid("Tune", "Mary Main"))]


def test_a_slice_that_lands_while_a_name_is_decided_is_not_lost(node, monkeypatch):
    from canon import scrobbles
    from desktop import mb_slice_client
    conn, _fake = node
    with conn.cursor() as cur:
        _asked_for(cur, "mary main & john other")
        _wait(cur, 0, "Tune", artist="Mary Main & John Other")
    real = scrobbles._candidates

    def meanwhile(name):
        found = real(name)
        mb_slice_client._wake_naming(conn, ["mary main"])
        return found
    monkeypatch.setattr(scrobbles, "_candidates", meanwhile)
    assert scrobbles.resolve_names()["not_in_mb"] == 1
    monkeypatch.undo()
    with conn.cursor() as cur:
        cur.execute("SELECT checked_at FROM pending_scrobble_artists")
        assert cur.fetchone() == (None,)


def test_an_act_musicbrainz_registers_whole_is_not_cut(node, monkeypatch):
    """Both parts are artists of MusicBrainz's, and so is the duo by its own
    name — as its answer says, not the slice alone."""
    from uuid_utils import artist_uuid
    conn, fake = node
    _musicbrainz_has_the_duo(fake)
    fake.artist(DUO, "Mary Main and John Other")
    with conn.cursor() as cur:
        _duo(cur, whole="Mary Main and John Other")
        _asked_for(cur, "mary main & john other")
        _wait(cur, 0, "Tune", artist="Mary Main & John Other")

    _passes(monkeypatch)

    with conn.cursor() as cur:
        assert _on(cur) == []
        cur.execute("SELECT count(*) FROM artists WHERE id = %s", (str(artist_uuid("Mary Main")),))
        assert cur.fetchone() == (0,)
        cur.execute("SELECT artist_id FROM pending_scrobble_artists")
        assert cur.fetchone() == (None,)


def test_an_answer_that_comes_while_the_catalogue_is_read_wakes_its_scrobble(node, consumer, monkeypatch):
    """The recording is answered — another question's answer carried it —
    after the pass looked and before it asks: the scrobble waits for no answer
    that is already here."""
    import mb_answers
    from canon import scrobbles
    conn, fake = node
    _musicbrainz_has_sade(fake)
    with conn.cursor() as cur:
        _wait(cur, 0, "Kiss of Life")
        _resolved_artist(cur)
        cur.execute("UPDATE artists SET last_album_sync = now() - interval '1 day'")
    real, stored = scrobbles._answered_recordings, []

    def meanwhile(recordings):
        out = real(recordings)
        if not stored:
            stored.append(mb_answers.store("recording", KISS, fake.lookup("recording", KISS)))
        return out
    monkeypatch.setattr(scrobbles, "_answered_recordings", meanwhile)
    monkeypatch.setattr(mb_answers, "_wakers", {})
    mb_answers.on_ready("scrobble_name", lambda keys: scrobbles.wake(names=keys))
    scrobbles.wake(names=())
    ran = _passes_settle(consumer, 1)
    drain()
    _passes_settle(consumer, ran + 1)
    with conn.cursor() as cur:
        assert len(_on(cur)) == 1


def test_an_answer_that_comes_while_a_name_is_decided_wakes_it(node, consumer, monkeypatch):
    import mb_answers
    from canon import scrobbles
    conn, fake = node
    _musicbrainz_has_sade(fake)
    mb_answers.store("artist", SADE, fake.lookup("artist", SADE))
    with conn.cursor() as cur:
        _wait(cur, 0, "Kiss of Life")
    real, stored = mb_answers.answer, []

    def meanwhile(kind, gid):
        out = real(kind, gid)
        if kind == "recording" and not stored:
            stored.append(mb_answers.store("recording", KISS, fake.lookup("recording", KISS)))
        return out
    monkeypatch.setattr(mb_answers, "answer", meanwhile)
    monkeypatch.setattr(mb_answers, "_wakers", {})
    mb_answers.on_ready("scrobble_name", lambda keys: scrobbles.wake(names=keys))
    scrobbles.wake(names=())
    ran = _passes_settle(consumer, 1)
    drain()
    _passes_settle(consumer, ran + 1)
    with conn.cursor() as cur:
        cur.execute("SELECT mbid::text FROM artist_mbids")
        assert cur.fetchall() == [(SADE,)]


@pytest.mark.parametrize("writer", ["the slice client", "the resolver"])
def test_the_names_rows_are_taken_in_their_order_by_every_writer(node, scratch_dsn, writer):
    """The slice client and the resolver write many names at once on two
    connections. Each takes them in the names' order: one that waits for the
    first holds no later one, whatever order the rows lie in."""
    import threading
    import time
    import psycopg2
    from canon import scrobbles
    from desktop import mb_slice_client
    conn, _fake = node
    with conn.cursor() as cur:
        for key in ("mary c", "mary b", "mary a"):
            cur.execute("INSERT INTO pending_scrobble_artists (name_key, touched_at) VALUES (%s, %s)",
                        (key, T0))

    def write():
        if writer == "the resolver":
            scrobbles.resolve_names(names={k: T0 for k in ("mary c", "mary b", "mary a")})
            return
        other = psycopg2.connect(scratch_dsn)
        try:
            mb_slice_client._wake_naming(other, ["mary"])
            other.commit()
        finally:
            other.close()

    holder = psycopg2.connect(scratch_dsn)
    thread = threading.Thread(target=write)
    try:
        with holder.cursor() as cur, conn.cursor() as seen:
            cur.execute("SELECT 1 FROM pending_scrobble_artists WHERE name_key = 'mary a' FOR UPDATE")
            thread.start()
            until = time.monotonic() + 10
            blocked = False
            while not blocked and time.monotonic() < until:
                seen.execute("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE "
                             "datname = current_database() AND wait_event_type = 'Lock')")
                blocked = seen.fetchone()[0]
                time.sleep(0.02)
            assert blocked
            seen.execute("SELECT name_key FROM pending_scrobble_artists WHERE name_key > 'mary a' "
                         "ORDER BY 1 FOR UPDATE NOWAIT")
            assert [r[0] for r in seen.fetchall()] == ["mary b", "mary c"]
            # what the holder wrote is no obstacle: the waiting one goes on
            cur.execute("UPDATE pending_scrobble_artists SET checked_at = %s WHERE name_key = 'mary a'",
                        (T0,))
            holder.commit()
        thread.join(10)
        assert not thread.is_alive()
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pending_scrobble_artists WHERE name_key LIKE 'mary%%' AND "
                        + ("checked_at > %s" if writer == "the resolver" else "touched_at > %s"), (T0,))
            assert cur.fetchone() == (3,)
    finally:
        holder.close()
        thread.join(10)


def _pointed(cur, minutes, title, song, source) -> None:
    """A waiting listen of `title` whose service hung an MBID of `song` on it:
    Last.fm a track's, ListenBrainz a recording's."""
    _wait(cur, minutes, title)
    hint, gid = {"lastfm": ("track_mbid", "t.gid"), "listenbrainz": ("recording_mbid", "r.gid")}[source]
    cur.execute(f"""UPDATE pending_scrobbles p SET source = %s, {hint} = {gid}
                      FROM mb_recording r JOIN mb_track t ON t.recording = r.id
                     WHERE r.name = %s AND p.title = %s""", (source, song, title))
    assert cur.rowcount == 1


def _placed(conn, artist, dump) -> tuple:
    """(the titles of the tracks the listens are on, the titles that wait)
    once everything MusicBrainz was asked is answered."""
    from canon import scrobbles
    for _ in range(4):
        scrobbles.bind_catalogue([artist])
        if dump or not drain():
            break
    with conn.cursor() as cur:
        cur.execute("SELECT lower(t.title) FROM listening_history h JOIN tracks t ON t.id = h.track_id ORDER BY h.started_at")
        placed = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT title FROM pending_scrobbles ORDER BY played_at")
        return placed, [r[0] for r in cur.fetchall()]


@pytest.mark.parametrize("dump", [True, False])
@pytest.mark.parametrize("source", ["lastfm", "listenbrainz"])
def test_an_mbid_never_puts_a_listen_on_another_song(node, dump, source):
    """A song's MBID on a listen of another: the listen goes where its title
    says, and waits where the artist's catalogue has no such title — also
    where the title is another take or another part of the MBID's."""
    conn, fake = node
    _musicbrainz_has_sade(fake)
    with conn.cursor() as cur:
        if dump:
            _with_the_dump(cur)
        _pointed(cur, 0, "Smooth Operator", "Kiss of Life", source)
        _pointed(cur, 10, "Is It a Crime", "Kiss of Life", source)
        _pointed(cur, 20, "Kiss of Life (Live)", "Kiss of Life", source)
        _pointed(cur, 30, "Kiss of Life, Part 2", "Kiss of Life", source)
        artist = _resolved_artist(cur)

    assert _placed(conn, artist, dump) == (
        ["smooth operator"], ["Is It a Crime", "Kiss of Life (Live)", "Kiss of Life, Part 2"])


@pytest.mark.parametrize("dump", [True, False])
@pytest.mark.parametrize("source", ["lastfm", "listenbrainz"])
@pytest.mark.parametrize("heard", ["Kis Of Life", "A Kiss of Life", "Kiss of Life (From the Motion Picture \"Somewhere\")",
                                   "Поцелуй жизни"])
def test_an_mbid_places_its_song_heard_under_a_title_of_its_own(node, dump, source, heard):
    """The song the MBID names, under a title the canon's forms do not know: a
    slip, a word more, a store's note, another script. Without the MBID no
    such title is placed."""
    conn, fake = node
    _musicbrainz_has_sade(fake)
    with conn.cursor() as cur:
        if dump:
            _with_the_dump(cur)
        _pointed(cur, 0, heard, "Kiss of Life", source)
        _wait(cur, 10, heard)
        artist = _resolved_artist(cur)

    assert _placed(conn, artist, dump) == (["kiss of life"], [heard])
