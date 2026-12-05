"""A phantom slot is named as its recording is (CANON-SYNC-1C, L-c).

An owned file bound to a recording takes the recording's name where it says
what the tag says, folded (M4, bound_title). The mint now does the same with
the print it takes (minted_title), so a phantom slot and the owned file of
one recording key alike, and two nodes whose picks print one recording apart
by an accent mint one slot. The slots minted before are put on that track
once (`phantom_slot_names_v1`), from names the node holds — nothing asked —
keyed whole by the mint's own rule (discography.slot_keys, B-267 (c)) off the
release they were minted from.

On a real PostgreSQL — the module's scratch database, the pool and the
SQLAlchemy sessions pointed at it (test_tracklist_source's fixtures).
"""

import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

from canon.occurrence import minted_title  # noqa: E402
from tests.test_tracklist_source import cur, library  # noqa: E402,F401
from uuid_utils import track_uuid  # noqa: E402

ARTIST = "Camila Cabello"


@pytest.mark.parametrize("printed, recording, minted", [
    ("Senorita", "Señorita", "Señorita"),
    ("SENORITA", "Señorita", "Señorita"),
    ("Out in the Fields (2002 remaster)", "Out in the Fields", "Out in the Fields"),
    ("Havana (Live)", "Havana", "Havana (Live)"),
    ("Havana", "Havana (feat. Young Thug)", "Havana"),
    ("Havana", None, "Havana"),
])
def test_the_mint_takes_the_recordings_name_where_it_says_what_the_print_says(printed, recording, minted):
    assert minted_title(printed, recording) == minted


def test_the_mint_keys_a_slot_by_its_recordings_name(cur, library, monkeypatch):
    import discography
    import mb_answers
    artist, album, group = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, ARTIST))
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'Romance', %s)", (album, group))
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (album, artist))
    release = {"release_mbid": str(uuid.uuid4()), "tracks": [
        {"title": t, "recording_name": r, "disc": 1, "position": n, "recording_mbid": str(uuid.uuid4()),
         "length_ms": 190000 + n, "credit": ARTIST, "credit_names": [{"name": ARTIST, "gid": None}]}
        for n, (t, r) in enumerate([("Senorita", "Señorita"), ("Havana (Live)", "Havana")], 1)]}
    monkeypatch.setattr(mb_answers, "required", lambda: False)
    monkeypatch.setattr(discography.mb, "fetch_release_tracklists", lambda rg: [release])
    assert discography._persist_phantom_tracklist(album, artist, ARTIST, group) == 2
    cur.execute("SELECT at.position, at.track_id::text AS t, tr.title FROM album_tracks at "
                "JOIN tracks tr ON tr.id = at.track_id WHERE at.album_id = %s ORDER BY 1", (album,))
    assert [(r["t"], r["title"]) for r in cur.fetchall()] == [
        (str(track_uuid("Señorita", ARTIST)), "Señorita"),
        (str(track_uuid("Havana (Live)", ARTIST)), "Havana (Live)")]


# The releases held as a dump node's catalogue would give them, by group
# (mb_local's tracklist shape); a test on such a node reads them through
# `_dump_node`.
HELD: dict = {}


@pytest.fixture(autouse=True)
def _no_release_held():
    HELD.clear()


def _dump_node(monkeypatch):
    import discography
    import mb_answers
    monkeypatch.setattr(mb_answers, "required", lambda: False)
    monkeypatch.setattr(discography.mb, "fetch_release_tracklists", lambda rg: HELD.get(rg, []))


def _hold(cur, album, artist, name, slots, held=True):
    """The album's group, its artist, and the release its slots were minted
    from as the node holds it — MusicBrainz's answer (mbws_*) and the dump's
    tracklist — printed as `slots` [(title, recording)] say."""
    group = str(uuid.uuid4())
    cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (group, album))
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (album, artist))
    if not held:
        return
    rel, gid = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO mbws_releases (mbid, title, release_group) VALUES (%s, 'Romance', %s)", (rel, group))
    tracks = []
    for n, (title, rec) in enumerate(slots, 1):
        mbid = str(uuid.uuid4())
        cur.execute("INSERT INTO mbws_tracks (release, disc, position, mbid, title, length_ms, recording) "
                    "VALUES (%s, 1, %s, %s, %s, 190000, %s)", (rel, n, mbid, title, rec))
        cur.execute("INSERT INTO mbws_credits (owner_kind, owner, position, artist, artist_name, credited_as) "
                    "VALUES ('track', %s, 0, %s, %s, %s)", (mbid, gid, name, name))
        cur.execute("SELECT title FROM mbws_recordings WHERE mbid = %s "
                    "UNION ALL SELECT name FROM mb_recording WHERE gid = %s", (rec, rec))
        r = cur.fetchone()
        tracks.append({"title": title, "recording_name": r and r["title"], "disc": 1, "position": n,
                       "recording_mbid": rec, "length_ms": 190000, "credit": name,
                       "credit_names": [{"name": name, "gid": gid}]})
    HELD[group] = [{"release_mbid": rel, "tracks": tracks}]


def _phantom(cur, artist, slots, held=True, name=ARTIST):
    """A phantom album (no copy) and its slots [(title, recording or None)],
    minted from a release the node holds (unless `held` is false)."""
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Romance')", (album,))
    out, places = [], {}
    for n, (title, rec) in enumerate(slots, 1):
        places[title] = places.get(title, 0) + 1
        tid = str(track_uuid(title, name, places[title]))
        cur.execute("INSERT INTO tracks (id, title, occurrence) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                    (tid, title, places[title]))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary') "
                    "ON CONFLICT DO NOTHING", (tid, artist))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, recording_mbid) "
                    "VALUES (%s, %s, 1, %s, %s)", (album, tid, n, rec))
        out.append(tid)
    _hold(cur, album, artist, name, slots, held)
    return album, out


def _named(cur, name):
    rec = str(uuid.uuid4())
    cur.execute("INSERT INTO mbws_recordings (mbid, title) VALUES (%s, %s)", (rec, name))
    return rec


def _slot(cur, album, position):
    cur.execute("SELECT at.track_id::text AS t, tr.title FROM album_tracks at JOIN tracks tr "
                "ON tr.id = at.track_id WHERE at.album_id = %s AND at.position = %s", (album, position))
    r = cur.fetchone()
    return r["t"], r["title"]


def _restate():
    import db_migrate
    return db_migrate._restate_slot_names()


def test_the_slots_minted_before_move_to_their_recordings_name_once(cur, library, monkeypatch):
    """On a node fed by slices, from the names MusicBrainz's answers carried:
    a track only the moving slot holds is renamed with what it carries (a
    listen); a name the node does not hold moves nothing and asks nothing."""
    import mb_answers
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, ARTIST))
    senorita, unheard = _named(cur, "Señorita"), str(uuid.uuid4())
    album, (old, kept) = _phantom(cur, artist, [("Senorita", senorita), ("Havana", unheard)])
    cur.execute("INSERT INTO listening_history (track_id, started_at, completed, source) "
                "VALUES (%s, now(), true, 'sautium')", (old,))
    assert _restate()["renamed"] == 1
    new = str(track_uuid("Señorita", ARTIST))
    assert _slot(cur, album, 1) == (new, "Señorita")
    assert _slot(cur, album, 2) == (kept, "Havana")
    cur.execute("SELECT track_id::text AS t FROM listening_history WHERE track_id IN (%s, %s)", (old, new))
    assert [r["t"] for r in cur.fetchall()] == [new]
    cur.execute("SELECT count(*) AS n FROM mbws_queue")
    assert cur.fetchone()["n"] == 0
    assert _restate()["slots"] == 0


def test_a_track_something_else_holds_stays_and_the_slot_is_re_pointed(cur, library, monkeypatch):
    """The old track is another album's slot too (a recording whose name
    the node does not hold): it stays there, and the moving slot goes to a
    track of its own, its credits along."""
    import mb_answers
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, ARTIST))
    named = _named(cur, "Señorita")
    a, (old,) = _phantom(cur, artist, [("Senorita", named)])
    b, _ = _phantom(cur, artist, [("Senorita", str(uuid.uuid4()))])
    st = _restate()
    assert (st["renamed"], st["merged"], st["repointed"]) == (0, 0, 1)
    new = str(track_uuid("Señorita", ARTIST))
    assert _slot(cur, a, 1) == (new, "Señorita")
    assert _slot(cur, b, 1) == (old, "Senorita")
    cur.execute("SELECT artist_id::text AS a FROM track_artists WHERE track_id = %s AND role = 'primary'",
                (new,))
    assert [r["a"] for r in cur.fetchall()] == [artist]


def test_on_a_node_with_the_dump_the_names_are_its_catalogues(cur, library, monkeypatch):
    """A phantom spelt as the recording is named already, and one spelt
    otherwise: the second merges into the first's track."""
    _dump_node(monkeypatch)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, ARTIST))
    rec = str(uuid.uuid4())
    cur.execute("INSERT INTO mb_recording (id, gid, name) VALUES ((SELECT coalesce(max(id), 0) + 1 "
                "FROM mb_recording), %s, 'Señorita')", (rec,))
    a, (new,) = _phantom(cur, artist, [("Señorita", rec)])
    b, (old,) = _phantom(cur, artist, [("Senorita", rec)])
    st = _restate()
    assert (st["slots"], st["renamed"], st["merged"]) == (1, 0, 1)
    assert new == str(track_uuid("Señorita", ARTIST))
    assert _slot(cur, a, 1) == _slot(cur, b, 1) == (new, "Señorita")
    cur.execute("SELECT 1 FROM tracks WHERE id = %s", (old,))
    assert cur.fetchone() is None


def test_an_album_whose_release_the_node_no_longer_holds_stays_as_it_is(cur, library, monkeypatch):
    import mb_answers
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, ARTIST))
    album, (old,) = _phantom(cur, artist, [("Senorita", _named(cur, "Señorita"))], held=False)
    st = _restate()
    assert (st["slots"], st["albums_unheld"]) == (0, 1)
    assert _slot(cur, album, 1) == (old, "Senorita")


def test_the_step_keys_a_track_of_two_primaries_by_its_credits_head(cur, library, monkeypatch):
    """A merge left the slot's track with a second primary whose id sorts
    first: the step keys the slot as the mint does, by the credit's head
    (B-267 (c))."""
    import mb_answers
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    artist, other = str(uuid.uuid4()), "00000000-0000-4000-8000-%012d" % 1
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s), (%s, 'Young Thug') ON CONFLICT DO NOTHING",
                (artist, ARTIST, other))
    album, (old,) = _phantom(cur, artist, [("Senorita", _named(cur, "Señorita"))])
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (old, other))
    _restate()
    assert _slot(cur, album, 1) == (str(track_uuid("Señorita", ARTIST)), "Señorita")


def test_the_step_counts_places_by_the_minted_title(cur, library, monkeypatch):
    """"Senorita" (a recording named "Señorita") then "Señorita" (one named
    so already, its track the first of that title): the mint keys them the
    first and the second "Señorita", and so does the step (B-267 (c))."""
    import mb_answers
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, ARTIST))
    album, _ = _phantom(cur, artist, [("Senorita", _named(cur, "Señorita")),
                                      ("Señorita", _named(cur, "Señorita"))])
    _restate()
    assert _slot(cur, album, 1) == (str(track_uuid("Señorita", ARTIST)), "Señorita")
    assert _slot(cur, album, 2) == (str(track_uuid("Señorita", ARTIST, 2)), "Señorita")
    assert _restate()["slots"] == 0


def _listen(cur, track):
    cur.execute("INSERT INTO listening_history (track_id, started_at, completed, source) "
                "VALUES (%s, now(), true, 'sautium') RETURNING id", (track,))
    return cur.fetchone()["id"]


def _listened_on(cur, listen):
    cur.execute("SELECT track_id::text AS t FROM listening_history WHERE id = %s", (listen,))
    return cur.fetchone()["t"]


def _name_reading(first: str, then: str) -> str:
    """An artist name under which the track `first` keys sorts before `then`'s."""
    for n in range(200):
        name = f"Camila Cabello {n}"
        if str(track_uuid(first, name)) < str(track_uuid(then, name)):
            return name
    raise AssertionError("no such name in 200")


@pytest.mark.parametrize("first, then", [("Senorita", "Señorita"), ("Señorita", "Senorita")])
def test_a_track_whose_slot_moves_on_is_never_merged_into_before_it_has(cur, library, monkeypatch, first, then):
    """"Senorita" goes to the first "Señorita", whose own slot goes to the
    second: in either order of their ids, each slot's listens stay with its
    recording (red before for one of the two orders)."""
    import mb_answers
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    name = _name_reading(first, then)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, name))
    album, (one, two) = _phantom(cur, artist, [("Senorita", _named(cur, "Señorita")),
                                               ("Señorita", _named(cur, "Señorita"))], name=name)
    heard_one, heard_two = _listen(cur, one), _listen(cur, two)
    _restate()
    first_key, second_key = str(track_uuid("Señorita", name)), str(track_uuid("Señorita", name, 2))
    assert (_slot(cur, album, 1)[0], _slot(cur, album, 2)[0]) == (first_key, second_key)
    assert (_listened_on(cur, heard_one), _listened_on(cur, heard_two)) == (first_key, second_key)


def test_of_several_pressings_the_step_keys_off_the_one_minted_from(cur, library, monkeypatch):
    """Two releases of the group hold the same recordings at the same places;
    the one with the lower id prints the titles translated. The slots were
    minted from the other: the step keys off it (B-267 (c), round 1)."""
    _dump_node(monkeypatch)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, ARTIST))
    rec = str(uuid.uuid4())
    cur.execute("INSERT INTO mb_recording (id, gid, name) VALUES ((SELECT coalesce(max(id), 0) + 1 "
                "FROM mb_recording), %s, 'Señorita')", (rec,))
    other = str(uuid.uuid4())
    album, (_, kept) = _phantom(cur, artist, [("Senorita", rec), ("Havana", other)])
    cur.execute("SELECT musicbrainz_id::text AS g FROM albums WHERE id = %s", (album,))
    group = cur.fetchone()["g"]
    minted = HELD[group][0]
    translated = {"release_mbid": str(uuid.uuid4()), "tracks": [
        dict(t, title=title) for t, title in zip(minted["tracks"], ("セニョリータ", "ハバナ"))]}
    HELD[group] = [translated, minted]
    _restate()
    assert _slot(cur, album, 1) == (str(track_uuid("Señorita", ARTIST)), "Señorita")
    assert _slot(cur, album, 2) == (kept, "Havana")


def _artist_reading_first(accented_first: bool) -> str:
    """An artist name under which the step (ordered by track id) reads the
    "Aïda" track before the "Aida" one, or after it."""
    for n in range(200):
        name = f"Miles Davis {n}"
        if (str(track_uuid("Aïda", name)) < str(track_uuid("Aida", name))) == accented_first:
            return name
    raise AssertionError("no such name in 200")


@pytest.mark.parametrize("accented_first", [True, False])
def test_two_recordings_whose_spellings_swap_end_on_their_names_in_one_run(cur, library, monkeypatch,
                                                                           accented_first):
    """"Aida" holds a slot of the recording MusicBrainz names "Aïda" and one
    of the recording it names "Aida"; "Aïda" holds a slot of the latter.
    Each old track is the other's new one: whichever the step reads first,
    every slot ends on its recording's name, and a second run finds none
    (the master's copy had six such slots)."""
    import mb_answers
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    name = _artist_reading_first(accented_first)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, name))
    accented, plain = _named(cur, "Aïda"), _named(cur, "Aida")
    aida, aida_accent = str(track_uuid("Aida", name)), str(track_uuid("Aïda", name))
    one = _one_slot(cur, artist, name, "Aida", accented)
    two = _one_slot(cur, artist, name, "Aida", plain)
    three = _one_slot(cur, artist, name, "Aïda", plain)
    heard = _listen(cur, aida_accent)                   # the "Aida" recording's, through slot three
    _restate()
    assert _slot(cur, one, 1) == (aida_accent, "Aïda")
    assert _slot(cur, two, 1) == (aida, "Aida")
    assert _slot(cur, three, 1) == (aida, "Aida")
    assert _listened_on(cur, heard) == aida
    assert _restate()["slots"] == 0


def _one_slot(cur, artist, name, title, rec):
    """A phantom album of one slot, keyed under the artist's name."""
    album = str(uuid.uuid4())
    tid = str(track_uuid(title, name))
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Sorcerer')", (album,))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s) ON CONFLICT DO NOTHING", (tid, title))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary') "
                "ON CONFLICT DO NOTHING", (tid, artist))
    cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, recording_mbid) "
                "VALUES (%s, %s, 1, 1, %s)", (album, tid, rec))
    _hold(cur, album, artist, name, [(title, rec)])
    return album


def test_on_a_node_fed_by_slices_the_mint_takes_the_name_its_release_answer_carried(cur, library):
    """mb_answers.release gives each track the name the release answer
    filed for its recording (mbws_recordings), and the mint's reader of the
    answer carries it: no recording is asked."""
    import discography
    import mb_answers
    from db_pool import db_execute
    rel, rec, group = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    db_execute("INSERT INTO mbws_releases (mbid, title, release_group) VALUES (%(r)s, 'Romance', %(g)s)",
               {"r": rel, "g": group})
    db_execute("INSERT INTO mbws_recordings (mbid, title, length_ms) VALUES (%(c)s, 'Señorita', 191000)",
               {"c": rec})
    db_execute("INSERT INTO mbws_tracks (release, disc, position, title, length_ms, recording) "
               "VALUES (%(r)s, 1, 1, 'Senorita', 191000, %(c)s)", {"r": rel, "c": rec})
    track = discography._answer_track(mb_answers.release(rel)["tracks"][0])
    assert (track["title"], track["recording_name"]) == ("Senorita", "Señorita")



def test_a_ring_of_tracks_something_else_holds_ends(cur, library, monkeypatch):
    """"Aida" and "Aïda" each hold a slot that moves to the other and one
    that stays; a third track, "Aída", its slot alone, keys onto "Aida". The
    step ends with every slot on its recording's name (round 2: the third
    track stepped aside under fresh ids for ever)."""
    import mb_answers
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    name = "Miles Davis"
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, name))
    accented, plain = _named(cur, "Aïda"), _named(cur, "Aida")
    moving_one = _one_slot(cur, artist, name, "Aida", accented)
    _one_slot(cur, artist, name, "Aida", plain)
    moving_two = _one_slot(cur, artist, name, "Aïda", plain)
    _one_slot(cur, artist, name, "Aïda", accented)
    third = _one_slot(cur, artist, name, "Aída", plain)
    st = _restate()
    assert st["slots"] == 3
    assert _slot(cur, moving_one, 1) == (str(track_uuid("Aïda", name)), "Aïda")
    assert _slot(cur, moving_two, 1) == _slot(cur, third, 1) == (str(track_uuid("Aida", name)), "Aida")
    assert _restate()["slots"] == 0


def test_of_two_pressings_the_slots_bear_neither_name_of_the_one_minted_from_is_taken(cur, library, monkeypatch):
    """Every slot is re-titled, so no pressing's keys of today are borne; the
    keys the print alone gave are: the one minted from wins over a
    translated pressing listed first."""
    _dump_node(monkeypatch)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, ARTIST))
    rec = str(uuid.uuid4())
    cur.execute("INSERT INTO mb_recording (id, gid, name) VALUES ((SELECT coalesce(max(id), 0) + 1 "
                "FROM mb_recording), %s, 'Señorita')", (rec,))
    album, _ = _phantom(cur, artist, [("Senorita", rec)])
    cur.execute("SELECT musicbrainz_id::text AS g FROM albums WHERE id = %s", (album,))
    group = cur.fetchone()["g"]
    minted = HELD[group][0]
    HELD[group] = [{"release_mbid": str(uuid.uuid4()),
                    "tracks": [dict(minted["tracks"][0], title="セニョリータ")]}, minted]
    _restate()
    assert _slot(cur, album, 1) == (str(track_uuid("Señorita", ARTIST)), "Señorita")


def test_a_merge_leaves_the_keys_head_the_one_primary(cur, library, monkeypatch):
    import mb_answers
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    artist, other = str(uuid.uuid4()), "00000000-0000-4000-8000-%012d" % 2
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s), (%s, 'Young Thug') ON CONFLICT DO NOTHING",
                (artist, ARTIST, other))
    named = _named(cur, "Señorita")
    _phantom(cur, artist, [("Señorita", named)])                       # the target, held elsewhere
    album, (old,) = _phantom(cur, artist, [("Senorita", named)])
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (old, other))
    assert _restate()["merged"] == 1
    target = str(track_uuid("Señorita", ARTIST))
    assert _slot(cur, album, 1) == (target, "Señorita")
    cur.execute("SELECT artist_id::text AS a FROM track_artists WHERE track_id = %s AND role = 'primary'",
                (target,))
    assert [r["a"] for r in cur.fetchall()] == [artist]


def test_a_slot_no_held_name_re_titles_keeps_its_track(cur, library, monkeypatch):
    """The album's "Havana" sits on a track another rule keyed (an author's
    of another credit): no name re-titles it, so the step leaves it."""
    import mb_answers
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, ARTIST))
    album, (_, havana) = _phantom(cur, artist, [("Senorita", _named(cur, "Señorita")),
                                                ("Havana", str(uuid.uuid4()))])
    elsewhere = str(track_uuid("Havana", "Camila Cabello & Young Thug"))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Havana')", (elsewhere,))
    cur.execute("UPDATE album_tracks SET track_id = %s WHERE album_id = %s AND position = 2", (elsewhere, album))
    _restate()
    assert _slot(cur, album, 1) == (str(track_uuid("Señorita", ARTIST)), "Señorita")
    assert _slot(cur, album, 2) == (elsewhere, "Havana")


def test_a_slot_minted_before_its_recording_was_merged_finds_its_release(cur, library, monkeypatch):
    """The album's "Havana" holds an MBID MusicBrainz has since merged into
    the recording the dump's tracklist names: through the dump's redirect
    the release is still the album's, and the step keys its re-titled
    "Senorita" (round 3; unheld before)."""
    _dump_node(monkeypatch)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, ARTIST))
    senorita, havana, merged = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    for gid, name in ((senorita, "Señorita"), (havana, "Havana")):
        cur.execute("INSERT INTO mb_recording (id, gid, name) VALUES ((SELECT coalesce(max(id), 0) + 1 "
                    "FROM mb_recording), %s, %s)", (gid, name))
    cur.execute("INSERT INTO mb_recording_gid_redirect (gid, new_id) "
                "SELECT %s, id FROM mb_recording WHERE gid = %s", (merged, havana))
    album, (_, kept) = _phantom(cur, artist, [("Senorita", senorita), ("Havana", havana)])
    cur.execute("UPDATE album_tracks SET recording_mbid = %s WHERE album_id = %s AND position = 2",
                (merged, album))
    st = _restate()
    assert (st["slots"], st["albums_unheld"]) == (1, 0)
    assert _slot(cur, album, 1) == (str(track_uuid("Señorita", ARTIST)), "Señorita")
    assert _slot(cur, album, 2) == (kept, "Havana")


def test_a_place_musicbrainz_gave_another_recording_since_the_mint_stays_and_the_others_move(
        cur, library, monkeypatch):
    """The held release now holds another recording at the album's third
    place (MusicBrainz edited it since the mint): the release is still the
    album's, the re-titled slots move, the third keeps its track; one whose
    places mostly changed is not the album's."""
    import mb_answers
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, ARTIST))
    album, (_, _, third) = _phantom(cur, artist, [("Senorita", _named(cur, "Señorita")),
                                                  ("Havana", str(uuid.uuid4())),
                                                  ("Senorita (Live)", _named(cur, "Señorita (Live)"))])
    cur.execute("UPDATE mbws_tracks SET recording = %s WHERE position = 3 AND release IN ("
                "SELECT mbid FROM mbws_releases WHERE release_group = (SELECT musicbrainz_id FROM albums "
                "WHERE id = %s))", (str(uuid.uuid4()), album))
    elsewhere, _ = _phantom(cur, artist, [("Senorita", _named(cur, "Señorita")), ("Havana", str(uuid.uuid4()))])
    cur.execute("UPDATE mbws_tracks SET recording = gen_random_uuid() WHERE release IN ("
                "SELECT mbid FROM mbws_releases WHERE release_group = (SELECT musicbrainz_id FROM albums "
                "WHERE id = %s))", (elsewhere,))
    st = _restate()
    assert st["albums_unheld"] == 1
    assert _slot(cur, album, 1) == (str(track_uuid("Señorita", ARTIST)), "Señorita")
    assert _slot(cur, album, 3) == (third, "Senorita (Live)")
