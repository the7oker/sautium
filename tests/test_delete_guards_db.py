"""What a sweep of artists, albums or tracks asks before it removes a row
(OWNER-DATA-1, E3).

The phantom canon's discard, on a node with the MusicBrainz dump, asked four
tables and not `album_artists`: the selector of an owned compilation, who
performs on none of its tracks and was somebody's "similar artist", was
deleted, his album credit cascaded with him, and the album stood under
nobody — no artist page held it, and no scan brought him back. The schema is
the list of what a delete takes along, so the guards are held to it here: a
table that comes to reference one of the three is asked by its guard, or said
here to go with the row and why. And a merge of two rows, which deletes the one
(CANON-LOWS-1: a duo lost a member with a member's old spelling), carries along
what refers to it, or it is said here why that stays behind (FOLLOWS).

On a real PostgreSQL — a scratch database built from the migrations — and,
for the canon's pass, real FLAC files scanned into it."""

import ast
import inspect
import re
import sys
from fnmatch import fnmatch
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")

from tests.test_library_reread_db import _clean, _flac, _scan, cur, library, old_node, template  # noqa: E402,F401
import db_migrate  # noqa: E402
import discography  # noqa: E402
import scanner  # noqa: E402
import sql_queries  # noqa: E402
from canon import identity, migrations  # noqa: E402

SELECTOR, ALBUM = "Selector Zed", "Night Bar"


def _album_artists(cur) -> dict:
    cur.execute("""SELECT al.title, array_agg(ar.name ORDER BY ar.name) FILTER (WHERE ar.name IS NOT NULL) AS names
                     FROM albums al LEFT JOIN album_artists aa ON aa.album_id = al.id
                     LEFT JOIN artists ar ON ar.id = aa.artist_id GROUP BY al.id, al.title""")
    return dict(cur.fetchall())


@pytest.fixture
def compilation(cur, library, template):  # noqa: F811
    """An owned mix by two performers under a selector who performs nothing,
    and who is one performer's similar artist."""
    _clean(cur)
    for table in ("albums", "tracks"):
        cur.execute(f"DELETE FROM {table}")
    for n, who in ((1, "Aurora"), (2, "Borealis")):
        _flac(template, library / "Mixes" / ALBUM / f"0{n}.flac", f"T{n}", who, ALBUM,
              albumartist=SELECTOR, track=n)
    _scan()
    cur.execute("""INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source)
                   SELECT a.id, z.id, 0.5, 'lastfm' FROM artists a, artists z
                    WHERE a.name = 'Aurora' AND z.name = %s""", (SELECTOR,))
    assert _album_artists(cur) == {ALBUM: [SELECTOR]}
    return cur


def _phantom_canon(monkeypatch) -> dict:
    import mb_backend
    from canon import confirm, phantom
    monkeypatch.setattr(mb_backend, "LOCAL_DUMP", True)
    monkeypatch.setattr(confirm, "required", lambda: False)      # a node with the MusicBrainz dump
    return phantom.canonize_phantom_similars()


def test_the_phantom_canon_leaves_an_owned_compilation_its_artist(compilation, monkeypatch):
    cur = compilation  # noqa: F811
    cur.execute("INSERT INTO artists (id, name) VALUES (gen_random_uuid(), 'Bare Stub') RETURNING id")
    cur.execute("""INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source)
                   SELECT id, %s, 0.4, 'lastfm' FROM artists WHERE name = 'Aurora'""", (cur.fetchone()[0],))
    out = _phantom_canon(monkeypatch)
    assert (out["phantoms"], out["not_in_mb"], out["discarded"]) == (2, 2, 1)
    assert _album_artists(cur) == {ALBUM: [SELECTOR]}
    cur.execute("SELECT name FROM artists WHERE name IN (%s, 'Bare Stub')", (SELECTOR,))
    assert [r[0] for r in cur.fetchall()] == [SELECTOR]


def test_the_phantom_canon_leaves_a_stub_whose_photo_the_owner_set(compilation, monkeypatch):
    cur = compilation  # noqa: F811
    for name in ("Pictured", "Refused", "Bare Stub"):
        cur.execute("INSERT INTO artists (id, name) VALUES (gen_random_uuid(), %s) RETURNING id", (name,))
        cur.execute("""INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source)
                       SELECT id, %s, 0.4, 'lastfm' FROM artists WHERE name = 'Aurora'""", (cur.fetchone()[0],))
    cur.execute("""INSERT INTO covers (id, content_hash, source_type, source_path, width, height, data, bytes)
                   VALUES (gen_random_uuid(), 'x', (enum_range(NULL::cover_source_type))[1], '/x', 1, 1, 'x', 1)
                   RETURNING id""")
    cover = cur.fetchone()[0]
    cur.execute("INSERT INTO artist_photos (artist_id, source, cover_id) "
                "SELECT id, 'owner', %s FROM artists WHERE name = 'Pictured'", (cover,))
    cur.execute("INSERT INTO artist_photo_refusals (artist_id, cover_id) "
                "SELECT id, %s FROM artists WHERE name = 'Refused'", (cover,))
    assert _phantom_canon(monkeypatch)["discarded"] == 1
    cur.execute("SELECT name FROM artists WHERE name IN ('Pictured', 'Refused', 'Bare Stub') ORDER BY name")
    assert [r[0] for r in cur.fetchall()] == ["Pictured", "Refused"]


def test_an_album_that_lost_its_artist_gets_him_back_once(compilation, caplog):
    """album_artists_back_v1: who the copy says the album was made under; a
    second run does nothing, and nothing is removed."""
    cur = compilation  # noqa: F811
    cur.execute("DELETE FROM artists WHERE name = %s", (SELECTOR,))
    # an album no copy of names anybody, and a phantom with no copy at all
    cur.execute("INSERT INTO albums (id, title) VALUES (gen_random_uuid(), 'Unnamed'), (gen_random_uuid(), 'Phantom')")
    cur.execute("INSERT INTO album_variants (album_id, directory_path) SELECT id, '/m/unnamed' FROM albums "
                "WHERE title = 'Unnamed'")
    before = {**_album_artists(cur)}
    assert before == {ALBUM: None, "Unnamed": None, "Phantom": None}

    assert db_migrate._album_artists_back() == {"healed": 1, "unnamed": 1}
    assert _album_artists(cur) == {**before, ALBUM: [SELECTOR]}
    cur.execute("SELECT id::text AS id FROM artists WHERE name = %s", (SELECTOR,))
    from uuid_utils import artist_uuid
    assert cur.fetchone()[0] == str(artist_uuid(SELECTOR))
    assert db_migrate._album_artists_back() == {"healed": 0, "unnamed": 1}
    assert _album_artists(cur) == {**before, ALBUM: [SELECTOR]}


@pytest.mark.parametrize("name", [SELECTOR, "A Name of " + "Many Words " * 60], ids=["held", "longer than a name"])
def test_the_artist_who_holds_the_name_under_another_id_is_the_one_given_back(compilation, name):
    """A rename keeps the id, so the name's own id may be free and its name
    held: a second row of it stopped the step, and with it every start."""
    cur = compilation  # noqa: F811
    cur.execute("DELETE FROM artists WHERE name = %s", (SELECTOR,))
    cur.execute("UPDATE album_variants SET raw_artist = %s", (name,))
    cur.execute("INSERT INTO artists (id, name) VALUES (gen_random_uuid(), %s) RETURNING id", (name[:500],))
    held = cur.fetchone()[0]
    assert db_migrate._album_artists_back()["healed"] == 1
    cur.execute("SELECT artist_id FROM album_artists aa JOIN albums al ON al.id = aa.album_id WHERE al.title = %s",
                (ALBUM,))
    assert [r[0] for r in cur.fetchall()] == [held]


def test_of_two_copies_the_one_whose_credit_made_the_album_names_him(compilation):
    cur = compilation  # noqa: F811
    cur.execute("DELETE FROM artists WHERE name = %s", (SELECTOR,))
    cur.execute("SELECT id FROM album_variants")
    first = cur.fetchone()[0]
    cur.execute("INSERT INTO album_variants (album_id, directory_path, raw_title, raw_artist) "
                "SELECT album_id, '/m/other', raw_title, raw_artist FROM album_variants WHERE id = %s", (first,))
    cur.execute("UPDATE album_variants SET raw_title = 'Night Bar (Remaster)', raw_artist = 'Someone Else' "
                "WHERE id = %s", (first,))
    assert db_migrate._album_artists_back()["healed"] == 1
    assert _album_artists(cur) == {ALBUM: [SELECTOR]}


# ─── The guards and the schema ────────────────────────────────────────────

GUARDS = {
    "sql_queries.ARTIST_UNCREDITED": ("artists", sql_queries.ARTIST_UNCREDITED),
    "scanner.ALBUM_HELD_BY_NOTHING": ("albums", scanner.ALBUM_HELD_BY_NOTHING),
    "discography.ALBUM_UNLINKED": ("albums", discography.ALBUM_UNLINKED),
    "db_migrate._TRACKLIST_LEFTOVERS": ("albums", db_migrate._TRACKLIST_LEFTOVERS),
    "canon.identity.ORPHAN_TRACK_SQL": ("tracks", identity.ORPHAN_TRACK_SQL),
}

_FETCHED = "facts about the artist from outside, asked again if he is minted again"
_ASKED = "a question the node noted that it asked; asked again of a row minted again"
_OF_THE_ALBUM = "facts about the album, derived again from its group if it is minted again"
_OF_THE_TRACK = "facts derived from the track's files, slots and bindings, all of them asked by the guard"
_HIS_COPIES = "an answer about the owner's copies of the album: the guard asks that no copy is left"
_LINK_ONLY = "ON DELETE SET NULL: the row stays, only its link goes"

GOES_WITH = {
    "artists": {
        "ai_slice_asks": _ASKED, "lb_slice_requests": _ASKED,
        "artist_bios": _FETCHED, "artist_bio_embeddings": _FETCHED, "artist_tags": _FETCHED,
        "artist_mbids": "the binding: a sweep that spares a bound artist asks it beside the guard",
        "artist_name_aliases": _FETCHED, "similar_artists": _FETCHED,
        "artist_kin": "derived from the listens and MusicBrainz", "artist_kin_seeds": "derived with artist_kin",
        "artist_members": "a sweep that spares a compound's member asks it beside the guard",
        "artist_photos": "the owner's own is asked by every sweep that is no act of his (ARTIST_PHOTO_NOT_HIS)",
        "artist_photo_refusals": "as artist_photos",
        "artist_photo_bindings": "a table of before 0.3.19 a delta still makes and photo_free_v1 drops",
        "artist_photo_picks": "as artist_photo_bindings",
        "mb_refuted_bindings": "a refused binding of a name nothing holds",
        "pending_scrobble_artists": _LINK_ONLY,
    },
    "albums": {
        "ai_album_abstentions": _HIS_COPIES, "ai_album_refusals": _HIS_COPIES, "album_residue_asked": _HIS_COPIES,
        "album_artists": "who it is by: derived with the album", "album_credits": _OF_THE_ALBUM,
        "album_descriptions": _OF_THE_ALBUM, "album_genres": _OF_THE_ALBUM,
        "album_tracks": "its tracklist: the tracks themselves stay for whatever else holds them",
        "listening_sessions": _LINK_ONLY, "session_tracks": _LINK_ONLY,
    },
    "tracks": {
        "analysis_sources": "the file or stream an analysis was read from: the analysis itself is asked",
        "credits_due": _OF_THE_TRACK, "text_embeddings": _OF_THE_TRACK, "track_artists": _OF_THE_TRACK,
        "track_credits": _OF_THE_TRACK, "track_mbids": _OF_THE_TRACK,
        "stream_refusals": "a stream refused for a track nobody can ask for any more",
        "sync_refusals": "the gate's word on a peer's record of it, given again if it is offered again",
        "hqp_ab_sittings": _LINK_ONLY,
    },
}


def _referencing(cur, kind: str) -> set:
    cur.execute("""SELECT DISTINCT c.conrelid::regclass::text AS t FROM pg_constraint c
                    WHERE c.contype = 'f' AND c.confrelid = %s::regclass""", (kind,))
    return {r[0] for r in cur.fetchall()}


@pytest.mark.parametrize("name", GUARDS)
def test_a_guard_asks_every_table_that_references_its_rows_or_says_why_not(cur, name):  # noqa: F811
    kind, clause = GUARDS[name]
    asked = set(re.findall(r"\bFROM (\w+)", clause))
    referencing = _referencing(cur, kind)
    assert asked <= referencing, f"{name} asks a table that does not reference {kind}"
    unsorted = referencing - asked - set(GOES_WITH[kind])
    assert not unsorted, (f"{name}: {sorted(unsorted)} go with the {kind} row it removes. "
                          "Ask them in the guard, or say in GOES_WITH why they may go.")


def test_every_reason_names_a_table_that_references_its_kind(cur):  # noqa: F811
    for kind, reasons in GOES_WITH.items():
        assert set(reasons) <= _referencing(cur, kind)


# The deletes that are no sweep: one row merged into another, which carries
# along what hung on it before it goes.
MERGES = {
    ("backend/canon/identity.py", "_update_track_uuid"),
    ("backend/canon/identity.py", "_update_album_uuid"),
    ("backend/canon/identity.py", "recanonicalize_artist"),
    ("backend/canon/migrations.py", "_clean_all_artist_names"),
}
_DELETE = re.compile(r"DELETE FROM (artists|albums|tracks)\b")


def _deletes():
    """(file, function, kind, the statement's source) of every delete of the
    three in the node's code."""
    for root in ("backend", "desktop", "mcp", "scripts"):
        for path in sorted((REPO / root).rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            if not _DELETE.search(source):
                continue
            tree = ast.parse(source)
            functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.JoinedStr, ast.Constant))]
            inside = {id(v) for n in nodes if isinstance(n, ast.JoinedStr) for v in ast.walk(n) if v is not n}
            for node in nodes:
                if id(node) in inside:
                    continue
                text = ast.get_source_segment(source, node) or ""
                for m in _DELETE.finditer(text):
                    holder = min((f for f in functions if f.lineno <= node.lineno <= f.end_lineno),
                                 key=lambda f: f.end_lineno - f.lineno)
                    yield path.relative_to(REPO).as_posix(), holder.name, m[1], text


def test_every_delete_of_an_artist_album_or_track_is_a_guarded_sweep_or_a_named_merge():
    found, merges = 0, set()
    for path, function, kind, statement in _deletes():
        found += 1
        if (path, function) in MERGES:
            merges.add((path, function))
            continue
        names = [n.rsplit(".", 1)[-1] for n, (k, _) in GUARDS.items() if k == kind]
        assert any(n in statement for n in names), (
            f"{path}, {function}: a delete of {kind} with none of {names}")
    assert merges == MERGES
    assert found > len(MERGES)


# ─── What follows in a merge ──────────────────────────────────────────────
#
# Every column that names an artist, an album or a track, foreign key or not,
# and what becomes of it when its row is merged into another and deleted. An
# answer of _FOLLOWS is held to the merge's code: it writes that table.

_MOVES = "goes to the row that stays"
_LACKED = "goes to the row that stays where that has none of its kind"
_BETTER = "of the two rows' analyses of a kind the better made one stays"
_ONE_RECORD = "goes to the row that stays; where the two are two records, only of the record that stays"
_FOLLOWS = (_MOVES, _LACKED, _BETTER, _ONE_RECORD)
_DROPPED = "a table of before 0.3.19 a delta still makes and photo_free_v1 drops"

FOLLOWS = {
    "tracks": {
        **dict.fromkeys((
            "album_tracks.track_id", "credits_due.track_id", "demo_plays.track_id", "hqp_ab_sittings.track_id",
            "hqp_library_files.track_id", "listening_history.track_id", "listening_sessions.seed_track_id",
            "media_files.track_id", "session_tracks.track_id", "stream_refusals.track_id", "sync_refusals.track_id",
            "track_artists.track_id", "track_credits.track_id", "track_mbids.track_id", "withheld_records.track_id"),
            _MOVES),
        **dict.fromkeys(("lyrics_embeddings.track_id", "text_embeddings.track_id", "track_lyrics.track_id"), _LACKED),
        **dict.fromkeys(("analysis_sources.track_id", "audio_features.track_id", "embeddings.track_id",
                         "track_instruments.track_id"), _BETTER),
        "local_play_stats.track_id": "counted again from the listens, which go along (play_stats)",
        "track_rewrites.old_id": "the merge's own word, which the queue and an open listen follow",
        "track_rewrites.new_id": "the merge's own word, which the queue and an open listen follow",
    },
    "albums": {
        **dict.fromkeys(("ai_album_refusals.album_id", "album_variants.album_id", "listening_sessions.origin_album_id",
                         "seed_picks.album_id", "session_tracks.album_id"), _MOVES),
        **dict.fromkeys(("album_artists.album_id", "album_descriptions.album_id", "album_genres.album_id",
                         "album_tracks.album_id"), _ONE_RECORD),
        "album_credits.album_id": _OF_THE_ALBUM,
        "ai_album_abstentions.album_id": "asked again of the row that stays",
        "album_residue_asked.album_id": "asked again of the row that stays",
        "artist_photo_picks.owned_albums": _DROPPED,
    },
    "artists": {
        **dict.fromkeys(("album_artists.artist_id", "album_credits.artist_id", "artist_members.compound_artist_id",
                         "artist_members.member_artist_id", "artist_photo_refusals.artist_id",
                         "track_artists.artist_id", "track_credits.artist_id"), _MOVES),
        "artist_photos.artist_id": _LACKED,      # the owner's own; any other is found again (artist_photo.recheck)
        "artist_mbids.artist_id": "the caller's: a merge is what it decided of the binding",
        **dict.fromkeys(("artist_bios.artist_id", "artist_bio_embeddings.artist_id", "artist_name_aliases.artist_id",
                         "artist_tags.artist_id", "similar_artists.artist_id",
                         "similar_artists.similar_artist_id"), _FETCHED),
        **dict.fromkeys(("artist_kin.artist_id", "artist_kin.kin_artist_id", "artist_kin_seeds.artist_id"),
                        "derived from the listens and MusicBrainz"),
        **dict.fromkeys(("ai_slice_asks.artist_id", "lb_slice_requests.artist_id",
                         "mb_refuted_bindings.artist_id"), _ASKED),
        "pending_scrobble_artists.artist_id": _LINK_ONLY,
        "artist_photo_bindings.artist_id": _DROPPED, "artist_photo_picks.artist_id": _DROPPED,
    },
}

# What the uuid columns with no foreign key name instead (`table.column`). One
# called after a track, an album or an artist is ours whatever this says.
NO_ROW_OF_OURS = {
    "the row's own id": ("*.id",),
    "MusicBrainz's": ("*.gid", "*.gids", "*.mbid", "*.mbids", "*_mbid", "*_mbids", "albums.musicbrainz_id",
                      "album_credits.release_group", "album_residue_asked.*_group", "mbws_*.*", "slice_check_plans.*",
                      "slice_clashes.*", "slice_index.subject_*"),
    "an address or a client, hashed": ("*.addr", "*_addr", "*.subnet", "*_subnet", "*ip_hash"),
    "a text or a path, hashed": ("*.text_md5", "library_left_out.path_key"),
    "a picture's (covers)": ("artist_photo_refusals.cover_id",),
    "an invite, a message or a bundle of the network's": (
        "friend_grants.token_id", "friends.accepted_invite_id", "friends.join_token_id", "p2p_messages.message_uuid",
        "sent_invites.invite_id", "support_warrants.bundle_id"),
}
_OURS = re.compile(r"(track|album|artist)_ids?$")


def _merge_code(function) -> str:
    """The merge's source and that of canon.identity's functions it calls — not
    of another kind's merge, which carries what refers to its own row."""
    code, seen = inspect.getsource(function), {function.__name__, "_update_track_uuid", "_update_album_uuid"}
    while called := [f for n, f in vars(identity).items() if n not in seen and inspect.isfunction(f)
                     and f.__module__ == identity.__name__ and re.search(rf"\b{n}\(", code)]:
        seen |= {f.__name__ for f in called}
        code += "".join(inspect.getsource(f) for f in called)
    return code.replace("{kind}", " ".join(f"UPDATE {k}" for k in identity.ANALYSIS_KINDS))


def _columns(cur, kind: str) -> set:
    cur.execute("""SELECT c.conrelid::regclass::text || '.' || a.attname
                     FROM pg_constraint c JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                    WHERE c.contype = 'f' AND c.confrelid = %s::regclass""", (kind,))
    return {r[0] for r in cur.fetchall()}


@pytest.mark.parametrize("kind", FOLLOWS)
def test_every_column_that_references_a_row_has_its_answer_for_a_merge(cur, kind):  # noqa: F811
    missing = _columns(cur, kind) - set(FOLLOWS[kind])
    assert not missing, (f"{sorted(missing)}: a merge of two {kind} deletes the row they name. Carry them to the row "
                         "that stays, or say in FOLLOWS why they stay behind.")


def test_every_uuid_column_names_a_row_with_an_answer_or_no_row_of_ours(cur):  # noqa: F811
    cur.execute("""SELECT c.table_name || '.' || c.column_name FROM information_schema.columns c
                     JOIN information_schema.tables t USING (table_schema, table_name)
                    WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE' AND c.udt_name IN ('uuid', '_uuid')
                      AND NOT EXISTS (SELECT 1 FROM pg_constraint k JOIN pg_attribute a ON a.attrelid = k.conrelid
                                         AND a.attnum = ANY(k.conkey)
                                       WHERE k.contype = 'f' AND k.conrelid = format('%I.%I', 'public', c.table_name)::regclass
                                         AND a.attname = c.column_name)""")
    free = {r[0] for r in cur.fetchall()}
    answered = {c for answers in FOLLOWS.values() for c in answers}
    patterns = [p for ps in NO_ROW_OF_OURS.values() for p in ps]
    unsorted = {c for c in free - answered if _OURS.search(c) or not any(fnmatch(c, p) for p in patterns)}
    assert not unsorted, (f"{sorted(unsorted)}: a uuid with no foreign key. If it names a track, an album or an artist, "
                          "say in FOLLOWS what a merge makes of it; else name what it is in NO_ROW_OF_OURS.")
    named = {kind: _columns(cur, kind) | free for kind in FOLLOWS}
    assert {c for kind, answers in FOLLOWS.items() for c in answers if c not in named[kind]} == set()


@pytest.mark.parametrize("kind, merge", [("tracks", identity._update_track_uuid), ("albums", identity._update_album_uuid),
                                         ("artists", identity.recanonicalize_artist),
                                         ("artists", migrations._clean_all_artist_names)],
                         ids=lambda x: getattr(x, "__name__", x))
def test_what_is_said_to_follow_a_merge_is_written_by_it(kind, merge):
    code = _merge_code(merge)
    said = {c.partition(".")[0] for c, answer in FOLLOWS[kind].items() if answer in _FOLLOWS}
    silent = {t for t in said if not re.search(rf"(UPDATE|INSERT INTO) {t}\b", code)}
    assert not silent, f"{merge.__name__} writes none of {sorted(silent)}, which FOLLOWS says go along"
