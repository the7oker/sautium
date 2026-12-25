"""trigram_letters_v1 (LAUNCHER-LOCALE-1, KS-4): the one-time step that puts
right what the canon decided on a database that read no letter outside ASCII.

Until 2026-12-22 a launcher made its database under LC_CTYPE C, where pg_trgm
drops every such letter, and a fuzzy comparison erred both ways: "Океан Ельзы"
was nothing like "Океан Ельзи", and "Дача (live)" was the same title as
"Завод (live)". Once a start gave the database its letters
(db_init.LETTERS_GIVEN; no other database is touched):

  names       an artist and a MusicBrainz artist the search took for one by
              what is left of their names in ASCII ("DJ Смеш", "DJ Грув"),
              and with letters does not: whatever came by that pair goes;
  recordings  a file whose title is, read with letters, no title of the
              recording the cascade gave it, by the lowest gate any of its
              passes takes, loses the recording — but for a garbled or a
              romanized title ("RГЄverie", "Lyubov") at the recording's own
              place and length on an album whose other songs are right;
  groups      a copy with no recording left, no title that names its album's
              release group and no file that is a track of it leaves the
              group and takes its own title back;
  artists     an MBID of such a pair goes, and one the search only guessed
              that no recording or group of the artist's says now;
  the rest    what was missed is the canon's own to find: the artists it
              concerns are due again, and what it remembers of its
              abstentions goes.

A comparison that stands with letters is left as it was made, seal and all,
so nothing right waits for MusicBrainz to be said again. Lengths were never
blind and are not weighed anew; nor is what the positional pass, the AI
canon, a person, another author or the seed decided. It reads the MusicBrainz
rows of this node alone, and each part's transactions stand alone and are
found by what the database holds (the pairs, by the row _wrong_pairs keeps),
so a run cut short goes on at the next start.
"""

import json
from collections import defaultdict
from typing import Dict, List

from sqlalchemy import text

import mb_answers
from album_identity import group_key
from canon import confirm, versions
from canon.album_titles import _minted, _move, copies_of, give_own_titles
from canon.content import (_CASCADE, _GROUP_TRACKS_SQL, _RESIDUE_FIT_SHARE, _TRACK_STRIP, WAKE_OWNED_SQL, _group_fit,
                           _norm)
from canon.identity import AUTHORED_ELSEWHERE
from canon.occurrence import TRACK_LENGTH_FIT_S
from credits import lock_credits
from database import get_db_context
from db_pool import db_query, id_batches
from release_groups import names_edition
from scanner import read_again

# A letter or a digit outside ASCII, which a database under LC_CTYPE C read as
# none. (A lookahead, not [^...] alone: "–" and "’" are no letters to anyone.)
UNSEEN_LETTER = r"(?=[[:alnum:]])[^\x01-\x7F]"

_TITLE_SIM = next(sim for label, _t, _f, sim, *_ in _CASCADE if label == "title")
# Its wrong pairs, while it runs
_PAIRS_KEY = "canon.letters_pairs"

_TIMED = [p for p in _CASCADE if p[0] != "title"]
_GATES = {"letter": UNSEEN_LETTER, "strip": _TRACK_STRIP, "sim": min(p[3] for p in _TIMED),
          "ftol": max(p[2] for p in _TIMED), "tol": max(p[1] for p in _TIMED), "title_sim": _TITLE_SIM,
          "share": _RESIDUE_FIT_SHARE, "place": TRACK_LENGTH_FIT_S,
          "search": 0.3}    # pg_trgm's own threshold, the artist search's
# A file's recording by the rows here: MusicBrainz may have merged it since
_RECORDING_OF = """coalesce((SELECT x.id FROM mb_recording x WHERE x.gid = {f}.recording_mbid),
                          (SELECT x.new_id FROM mb_recording_gid_redirect x WHERE x.gid = {f}.recording_mbid))"""

# An album's credit is the cascade's to take back
_OWN_ALBUM = ("(b.mb_match_confidence IS NULL OR b.mb_match_confidence = 'overlap_verified') "
              f"AND NOT {AUTHORED_ELSEWHERE.format(a='b')}")
# The artists a recording is credited to, on itself or on a track of it
_CREDITED = """(SELECT c.artist FROM mb_artist_credit_name c WHERE c.artist_credit IN (
                   SELECT cr.artist_credit FROM mb_recording cr WHERE cr.id = {rid}
                   UNION ALL SELECT ct.artist_credit FROM mb_track ct WHERE ct.recording = {rid}))"""
# How alike two names are with letters: wholly, where one holds the other
# ("DJ Смеш & Владимир Преображенский" and "DJ Смеш")
_SEEN = """greatest(similarity(lower({s}), lower(a.name)),
                 (strpos(lower({s}), lower(a.name)) > 0 OR strpos(lower(a.name), lower({s})) > 0)::int::real)"""
# An owned artist and a MusicBrainz artist he was given, or whose recording a
# file of his was, under another name, which the search found alike by their
# ASCII alone (`seen`: how alike they are with letters); not where anyone but
# the cascade said it
_ASCII = r"regexp_replace(lower({s}), '[^\x01-\x7F]', ' ', 'g')"
_ALIKE_BLIND = f"""
    WITH pair AS (
        SELECT x.artist_id AS artist, m.id AS mb FROM artist_mbids x JOIN mb_artist m ON m.gid = x.mbid
        UNION
        SELECT aa.artist_id, m.id FROM album_artists aa JOIN albums b ON b.id = aa.album_id
          JOIN mb_artist m ON m.gid = aa.mbid
         WHERE {_OWN_ALBUM}
        UNION
        SELECT ta.artist_id, c.artist
          FROM owned_files f JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
          JOIN mb_recording r ON r.id = {_RECORDING_OF.format(f='f')}
          JOIN mb_artist_credit_name c ON c.artist_credit = r.artist_credit)
    SELECT a.id::text AS artist, a.name, m.id AS mb, m.gid::text AS mbid, m.name AS theirs, m.sort_name,
           s.aliases, k.seen
      FROM pair p JOIN artists a ON a.id = p.artist JOIN mb_artist m ON m.id = p.mb
      CROSS JOIN LATERAL (SELECT ARRAY(SELECT al.name FROM mb_artist_alias al WHERE al.artist = m.id) AS aliases) s
      CROSS JOIN LATERAL (SELECT max(similarity({_ASCII.format(s='x')}, {_ASCII.format(s='a.name')})) AS blind,
                                 max({_SEEN.format(s='x')}) AS seen, bool_or(x ~ %(letter)s) AS unseen
                            FROM unnest(m.name || s.aliases) x) k
     WHERE lower(a.name) <> lower(m.name) AND (k.unseen OR a.name ~ %(letter)s) AND k.blind >= %(search)s::real
       AND NOT EXISTS (SELECT 1 FROM artist_mbids x
                        WHERE x.artist_id = a.id AND x.mbid = m.gid AND x.confidence NOT IN ('overlap_verified', 'name_fuzzy'))
     ORDER BY 1, 3"""


# The wrong pairs: with letters neither name is like the other
_WRONG = "unnest(CAST(%(artists)s AS uuid[]), CAST(%(mbs)s AS int[]))"
# An artist `a` is the MusicBrainz artist `m` by an MBID anyone gave him
_IS = f"""(a.id, m.id) NOT IN (SELECT * FROM {_WRONG})
      AND (EXISTS (SELECT 1 FROM artist_mbids x WHERE x.artist_id = a.id AND x.mbid = m.gid)
           OR EXISTS (SELECT 1 FROM album_artists aa WHERE aa.artist_id = a.id AND aa.mbid = m.gid))"""
# A file's recording came by a wrong pair: a primary artist of the file is of
# one with an artist the recording is credited to, and none is one of those by
# an MBID or by a name found alike
_BY_A_WRONG_NAME = f"""(
    EXISTS (SELECT 1 FROM track_artists ta
             WHERE ta.track_id = f.track_id AND ta.role = 'primary' AND ta.artist_id = ANY(CAST(%(artists)s AS uuid[]))
               AND EXISTS (SELECT 1 FROM {_WRONG} AS w(artist, mb)
                            WHERE w.artist = ta.artist_id AND w.mb IN {_CREDITED.format(rid="r.id")}))
    AND NOT EXISTS (
        SELECT 1 FROM track_artists ta JOIN artists a ON a.id = ta.artist_id
          CROSS JOIN LATERAL {_CREDITED.format(rid="r.id")} q JOIN mb_artist m ON m.id = q.artist
         WHERE ta.track_id = f.track_id AND ta.role = 'primary'
           AND ({_IS} OR {_SEEN.format(s="m.name")} >= %(search)s::real
                OR EXISTS (SELECT 1 FROM mb_artist_alias al
                            WHERE al.artist = m.id AND {_SEEN.format(s="al.name")} >= %(search)s::real))))"""
# A copy's group did: a primary artist of its files is of a wrong pair with an
# artist a track of the group is credited to, and none of theirs, nor of its
# album, has an MBID the group could have come by
_GROUP_BY_A_WRONG_NAME = f"""(
    EXISTS (SELECT 1 FROM owned_files o JOIN track_artists ta ON ta.track_id = o.track_id AND ta.role = 'primary'
              JOIN {_WRONG} AS w(artist, mb) ON w.artist = ta.artist_id
              JOIN mb_artist_credit_name c ON c.artist = w.mb
             WHERE o.album_variant_id = av.id
               AND c.artist_credit IN (
                       SELECT mt.artist_credit FROM mb_release rl JOIN mb_medium md ON md.release = rl.id
                         JOIN mb_track mt ON mt.medium = md.id WHERE rl.release_group = rg.id))
    AND NOT EXISTS (
        SELECT 1 FROM artists a JOIN mb_artist m ON m.gid IN (
                   SELECT x.mbid FROM artist_mbids x WHERE x.artist_id = a.id
                   UNION ALL SELECT aa.mbid FROM album_artists aa WHERE aa.artist_id = a.id)
         WHERE a.id IN (SELECT aa.artist_id FROM album_artists aa WHERE aa.album_id = al.id AND aa.role = 'primary'
                        UNION ALL SELECT ta.artist_id FROM owned_files o
                                    JOIN track_artists ta ON ta.track_id = o.track_id AND ta.role = 'primary'
                                   WHERE o.album_variant_id = av.id)
           AND (a.id, m.id) NOT IN (SELECT * FROM {_WRONG})))"""


# The files whose title no title of their recording is (its own, or a track's of
# it): not the same, not alike by the cascade's gate at that length, neither
# inside the other. One of them has a letter that was unseen. The title is the
# track's, which the cascade read: a binding spells it anew only where
# MusicBrainz says the same words (canon.occurrence.bound_title). Not a file
# whose track a peer or the positional pass gave the recording. `placed`: the
# recording is by its place and its length the file's on the album's group, and
# no other file's of the copy; `held`: the files of the copy with a recording.
_FALSE_RECORDINGS = f"""
    WITH f AS (
        SELECT f.id, f.album_variant_id AS v, f.track_id::text AS track, f.recording_mbid::text AS rec,
               {_BY_A_WRONG_NAME} AS misled,
               t.title, f.duration_seconds::float AS dur, r.id AS rid, r.name, r.length,
               f.track_number AS n, av.album_id,
               ARRAY[{_norm('t.title')}, {_norm("regexp_replace(t.title, %(strip)s, '', 'i')")}] AS own
          FROM {{files}} f JOIN album_variants av ON av.id = f.album_variant_id
          JOIN tracks t ON t.id = f.track_id JOIN mb_recording r ON r.id = {_RECORDING_OF.format(f='f')}
         WHERE NOT av.positional_bound
           AND NOT EXISTS (SELECT 1 FROM track_mbids tm
                            WHERE tm.recording_mbid = f.recording_mbid AND tm.track_id = f.track_id
                              AND (tm.imported OR tm.confidence <> 'overlap_verified')))
    SELECT f.id, f.v, f.track, f.rec,
           (SELECT count(*) FROM owned_files o WHERE o.album_variant_id = f.v AND o.recording_mbid IS NOT NULL) AS held,
           EXISTS (
               SELECT 1 FROM albums al JOIN mb_release_group rg ON rg.gid = al.musicbrainz_id
                 JOIN mb_release rl ON rl.release_group = rg.id JOIN mb_medium md ON md.release = rl.id
                 JOIN mb_track mt ON mt.medium = md.id
                WHERE al.id = f.album_id AND mt.recording = f.rid AND mt.position = f.n
                  AND abs(coalesce(mt.length, f.length) / 1000.0 - f.dur) <= %(place)s)
           AND NOT EXISTS (SELECT 1 FROM {{files}} o WHERE o.album_variant_id = f.v AND o.recording_mbid::text = f.rec
                              AND o.id <> f.id) AS placed
      FROM f CROSS JOIN LATERAL (
          SELECT bool_or(x.name ~ %(letter)s) AS unseen,
                 bool_or(o.own = n.nt
                         OR similarity(o.own, n.nt) >= CASE
                                WHEN x.length IS NULL OR abs(x.length / 1000.0 - f.dur) <= %(ftol)s
                                THEN %(sim)s ELSE %(title_sim)s END::real
                         OR length(n.nt) >= 10 AND position(n.nt in o.own) > 0
                         OR length(o.own) >= 10 AND position(o.own in n.nt) > 0) AS fits
            FROM (SELECT f.name, f.length
                   UNION SELECT mt.name, coalesce(mt.length, f.length) FROM mb_track mt WHERE mt.recording = f.rid) x
            CROSS JOIN LATERAL (SELECT {_norm('x.name')} AS nt) n
            CROSS JOIN unnest(f.own) AS o(own)) m
     WHERE f.misled OR NOT m.fits AND (m.unseen OR f.title ~ %(letter)s)"""

_PRIMARY_OF = """SELECT ta.artist_id FROM owned_files f JOIN track_artists ta ON ta.track_id = f.track_id
                  WHERE ta.role = 'primary' AND """


def _false_recordings(st: dict, gates: dict) -> None:
    rows = [{**r, "table": table} for table in ("media_files", "hqp_library_files")
            for r in db_query(_FALSE_RECORDINGS.format(files=table), gates)]
    by_copy: Dict[int, list] = defaultdict(list)
    for r in rows:
        by_copy[r["v"]].append(r)
    for v, false in list(by_copy.items()):
        if len(false) < false[0]["held"]:
            by_copy[v] = [r for r in false if not r["placed"]]
    by_copy = {v: false for v, false in by_copy.items() if false}
    wake = text(WAKE_OWNED_SQL + f" AND ar.id IN ({_PRIMARY_OF} (f.recording_mbid = ANY(CAST(:r AS uuid[])) "
                                 "OR f.album_variant_id = ANY(:v)))")
    for copies in id_batches(sorted(by_copy)):
        mine = [r for v in copies for r in by_copy[v]]
        p = {"r": sorted({r["rec"] for r in mine}), "v": copies}
        with get_db_context() as db:
            lock_credits(db)
            # whoever else holds one of these recordings states it anew: its
            # one row may have been a file's it was never of
            st["artists_woken"] += db.execute(wake, p).rowcount
            for table in ("media_files", "hqp_library_files"):
                db.execute(text(f"UPDATE {table} SET recording_mbid = NULL WHERE id = ANY(:f)"),
                           {"f": [r["id"] for r in mine if r["table"] == table]})
            db.execute(text("""DELETE FROM track_mbids tm
                                WHERE tm.recording_mbid = ANY(CAST(:r AS uuid[])) AND NOT tm.imported
                                  AND tm.confidence = 'overlap_verified'
                                  AND NOT EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = tm.track_id
                                                     AND f.recording_mbid = tm.recording_mbid)"""), {"r": p["r"]})
            db.commit()
        st["recordings_dropped"] += len(mine)


# The copies in an album of the cascade's (or the residue's) group whose files
# hold no recording
_BARE_COPIES = f"""
    SELECT al.id::text AS album, rg.gid::text AS rg, rg.name AS grp, av.id AS v, av.raw_title AS title,
           av.raw_artist AS credit,
           {_GROUP_BY_A_WRONG_NAME} AS misled
      FROM albums al JOIN mb_release_group rg ON rg.gid = al.musicbrainz_id
      JOIN album_variants av ON av.album_id = al.id
     WHERE al.mb_match_confidence = 'overlap_verified' AND NOT {AUTHORED_ELSEWHERE.format(a='al')}
       AND NOT EXISTS (SELECT 1 FROM seed_picks sp WHERE sp.album_id = al.id)
       AND NOT av.positional_bound AND av.raw_title IS NOT NULL AND av.raw_artist IS NOT NULL
       AND EXISTS (SELECT 1 FROM owned_files f WHERE f.album_variant_id = av.id)
       AND NOT EXISTS (SELECT 1 FROM owned_files f WHERE f.album_variant_id = av.id AND f.recording_mbid IS NOT NULL)
     ORDER BY al.id, av.id"""
_OF_THE_GROUP = f"""
    WITH o AS (SELECT t.title, {_norm('t.title')} AS ntitle, title_numbers(t.title) AS nums,
                      f.duration_seconds::float AS dur, {versions.of_file()}
                 FROM owned_files f JOIN tracks t ON t.id = f.track_id
                 JOIN album_variants av ON av.id = f.album_variant_id JOIN albums a ON a.id = av.album_id
                WHERE f.album_variant_id = %(v)s),
         g AS ({_GROUP_TRACKS_SQL.format(rg="%(rg)s")})
    SELECT EXISTS (SELECT 1 FROM g) AS known,
           EXISTS (SELECT 1 FROM g WHERE nt ~ %(letter)s)
               OR EXISTS (SELECT 1 FROM o WHERE title ~ %(letter)s) AS unseen,
           EXISTS (SELECT 1 FROM o JOIN g ON {_group_fit("exact", "g", "o", tol="%(tol)s")}
                       OR similarity(g.nt, o.ntitle) >= CAST(%(sim)s AS real)
                          AND (g.len IS NULL OR abs(g.len / 1000.0 - o.dur)
                                                <= greatest(%(ftol)s, %(share)s * g.len / 1000.0))
                          AND NOT title_numbers_disagree(g.nums, o.nums)) AS theirs"""


# An album's credit to an artist none of whose files, and no copy of whose
# credit, it holds
_STRAY_CREDITS = """
    DELETE FROM album_artists aa USING artists ar
     WHERE ar.id = aa.artist_id AND aa.album_id = CAST(:a AS uuid) AND aa.role = 'primary'
       AND ar.id = ANY(CAST(:artists AS uuid[]))
       AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = aa.album_id)
       AND NOT EXISTS (SELECT 1 FROM album_variants av
                        WHERE av.album_id = aa.album_id AND lower(av.raw_artist) = lower(ar.name))
       AND NOT EXISTS (SELECT 1 FROM album_variants av JOIN owned_files f ON f.album_variant_id = av.id
                         JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
                        WHERE av.album_id = aa.album_id AND ta.artist_id = ar.id)"""


def _false_groups(st: dict, gates: dict) -> None:
    leaving: Dict[str, List[dict]] = defaultdict(list)
    for r in db_query(_BARE_COPIES, gates):
        if not r["misled"]:
            if names_edition(r["title"], r["grp"]):
                continue
            said = db_query(_OF_THE_GROUP, {**_GATES, "v": r["v"], "rg": r["rg"]})[0]
            if not said["known"] or not said["unseen"] or said["theirs"]:
                continue
        leaving[r["album"]].append(r)
    moved = {"files": 0, "tracks_settled": 0, "albums": set()}
    for album, copies in leaving.items():
        held, gone = copies_of([album]), {r["v"] for r in copies}
        stay = [c for _sink, mine, files in held for c in mine if files[c["id"]] and c["id"] not in gone]
        # a disc of bonus tracks, or another copy, is of the album its tag
        # names, whichever of that album's copies the recordings are on
        theirs = {group_key(c["title"], c["credit"]) for c in stay if c["title"] and c["credit"]}
        copies = [r for r in copies if group_key(r["title"], r["credit"]) not in theirs]
        if not copies:
            continue
        gone = {r["v"] for r in copies}
        with get_db_context() as db:
            # the folder rule has the last word on where they go: a copy the
            # canon had lifted out of an artist's loose tracks is one of them
            db.execute(text("UPDATE media_files SET tags_read_rev = 0 WHERE album_variant_id = ANY(:v)"),
                       {"v": sorted(gone)})
            read_again(db)
            st["artists_woken"] += db.execute(text(
                WAKE_OWNED_SQL + f" AND ar.id IN ({_PRIMARY_OF} f.album_variant_id IN "
                "(SELECT id FROM album_variants WHERE album_id = CAST(:a AS uuid)))"), {"a": album}).rowcount
            db.commit()
        if not stay or any(_minted(r["title"], r["credit"]) == album for r in copies):
            # none is the group's, or the row is by its id the one that goes:
            # a copy of the group's own finds its group again
            give_own_titles([album], held, moved)
        else:
            artists = {r["a"] for r in db_query("""
                SELECT DISTINCT ta.artist_id::text AS a FROM owned_files f
                  JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
                 WHERE f.album_variant_id = ANY(%(v)s)""", {"v": sorted(gone)})}
            with get_db_context() as db:
                lock_credits(db)
                db.execute(text("UPDATE album_variants SET release_mbid = NULL, edition = NULL WHERE id = ANY(:v)"),
                           {"v": sorted(gone)})
                for sink, mine, files in held:
                    going = {c["id"]: [(f, c["title"], c["credit"], d) for f, d in files[c["id"]]]
                             for c in mine if c["id"] in gone}
                    if going:
                        _move(sink, going, moved, apart=sorted(going), db=db)
                db.execute(text(_STRAY_CREDITS), {"a": album, "artists": sorted(artists)})
                db.commit()
        st["albums_renamed"] += len(copies)


# Whether a recording of the artist's files, or the release group of an album of
# his, is credited to the MusicBrainz artist, or he has no file to say it by
_CREDITED_STILL = f"""
    SELECT NOT EXISTS (SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                        WHERE ta.artist_id = CAST(%(artist)s AS uuid) AND ta.role = 'primary')
        OR EXISTS (SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                    WHERE ta.artist_id = CAST(%(artist)s AS uuid) AND ta.role = 'primary'
                      AND %(mb)s IN {_CREDITED.format(rid=_RECORDING_OF.format(f='f'))})
        OR EXISTS (SELECT 1 FROM album_artists aa JOIN albums b ON b.id = aa.album_id
                     JOIN mb_release_group rg ON rg.gid = b.musicbrainz_id
                     JOIN mb_artist_credit_name c ON c.artist_credit = rg.artist_credit
                    WHERE aa.artist_id = CAST(%(artist)s AS uuid) AND aa.role = 'primary' AND c.artist = %(mb)s
                      AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = b.id)) AS yes"""


def _false_artists(st: dict, alike: List[dict], wrong: set) -> None:
    """The MBIDs of the wrong pairs, and of the others (the search's best
    guess, which content was to confirm) where nothing else says them now."""
    for r in alike:
        if (r["artist"], r["mb"]) not in wrong and db_query(_CREDITED_STILL, r)[0]["yes"]:
            continue
        with get_db_context() as db:
            gone = db.execute(text("DELETE FROM artist_mbids WHERE mbid = CAST(:mbid AS uuid) "
                                   "AND artist_id = CAST(:artist AS uuid)"), r).rowcount
            gone += db.execute(text(f"""UPDATE album_artists aa SET mbid = NULL FROM albums b
                                         WHERE b.id = aa.album_id AND aa.artist_id = CAST(:artist AS uuid)
                                           AND aa.mbid = CAST(:mbid AS uuid) AND {_OWN_ALBUM}"""), r).rowcount
            db.execute(text("UPDATE artists SET last_mb_sync = NULL WHERE id = CAST(:artist AS uuid)"), r)
            db.commit()
        st["artist_mbids_dropped"] += gone > 0


def _ask_again(st: dict) -> None:
    """What was missed. A refused binding goes only where MusicBrainz's own
    answer, kept since it was asked, names the artist after all (canon.confirm.
    name_premise, the rule that refused it): a refusal forgotten on less would
    leave the pair bound on a slice's word until MusicBrainz answers. What the
    canon remembers of its abstentions goes under digests the letters do not
    move: the fuzzy search's answers, the positional pass's, the residue's
    (its row stays, for who reads the list)."""
    named = []
    for r in db_query("""SELECT a.id::text AS artist, a.name, r.mbid::text AS mbid, w.target::text AS target
                           FROM mb_refuted_bindings r JOIN artists a ON a.id = r.artist_id
                           JOIN mbws_answers w ON w.kind = 'artist' AND w.mbid = r.mbid AND w.target IS NOT NULL"""):
        theirs = mb_answers.artist(r["target"])
        if theirs is not None and confirm.name_premise(r["name"], theirs):
            named.append(r)
    with get_db_context() as db:
        for r in named:
            db.execute(text("DELETE FROM mb_refuted_bindings WHERE artist_id = CAST(:a AS uuid) "
                            "AND mbid = CAST(:m AS uuid)"), {"a": r["artist"], "m": r["mbid"]})
        st["refusals_forgotten"] = len(named)
        st["artists_woken"] += db.execute(text(WAKE_OWNED_SQL + f""" AND (
            ar.id = ANY(CAST(:named AS uuid[])) OR ar.name ~ :letter OR ar.id IN ({_PRIMARY_OF} EXISTS (
                SELECT 1 FROM tracks t, album_variants av JOIN albums al ON al.id = av.album_id
                 WHERE t.id = f.track_id AND av.id = f.album_variant_id
                   AND (t.title ~ :letter OR al.title ~ :letter))))"""),
            {"named": [r["artist"] for r in named], "letter": UNSEEN_LETTER}).rowcount
        db.execute(text("DELETE FROM artist_loose_candidates"))
        db.execute(text("UPDATE album_variants SET positional_asked = NULL WHERE positional_asked IS NOT NULL"))
        db.execute(text("UPDATE album_residue_asked SET digest = ''"))
        db.execute(text("DELETE FROM user_settings WHERE key = :k"), {"k": _PAIRS_KEY})
        db.commit()


def _wrong_pairs(alike: List[dict]) -> set:
    """The pairs of `alike` that letters part, with those a run cut short had
    found: what it dropped may have been all that told of one."""
    wrong = {(r["artist"], r["mb"]) for r in alike if r["seen"] < _GATES["search"]}
    for r in db_query("SELECT value FROM user_settings WHERE key = %(k)s", {"k": _PAIRS_KEY}):
        wrong |= {(a, mb) for a, mb in r["value"]}
    if wrong:
        with get_db_context() as db:
            db.execute(text("INSERT INTO user_settings (key, value) VALUES (:k, CAST(:v AS jsonb)) "
                            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"),
                       {"k": _PAIRS_KEY, "v": json.dumps(sorted(wrong))})
            db.commit()
    return wrong


def run() -> dict:
    """The step, once per database that got its letters (db_migrate)."""
    st = {"recordings_dropped": 0, "albums_renamed": 0, "artist_mbids_dropped": 0, "refusals_forgotten": 0,
          "artists_woken": 0}
    # not one the canon's own nomination names, by an alias or a probe's spelling
    alike = [r for r in db_query(_ALIKE_BLIND, _GATES)
             if not confirm.name_premise(r["name"], {"name": r["theirs"], "sort_name": r["sort_name"],
                                                     "aliases": [{"name": x} for x in r["aliases"]]})]
    wrong = _wrong_pairs(alike)
    gates = {**_GATES, "artists": [a for a, _mb in wrong], "mbs": [mb for _a, mb in wrong]}
    _false_recordings(st, gates)
    _false_groups(st, gates)
    _false_artists(st, alike, wrong)
    _ask_again(st)
    return st
