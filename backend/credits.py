"""A track's credits beyond its first artist: who wrote it and who else plays
on it, and what MusicBrainz credits an owned album to.

The composers its files' own tags name (CREDITS-1-DESIGN §2, the design
session's answers §12).

A composer is a credit (`track_credits`), never a `track_artists` role, so no
reader of track_artists — the engagement gate among them — sees one. Each
file row keeps the names its tags gave (`raw_composers`: split, before
naming); a track's tag credits are DERIVED from its owned files' rows, best
copy first, never written in place: a re-read, a second copy with other tags
and a file moved to another track are then one rule, and a second derive of
the same files is a no-op. MusicBrainz's credits (source 'mb', from its work
relations) are CREDITS-MB's; nothing here touches them.

The others on a track (`track_artists`, role featured: TAG-CREDITS-2, B-539)
are derived from its owned files the same way (derive_featured): whom
MusicBrainz credits the recording a file is bound to beside the file's artist,
and where it names nobody, whom the file's own artist tag or its title's
"(feat. X)" does."""

import logging
import re
import threading
from collections import defaultdict
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

import psycopg2
from psycopg2.extras import RealDictCursor, execute_values
from sqlalchemy import text
from sqlalchemy.orm import Session

from db_pool import db_query, id_batches, transaction
from desktop.p2p.mb_asks import DUMP_HELD_SQL
from name_key import name_key
from sql_queries import ARTIST_PHOTO_NOT_HIS, ARTIST_UNCREDITED
from streaming.base import norm_key
from transliterate import latinize
from uuid_utils import artist_uuid, normalize

logger = logging.getLogger(__name__)

# Inside one value, `;` and a spaced ` / ` join names at the read. Never `&`
# or "and" (how a team is credited) or a bare `/` ("AC/DC"; ID3v2.3's TCOM
# list is split by its reader). A comma is the derive's (_LIST_COMMA): what
# it means depends on what the node knows.
_JOINERS = re.compile(r"\s*;\s*|\s+/\s+")

# In composer tags a comma joins a list of writers ("Ed Simons, Tom
# Rowlands"; the owner's library: 483 such values, CREDITS-1-DESIGN §12.5,
# Q15), except where the whole value is one name — a band ("Earth, Wind &
# Fire"), an inverted name ("Bach, Johann Sebastian") — which are exactly the
# values some catalogue knows whole. So the split is decided at the derive,
# beside MusicBrainz's turning of "Last, First": one decision about what a
# comma value stands for, made against what the node knows, and made again
# when MB rows arrive or go (rederive_commas, §5.3; LIBRARY-FIXES-1 §9).
_LIST_COMMA = re.compile(r"\s*,\s+")

# A generational suffix is part of the name before it ("Ray Parker, Jr."),
# never a writer of its own; so is a title no surname is, as MusicBrainz's
# sort names write it ("Bax, Arnold, Sir"). The only titles among 9 313
# classical sort names are Sir, Dame and one Padre (COMPOSER-SORT-1 §2.4);
# "Lord" or "Count" is also a surname ("Blackmore, Gillan, Glover, Lord,
# Paice" is five writers).
_SUFFIX = re.compile(r"(?:jr|sr|ii|iii|iv|sir|dame)\.?", re.IGNORECASE)

# A nobiliary particle in lower case begins a surname ("de Falla, Manuel",
# "van Dam, José"), never a given name; capitalised, "Van" and "Del" begin
# given names too ("Van Morrison", "Del Shannon"), so case decides.
_PARTICLES = frozenset({"de", "del", "della", "delle", "dei", "degli", "di", "da", "das", "do", "dos", "du",
                        "des", "van", "von", "der", "den", "ter", "ten", "zu", "le", "la", "les", "lo",
                        "af", "av"})

# Inside a comma list the last part's "&" / "and" is the list's own joiner
# ("Hans Zimmer, Klaus Badelt & Lisa Gerrard" is three writers; B-136): an
# English list ends so, and an inverted personal name never carries one
# after its given name. A value without a comma keeps it ("Lennon &
# McCartney" is how a team is credited), and so does a last part the node
# knows whole ("Simon & Garfunkel").
_LAST_JOINER = re.compile(r"\s+(?:&|and)\s+", re.IGNORECASE)
_OXFORD_JOINER = re.compile(r"(?:&|and)\s+", re.IGNORECASE)

# "Last, First" is a Latin-script habit, among others; a name in these
# scripts is written without spaces, so its one "word" says nothing of an
# inversion ("坂本龍一, 細野晴臣" is two writers).
_UNSPACED_SCRIPT = re.compile("[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")

# Parts that are no given names: beside another part, a list of writers.
_LIST_WORDS = frozenset({"traditional", "anonymous"})

# A placeholder names nobody, as Various Artists is no artist (Q16); folded
# (normalize), so "[unknown]" and "VARIOUS" are these. "Traditional" and
# "Anonymous" are kept: they say something true, and MusicBrainz credits
# works so.
_PLACEHOLDERS = frozenset({"various", "various composers", "unknown"})

# Derives serialise: two writers (a scan, an HQPlayer sync) deriving one
# track from their own snapshots would each delete what it saw and insert
# its rows — the second's insert meeting the first's. A transaction that
# derives takes the lock FIRST (lock_credits), before any row it writes:
# taken at the derive, after a batch's inserts, it closes a cycle with a
# writer that holds it and waits on one of those rows.
CREDITS_LOCK_KEY = 0x636D7073  # "cmps"


# What keeps an artist row a derive's sweep would otherwise remove: a fact
# about it beyond the credits that named it — an MBID, a refuted binding, a
# Last.fm similar edge, a compound's membership (canon.split's member rows),
# the owner's word on his photo
_KNOWN_BEYOND_CREDITS = f"""{ARTIST_PHOTO_NOT_HIS.format(a='a')}
              AND NOT EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = a.id)
              AND NOT EXISTS (SELECT 1 FROM mb_refuted_bindings rb WHERE rb.artist_id = a.id)
              AND NOT EXISTS (SELECT 1 FROM similar_artists sa
                              WHERE sa.artist_id = a.id OR sa.similar_artist_id = a.id)
              AND NOT EXISTS (SELECT 1 FROM artist_members m
                              WHERE m.compound_artist_id = a.id OR m.member_artist_id = a.id)"""


def lock_credits(db: Session) -> None:
    """Take the derives' lock for the rest of this transaction (re-entrant
    in a session); call it at the start of every transaction that will
    derive.

    It is also what keeps a removal of files (the prune, the cue supersede,
    an HQPlayer library's forget) from judging a track an orphan while an
    import batch of either sink holds a copy of it uncommitted: each batch
    and each removal holds it, so a removal judges only between batches —
    judged before a batch's commit, the track's cascade took the copy the
    batch had just added (B-67)."""
    db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": CREDITS_LOCK_KEY})


# artists.name is VARCHAR(500): a longer "name" is no artist's (a tag that
# pasted liner notes), and minting it would fail the derive of every track
# its batch holds.
NAME_MAX = 500


def _is_name(name: str) -> bool:
    return bool(name) and normalize(name) not in _PLACEHOLDERS


def split_names(values: Iterable[str]) -> List[str]:
    """The names a composer tag's values hold, in order, each once, no
    placeholder among them; a comma list stays one value until the derive
    names it (_names_of)."""
    out: List[str] = []
    for value in values:
        for name in _JOINERS.split(value):
            name = name.strip()
            if _is_name(name) and name not in out:
                out.append(name)
    return out


def _turned(name: str):
    """'Bach, Johann Sebastian' → 'Johann Sebastian Bach'; None unless the
    name has exactly one comma with a word on each side."""
    parts = name.split(",")
    if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
        return None
    return f"{parts[1].strip()} {parts[0].strip()}"


def _dump_node(db: Session) -> bool:
    return db.execute(text(
        "SELECT 1 FROM user_settings WHERE key = 'musicbrainz.db_version'")).first() is not None


def _named_by_mb(db: Session, written: Set[str]) -> Dict[str, str]:
    """{written: MusicBrainz's name} for the one-comma names the MB rows this
    node holds say are an artist's sort form: an MB artist named as the name
    turned around whose sort name is the name (both case- and accent-folded,
    f_unaccent), and only one such name. The dump's rows or a slice's alike
    — a slice brings the composer's row wherever MB's artist credits of an
    engaged artist name him: a row held is evidence however it came, and a
    namesake a partial set lacks writes the same name."""
    pairs = [(w, t) for w in written for t in [_turned(w)] if t]
    if not pairs:
        return {}
    rows = db.execute(text("""
        SELECT w.v, min(a.name) AS name
          FROM unnest(CAST(:v AS text[]), CAST(:t AS text[])) AS w(v, t)
          JOIN mb_artist a ON f_unaccent(a.name) = f_unaccent(w.t)
                          AND f_unaccent(a.sort_name) = f_unaccent(w.v)
         GROUP BY w.v
        HAVING count(DISTINCT a.name) = 1"""),
        {"v": [w for w, _ in pairs], "t": [t for _, t in pairs]}).fetchall()
    return {r.v: r.name for r in rows}


# An artist this node knows by the name `w.v` (identity `w.i`): an artists
# row of that identity (the UUID v5 rule, or the name itself — a canon
# rename keeps the id) that something besides a composer credit holds — a
# performer here, an MBID's, an owned album's MusicBrainz credit, the
# phantom layer's (an artist Last.fm named as another's similar). A
# composer row an earlier derive minted, or turned a value to, is no
# evidence of itself — nor are the similar edges its own page fetched (an
# edge FROM it), which the owner's look at the row made, not a catalogue.
_KNOWN_ARTIST = """EXISTS (SELECT 1 FROM artists a
                    WHERE (a.id = w.i OR a.name = w.v)
                      AND (EXISTS (SELECT 1 FROM track_artists ta WHERE ta.artist_id = a.id)
                           OR EXISTS (SELECT 1 FROM album_artists aa WHERE aa.artist_id = a.id)
                           OR EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = a.id)
                           OR EXISTS (SELECT 1 FROM similar_artists sa WHERE sa.similar_artist_id = a.id)
                           OR EXISTS (SELECT 1 FROM album_credits ac WHERE ac.artist_id = a.id)))"""


def _known_whole(db: Session, values: Set[str]) -> Set[str]:
    """The comma values that name an artist this node knows whole (Q15,
    _KNOWN_ARTIST), or an MB artist's name or sort name among the rows the
    node holds, the dump's or a slice's, folded as MB's naming folds
    (f_unaccent)."""
    if not values:
        return set()
    vs = sorted(values)
    return set(db.execute(text(f"""
        SELECT w.v FROM unnest(CAST(:v AS text[]), CAST(:i AS uuid[])) AS w(v, i)
         WHERE {_KNOWN_ARTIST}
            OR EXISTS (SELECT 1 FROM mb_artist m WHERE f_unaccent(m.name) = f_unaccent(w.v))
            OR EXISTS (SELECT 1 FROM mb_artist m WHERE f_unaccent(m.sort_name) = f_unaccent(w.v))"""),
        {"v": vs, "i": [str(artist_uuid(v)) for v in vs]}).scalars())


def _known_turned(db: Session, values: Set[str]) -> Dict[str, str]:
    """{value: its turned name} for the one-comma values whose turned name
    ("Bach, Johann Sebastian" → "Johann Sebastian Bach") is an artist this
    node knows (_KNOWN_ARTIST) or a name another file writes as its composer,
    on any node (COMPOSER-SORT-1 §4.1): the person is here under his own
    name, and the inverted value would make him a second row. A list turned
    names nobody ("Loewe, Lerner" → "Lerner Loewe"). Neither evidence is the
    value's own credit: the files' written names are read, never the rows a
    derive made, so a turn that loses its evidence reads as written again."""
    pairs = sorted((v, t) for v in values for t in [_turned(v)] if t)
    if not pairs:
        return {}
    ts = [t for _v, t in pairs]
    known = set(db.execute(text(f"""
        SELECT w.v FROM unnest(CAST(:v AS text[]), CAST(:i AS uuid[])) AS w(v, i)
         WHERE {_KNOWN_ARTIST}
        UNION
        SELECT n FROM (SELECT raw_composers FROM media_files WHERE raw_composers && CAST(:v AS text[])
                       UNION ALL
                       SELECT raw_composers FROM hqp_library_files
                        WHERE raw_composers && CAST(:v AS text[])) f,
                      unnest(f.raw_composers) n
         WHERE n = ANY(CAST(:v AS text[]))"""),
        {"v": ts, "i": [str(artist_uuid(t)) for t in ts]}).scalars())
    return {v: t for v, t in pairs if t in known}


def _last_part(value: str) -> str:
    """A comma value's last part, an Oxford comma's joiner taken off."""
    last = _LIST_COMMA.split(value)[-1].strip()
    m = _OXFORD_JOINER.match(last)
    return last[m.end():] if m else last


def _parts(value: str, known: Set[str] = frozenset()) -> List[str]:
    """A comma value's parts: the last one split at its "&" / "and" unless
    it is `known` whole, a generational suffix or a title joined to the part
    before it."""
    split = [p.strip() for p in _LIST_COMMA.split(value)]
    last = _last_part(value)
    split[-1:] = [last] if last in known else [p.strip() for p in _LAST_JOINER.split(last)]
    parts: List[str] = []
    for p in split:
        if parts and _SUFFIX.fullmatch(p):
            parts[-1] = f"{parts[-1]}, {p}"
        else:
            parts.append(p)
    return parts


def _inverted_shape(parts: List[str]) -> bool:
    """Two parts, the first one surname of a spaced script — one word, or
    words a lower-case particle begins ("de Falla") — neither a word no given
    name is: "Debussy, Claude" or "Loewe, Lerner", which no shape tells
    apart."""
    return (len(parts) == 2
            and (not re.search(r"\s", parts[0]) or parts[0].split()[0] in _PARTICLES)
            and not _UNSPACED_SCRIPT.search(parts[0])
            and not {normalize(p) for p in parts} & _LIST_WORDS)


def _names_of(db: Session, written: Set[str]) -> Dict[str, List[str]]:
    """{written value: the names it stands for, in order}: a one-comma name
    the MB rows held turn takes MB's name; a one-comma value whose turned
    name the node knows is that name (_known_turned); a comma value the node
    knows whole is that one name; any other comma value is a list of its parts
    (Q15) — except a two-part value whose first part is one surname on a
    node without the dump, which is one name as written: there MB's silence
    says nothing, and a list kept whole shows the file's own text where a
    split would invent two names ("Debussy" and "Claude"). On a dump node
    that silence is evidence, and such a value is a list (LIBRARY-FIXES-1 §9
    Q1). A name too long for artists.name is no artist's (a tag that pasted
    liner notes) and names nobody."""
    dump = _dump_node(db)
    named = _named_by_mb(db, written)
    lists = {w for w in written if w not in named and _LIST_COMMA.search(w)}
    # the person under his own name before the inverted string: an MB sort
    # name MB cannot turn ("Sakamoto, Ryuichi" beside a name in its own
    # script) or a row of the inverted string is the same person twice
    turned = _known_turned(db, lists)
    whole = _known_whole(db, lists - set(turned))
    lasts = {_last_part(w) for w in lists - whole - set(turned)}
    known_lasts = _known_whole(db, {p for p in lasts if _LAST_JOINER.search(p)})
    parts_of = {w: _parts(w, known_lasts) for w in lists - whole - set(turned)}
    out: Dict[str, List[str]] = {}
    for w in written:
        if w in named:
            names = [named[w]]
        elif w in turned:
            names = [turned[w]]
        elif (w in parts_of and not dump and len(w) <= NAME_MAX
              and _inverted_shape(parts_of[w]) and all(_is_name(p) for p in parts_of[w])):
            names = [w]
        elif w in parts_of:
            # a placeholder among the parts ("Traditional, Unknown") names
            # nobody, and the rest are the list
            names = [n for n in parts_of[w] if _is_name(n)]
        else:
            names = [w]
        out[w] = [n for n in dict.fromkeys(names) if len(n) <= NAME_MAX]
    return out


def derive_composers(db: Session, track_ids: Iterable, *, sweep: bool = True) -> Set[str]:
    """Rewrite the tag composer credits of `track_ids` from their owned
    files' `raw_composers`, best copy first (best_rip_order), then the order
    within the file. A file not yet read by this reader (NULL) contributes
    nothing, and a track none of whose owned files is read keeps its rows —
    no file left included: the credit is of the music (Q5). A name is the
    artist of the existing UUID v5 rule, so a composer who performs is one
    row, unless a credit of the track was written from it, whose artist —
    the canon's since — it keeps (_plan); a written one-comma name takes
    MusicBrainz's name where the MB rows held say so, or the name the node
    knows turned, and a comma list is its writers unless the node knows it
    whole (_names_of).
    Returns the artists a credit of these tracks named before and names no
    longer; with `sweep`, those no other row names are deleted (Q3: a
    corrected tag leaves no orphan) — a caller that sweeps them itself (a
    confirmed prune, counting what it removes) passes False.

    A derive that fails (a race no lock covers) rolls back alone — the batch
    it rides keeps its files, and the files keep what they read — and its
    tracks wait in credits_due, logged with them. Each derive then also takes
    a few tracks that waited (DUE_RETRY_AFTER at least), each in a
    savepoint of its own and swept: one that keeps failing stays alone and
    is tried again at that pace, never failing another's derive. A track that
    waited has its featured credits derived too, whichever of the two derives
    left it there (derive_featured): its row says that one failed, not which."""
    lock_credits(db)
    tids = sorted({str(t) for t in track_ids})
    dropped = _derive_alone(db, tids, sweep) if tids else set()
    # none of `tids` is among them: each has just left credits_due, or
    # entered it again at now()
    for (due,) in db.execute(text("""
            SELECT track_id::text FROM credits_due
             WHERE failed_at < now() - CAST(:after AS interval)
             ORDER BY failed_at LIMIT :n"""),
            {"after": DUE_RETRY_AFTER, "n": DUE_PER_DERIVE}).fetchall():
        _derive_alone(db, [due], True)
    return dropped


# A track whose derive failed is taken again by a later derive once this
# long has passed, a few at a time: a failure that persists costs one
# derive and one logged error per track at this pace, never a batch.
DUE_RETRY_AFTER = "10 minutes"
DUE_PER_DERIVE = 20


def derive_left(db: Session, track_ids: Iterable, *, sweep: bool = True, ask: bool = True) -> None:
    """Every credit of the tracks a removal took files from, by the files left
    (none: derive_composers keeps the composers, derive_featured lets a tag's
    guests go). `ask` as derive_featured's."""
    tids = {str(t) for t in track_ids}
    derive_composers(db, tids, sweep=sweep)
    derive_featured(db, tids, sweep=sweep, ask=ask)


def _taken(db: Session, part: List[str]) -> List[str]:
    """Those of `part` that waited in credits_due, taken out of it."""
    return sorted(db.execute(text(
        "DELETE FROM credits_due WHERE track_id = ANY(CAST(:t AS uuid[])) RETURNING track_id::text"),
        {"t": part}).scalars())


def _to_due(db: Session, tids: List[str]) -> None:
    """`tids`, whose derive failed, wait in credits_due for a later one: in a
    savepoint of its own, the tracks key-locked — one a writer that takes no
    credits lock deleted meanwhile is skipped, and nothing here can fail the
    transaction the derive rides."""
    with db.begin_nested():
        for part in id_batches(tids):
            db.execute(text("""
                INSERT INTO credits_due (track_id)
                SELECT id FROM tracks WHERE id = ANY(CAST(:t AS uuid[])) FOR KEY SHARE
                ON CONFLICT (track_id) DO UPDATE SET failed_at = now()"""), {"t": part})


def _derive_alone(db: Session, tids: List[str], sweep: bool) -> Set[str]:
    # The tracks are written id_batches at a time and the sweep follows them
    # all: an artist one part's tracks no longer name, which a later part's
    # still name before its own write, is judged once every part is written,
    # as a derive of the whole set judges it.
    try:
        with db.begin_nested():
            before: Set[str] = set()
            after: Set[str] = set()
            waited: List[str] = []
            for part in id_batches(tids):
                waited += _taken(db, part)
                _derive(db, part, before, after)
            dropped = before - after
            if sweep:
                _sweep(db, dropped)
    except Exception:
        logger.error("composer credits: the derive of %d track(s) failed; a later derive takes "
                     "them again: %s", len(tids), tids[:20], exc_info=True)
        _to_due(db, tids)
        return set()
    if waited:
        # in savepoints of its own: a guest's failure costs no composer
        derive_featured(db, waited, sweep=sweep)
    return dropped


def _plan(db: Session, tids: List[str]):
    """What a derive of `tids` would write: ({track: [(artist id, the name
    that named it)] in position order}, {artist id to mint: name}), or None
    when no owned file of them is read.

    A name is compared raw against raw, as a re-read compares a file's tags
    (scanner.reread_metadata): a credit of the track written from a name of
    the same identity keeps its artist, whatever the canon renamed or merged
    that artist into since (track_credits.written; COMPOSER-SORT-1 §4.3) —
    resolved again, the tag's spelling would be minted beside the canon's
    row. A name no credit of the track was written from is the row holding
    it (artists.name is UNIQUE: a canon rename keeps the id), else the
    artist of the UUID v5 rule."""
    # the best copy first, as best_rip_order ranks rips; a copy here before
    # the HQPlayer's of the same quality, ids last (two tables' serials)
    files = db.execute(text("""
        SELECT f.track_id::text AS track_id, f.raw_composers
          FROM (SELECT track_id, raw_composers, is_lossless, sample_rate, bit_depth, id, 0 AS at_hqp
                  FROM media_files
                 WHERE track_id = ANY(CAST(:t AS uuid[])) AND raw_composers IS NOT NULL
                UNION ALL
                SELECT track_id, raw_composers, is_lossless, sample_rate, bit_depth, id, 1
                  FROM hqp_library_files
                 WHERE track_id = ANY(CAST(:t AS uuid[])) AND raw_composers IS NOT NULL) f
         ORDER BY f.track_id, f.is_lossless DESC NULLS LAST, f.sample_rate DESC NULLS LAST,
                  f.bit_depth DESC NULLS LAST, f.at_hqp, f.id"""), {"t": tids}).fetchall()
    if not files:
        return None
    names_of = _names_of(db, {w for f in files for w in f.raw_composers})
    names = {n for ns in names_of.values() for n in ns}
    held = dict(db.execute(text("SELECT name, id::text FROM artists WHERE name = ANY(:n)"),
                           {"n": sorted(names)}).fetchall())
    # two credits of one track written from names of one identity (a track
    # merge's copy beside the survivor's own): the first in position order,
    # and each name resolved below is that identity's for the rest of the
    # plan, so one derive writes them as one artist
    kept: Dict[tuple, str] = {}
    for r in db.execute(text("""
            SELECT track_id::text AS track_id, written, artist_id::text AS artist_id FROM track_credits
             WHERE track_id = ANY(CAST(:t AS uuid[])) AND role = 'composer' AND source = 'tag'
               AND written IS NOT NULL
             ORDER BY track_id, position"""), {"t": tids}):
        kept.setdefault((r.track_id, normalize(r.written)), r.artist_id)
    credits: Dict[str, List[tuple]] = {}
    mint: Dict[str, str] = {}
    for f in files:
        order = credits.setdefault(f.track_id, [])
        for w in f.raw_composers:
            for n in names_of[w]:
                key = (f.track_id, normalize(n))
                a = kept.get(key) or held.get(n)
                if a is None:
                    a = str(artist_uuid(n))
                    mint.setdefault(a, n)
                kept.setdefault(key, a)
                if a not in (i for i, _n in order):
                    order.append((a, n))
    return credits, mint


def _derive(db: Session, tids: List[str], before: Set[str], after: Set[str]) -> None:
    """The credits of `tids` written again, each with the name that named it
    (written); the artists they named go into `before`, those they name now
    into `after`."""
    plan = _plan(db, tids)
    if plan is None:
        return
    credits, mint = plan
    before.update(db.execute(text("""
        DELETE FROM track_credits
         WHERE track_id = ANY(CAST(:t AS uuid[])) AND role = 'composer' AND source = 'tag'
        RETURNING artist_id::text"""), {"t": list(credits)}).scalars())
    if mint:
        db.execute(text("""
            INSERT INTO artists (id, name, name_latin)
            SELECT * FROM unnest(CAST(:i AS uuid[]), CAST(:n AS text[]), CAST(:l AS text[]))
            ON CONFLICT DO NOTHING"""),
            {"i": list(mint), "n": list(mint.values()), "l": [latinize(n) for n in mint.values()]})
    rows = [(t, a, p, n) for t, order in credits.items() for p, (a, n) in enumerate(order)]
    if rows:
        db.execute(text("""
            INSERT INTO track_credits (track_id, role, artist_id, source, position, written)
            SELECT t, 'composer', a, 'tag', p, n
              FROM unnest(CAST(:t AS uuid[]), CAST(:a AS uuid[]), CAST(:p AS smallint[]),
                          CAST(:n AS text[])) AS x(t, a, p, n)"""),
            {"t": [r[0] for r in rows], "a": [r[1] for r in rows], "p": [r[2] for r in rows],
             "n": [r[3] for r in rows]})
    after.update(r[1] for r in rows)


def _sweep(db: Session, dropped: Set[str]) -> None:
    """The artists of `dropped` nothing names any more, removed. A derive
    is no confirmed act of the owner — it follows every re-read: it removes
    only what its own credit alone made, never a row an MBID or a Last.fm
    similar edge names (a stub the tag happened to name keeps its row, with
    its bio and its edges). Such a row holds no pair with another artist, so
    one part's removal never decides another's."""
    gone = 0
    for part in id_batches(sorted(dropped)):
        gone += db.execute(text(f"""
            DELETE FROM artists a WHERE a.id = ANY(CAST(:a AS uuid[])) AND {ARTIST_UNCREDITED.format(a='a')}
              AND {_KNOWN_BEYOND_CREDITS}"""), {"a": part}).rowcount
    if gone:
        logger.info("track credits: %d artist(s) no file names any more removed", gone)


def rederive_commas(db: Session) -> int:
    """When what the node knows of names changed — the dump loaded or
    deleted, slices landed or dropped (the canon run they wake), a release's
    rule (db_migrate's composer_commas_v1, v2, v3) — the tracks whose
    written comma value now reads otherwise are derived again: 'Bach,
    Johann Sebastian' takes MusicBrainz's name, a list it knows whole is one
    name, and back (§5.3). Only a comma track can change, and only one whose
    composers the rule would now name otherwise is touched — position by
    position the same artist (a credit keeps the artist the canon moved it
    to while its written name stands, _plan), or a name the same folded as
    the canon folds (f_unaccent, then the identity rule): a credit written
    before its name was kept (track_credits.written NULL) that the canon
    merged into a performer's spelling ("Bjork" into "Björk") is no change,
    where a derive would mint the tag's spelling again. A run after which
    nothing that matters arrived derives nothing. Returns how many tracks."""
    lock_credits(db)
    tids = [str(t) for t in db.execute(text("""
        SELECT DISTINCT f.track_id FROM (
            SELECT track_id, raw_composers FROM media_files WHERE raw_composers IS NOT NULL
            UNION ALL
            SELECT track_id, raw_composers FROM hqp_library_files WHERE raw_composers IS NOT NULL) f
         WHERE EXISTS (SELECT 1 FROM unnest(f.raw_composers) n WHERE n LIKE '%,%')""")).scalars()]
    # read part by part, every part before any derive: what each track's
    # composers would be is read off the node as it stood
    changed: List[str] = []
    for part in id_batches(sorted(tids)):
        judged = _judged(db, part)
        if judged is None:
            continue
        credits, stored, folded = judged
        changed += sorted(t for t, order in credits.items() if not _same(order, stored.get(t, []), folded))
    # one derive: it names its set a part at a time itself, and judges an
    # artist one part drops and a later one names again once
    if changed:
        derive_composers(db, changed)
    return len(changed)


def fill_written(db: Session) -> int:
    """Once (db_migrate's composer_commas_v3), the names the credits derived
    before track_credits.written were written from: on a track whose credits
    are, position by position, what a derive would write now (_same: the
    same artist, or a name the same folded — the canon's merge of an accent,
    "Bjork" on Björk's row), each credit takes the name the derive names it
    by, and so keeps its artist at the next re-read. A credit the canon moved
    otherwise ("J.S. Bach" onto Johann Sebastian Bach), or a track whose
    credits read otherwise, keeps NULL and resolves by name at its next
    derive. Returns how many credits."""
    lock_credits(db)
    tids = [str(t) for t in db.execute(text("""
        SELECT DISTINCT track_id FROM track_credits
         WHERE role = 'composer' AND source = 'tag' AND written IS NULL""")).scalars()]
    filled = 0
    for part in id_batches(sorted(tids)):
        judged = _judged(db, part)
        if judged is None:
            continue
        credits, stored, folded = judged
        rows = [(t, i, n) for t, order in credits.items() if _same(order, stored.get(t, []), folded)
                for (_a, n), (i, _s) in zip(order, stored.get(t, []))]
        if rows:
            filled += db.execute(text("""
                UPDATE track_credits tc SET written = x.n
                  FROM unnest(CAST(:t AS uuid[]), CAST(:a AS uuid[]), CAST(:n AS text[])) AS x(t, a, n)
                 WHERE tc.track_id = x.t AND tc.artist_id = x.a AND tc.role = 'composer'
                   AND tc.source = 'tag' AND tc.written IS NULL"""),
                {"t": [r[0] for r in rows], "a": [r[1] for r in rows], "n": [r[2] for r in rows]}).rowcount
    return filled


def _judged(db: Session, part: List[str]):
    """For the tracks of `part`: what a derive would write (_plan), what is
    stored ({track: [(artist id, its name)] in position order}) and every
    name of both folded as the canon folds — or None when no owned file of
    them is read."""
    plan = _plan(db, part)
    if plan is None:
        return None
    credits, _mint = plan
    stored = {r.track_id: list(zip(r.ids, r.names)) for r in db.execute(text("""
        SELECT tc.track_id::text AS track_id, array_agg(a.id::text ORDER BY tc.position) AS ids,
               array_agg(a.name ORDER BY tc.position) AS names
          FROM track_credits tc JOIN artists a ON a.id = tc.artist_id
         WHERE tc.track_id = ANY(CAST(:t AS uuid[])) AND tc.role = 'composer' AND tc.source = 'tag'
         GROUP BY tc.track_id"""), {"t": part})}
    spelt = sorted({n for order in credits.values() for _a, n in order}
                   | {n for row in stored.values() for _i, n in row})
    folded = {n: normalize(f) for n, f in db.execute(text(
        "SELECT n, f_unaccent(n) FROM unnest(CAST(:n AS text[])) AS n"), {"n": spelt})}
    return credits, stored, folded


def _same(order: List[tuple], row: List[tuple], folded: Dict[str, str]) -> bool:
    """Position by position the same artist, or a name the same folded."""
    return len(order) == len(row) and all(
        a == i or folded[n] == folded[s] for (a, n), (i, s) in zip(order, row))


# ─── The others on a track (TAG-CREDITS-2, B-539) ────────────────────────
#
# A track's first artist is its files' identity (canon.occurrence); whoever
# else plays on it is a featured credit, which this derive alone writes on an
# owned track: whom MusicBrainz credits the recording a file is bound to
# beside the file's artist, else whom the file's tag names after its first
# name, else whom its title's "(feat. X)" does — a name of the tag's or the
# title's shown here and never sent on. `track_artists.source` marks its rows:
# 'mb' where MusicBrainz's credit says so, 'tag' where a file alone does. A
# row with no source is the mint's (a slot's credit), a share's or an earlier
# release's, and stays another's to take off. No MBID is written: one makes
# the canon derive an artist's whole discography, and a guest must not.

# Names no artist is: MusicBrainz holds "His Orchestra" by accident.
_NOBODY = frozenset({"his orchestra", "orchestra"})
# ID3v1's artist field: a tag this long ends where the field did.
_ID3V1_ARTIST = 30

_OWNED_TEXTS_SQL = """
    SELECT DISTINCT f.track_id::text AS track, coalesce(nullif(f.raw_artist, ''), f.raw_album_artist) AS artist,
           f.raw_track_name AS title, f.recording_mbid::text AS rec
      FROM (SELECT track_id, raw_artist, raw_album_artist, raw_track_name, recording_mbid FROM media_files
             WHERE track_id = ANY(CAST(%(t)s AS uuid[]))
            UNION ALL
            SELECT track_id, raw_artist, raw_album_artist, raw_track_name, recording_mbid FROM hqp_library_files
             WHERE track_id = ANY(CAST(%(t)s AS uuid[]))) f
     ORDER BY 1, 2, 3, 4"""

_TRACK_CREDITS_SQL = """
    SELECT ta.track_id::text AS track, ta.artist_id::text AS artist, ta.role::text AS role,
           ta.source::text AS source, a.name,
           ARRAY(SELECT am.mbid::text FROM artist_mbids am
                  WHERE ta.role = 'primary' AND am.artist_id = a.id) AS mbids
      FROM track_artists ta JOIN artists a ON a.id = ta.artist_id
     WHERE ta.track_id = ANY(CAST(%(t)s AS uuid[]))
     ORDER BY 1, 2, 3"""

# A track's first artist is on it once. A featured row of his was written while
# the track had another first artist, or came with the credits of a track that
# had one: what made him the first here leaves it to the derive.
_OWN_AGAIN_SQL = """
    DELETE FROM track_artists g USING track_artists p
     WHERE g.track_id = ANY(CAST(:t AS uuid[])) AND g.role = 'featured'
       AND p.track_id = g.track_id AND p.artist_id = g.artist_id AND p.role = 'primary'
    RETURNING g.track_id::text"""

_RECS = "unnest(CAST(%(r)s AS uuid[])) AS x(rec)"

# The dump's credit of each recording; a gid MusicBrainz merged reads the
# recording it went into (B-265).
_DUMP_RECORDING_SQL = f"""
    SELECT x.rec::text AS rec, acn.name, COALESCE(acn.join_phrase, '') AS join_phrase,
           ma.gid::text AS mbid, ma.name AS mb_name
      FROM {_RECS}
      JOIN mb_recording r ON r.id = COALESCE(
           (SELECT r0.id FROM mb_recording r0 WHERE r0.gid = x.rec),
           (SELECT g.new_id FROM mb_recording_gid_redirect g WHERE g.gid = x.rec))
      JOIN mb_artist_credit_name acn ON acn.artist_credit = r.artist_credit
      JOIN mb_artist ma ON ma.id = acn.artist
     ORDER BY 1, acn.position"""

# MusicBrainz's answer for the recording, any age, as an album's credit is
# read (_read_credits); a merged one's under the recording it leads to.
_ANSWER_RECORDING_SQL = f"""
    SELECT x.rec::text AS rec, c.credited_as AS name, c.join_phrase, c.artist::text AS mbid,
           c.artist_name AS mb_name
      FROM {_RECS}
      JOIN mbws_answers an ON an.kind = 'recording' AND an.mbid = x.rec AND an.status <> 'unknown'
      JOIN mbws_credits c ON c.owner_kind = 'recording' AND c.owner = an.target
     ORDER BY 1, c.position"""

# What MusicBrainz must be asked: a recording with no answer, but where the
# slice credits it to one artist — it nominates no guest, so the answer would
# decide nothing (as a title the slice spells as the tag does is asked nothing,
# canon.occurrence recording_name): an owned library is asked its guests'
# recordings, not every one.
_UNANSWERED_RECORDING_SQL = f"""
    SELECT x.rec::text AS rec FROM {_RECS}
     WHERE NOT EXISTS (SELECT 1 FROM mbws_answers an WHERE an.kind = 'recording' AND an.mbid = x.rec)
       AND NOT EXISTS (SELECT 1 FROM mb_recording r JOIN mb_artist_credit ac ON ac.id = r.artist_credit
                        WHERE r.gid = x.rec AND ac.artist_count = 1)"""


def _key(name: str) -> str:
    """A name as two writings of one person are compared inside one credit:
    its letters and digits (norm_key), a name of marks alone its own text."""
    return norm_key(name) or name_key(name)


def _within(name: str, text: str) -> bool:
    """Whether `text` holds the name as whole words, case and accents aside."""
    return f" {name_key(name)} " in f" {name_key(text)} "


class _Guest(NamedTuple):
    mbid: Optional[str]     # MusicBrainz's artist, where the evidence names exactly one
    name: str               # as credited, or as the tag spells it
    mb_name: str            # MusicBrainz's name for him, else the same
    source: str             # 'mb', or 'tag' (the title too)


class _Said(NamedTuple):
    """What the owned files of some tracks say of who else is on them."""
    guests: Dict[str, List[_Guest]]     # track → every guest a file of it names; [] none; a waiting track absent
    spoken: Set[str]                    # the tracks MusicBrainz credits to a file's artist and others
    texts: Dict[str, Set[str]]          # track → what its files write: their artist tags and titles, and the
                                        # names MusicBrainz credits their recordings to


def derive_featured(db: Session, track_ids: Iterable, read=None, waiting: Optional[Dict[str, set]] = None,
                    *, sweep: bool = True, ask: bool = True) -> Dict[str, int]:
    """Rewrite who else is on each of `track_ids` by its owned files (_said):
    the rows a file names written or taken over (`source`), the derive's own
    rows none names any more let go — a row a slot of the track still names is
    the mint's again (source NULL), any other leaves, swept with `sweep` as a
    composer is. Never a row with no source that no file names — but the
    track's own first artist's, whoever wrote it (_OWN_AGAIN_SQL). A track no
    owned file is on keeps MusicBrainz's word as the mint would have written
    it, and no tag's. Idempotent: a second run writes nothing.

    `read` is the settle's reading of names (canon.occurrence._ArtistReading)
    and `waiting` its {artist: MusicBrainz's answers awaited}, which it asks
    for itself; without them the derive reads and asks on its own. On a node
    fed by slices a track one of whose files needs an answer that is not here
    (_UNANSWERED_RECORDING_SQL, or the reading's own) keeps its rows until the
    answer's wake.

    `ask` False asks MusicBrainz nothing: a removal's plan, rolled back.

    A track whose derive fails rolls back alone and waits in credits_due, as
    the composers' does; one that waited there has its composers derived too.
    Returns the counts."""
    from canon.occurrence import _ArtistReading
    st = {"written": 0, "let_go": 0, "tracks": 0}
    tids = sorted({str(t) for t in track_ids})
    if not tids:
        return st
    # the credits' lock before the read: the order every writer of credits takes
    lock_credits(db)
    own_reading = read is None
    read = read or _ArtistReading(db)
    waiting = waiting if waiting is not None else defaultdict(set)
    before: Set[str] = set()
    after: Set[str] = set()
    waited: List[str] = []

    def derive(some: List[str]) -> None:
        with db.begin_nested():
            taken = _taken(db, some)
            done, dropped, written = _derive_guests(db, some, read, waiting)
        waited.extend(taken)
        before.update(dropped)
        after.update(written)
        for k, n in done.items():
            st[k] += n

    failed, why = [], None
    for part in id_batches(tids):
        try:
            derive(part)
        except Exception:
            logger.warning("featured credits: %d track(s) failed together, each is derived alone",
                           len(part), exc_info=True)
            for t in part:
                try:
                    derive([t])
                except Exception as e:
                    failed.append(t)
                    why = e
    if failed:
        logger.error("featured credits: the derive of %d track(s) failed; a later derive takes "
                     "them again: %s", len(failed), failed[:20], exc_info=why)
        _to_due(db, failed)
    if waited:
        _derive_alone(db, waited, sweep)
    if own_reading and ask:
        _ask(read, waiting)
    if sweep:
        try:
            with db.begin_nested():
                _sweep(db, before - after)
        except Exception:
            # the credits stand; an artist nothing names stays a row
            logger.error("featured credits: %d artist(s) no file names any more were not removed",
                         len(before - after), exc_info=True)
    if st["tracks"]:
        logger.info("who else is on a track, by its files: %s", st)
    return st


def _ask(read, waiting: Dict[str, set]) -> None:
    from canon.occurrence import _ask_musicbrainz
    _ask_musicbrainz(read.asks, waiting)


def _dict_cursor(db: Session):
    """A cursor of dict rows on the session's own transaction."""
    return db.connection().connection.driver_connection.cursor(cursor_factory=RealDictCursor)


def _said(cur, tids: List[str], held: Dict[str, List[dict]], read, waiting: Dict[str, set]) -> _Said:
    """Who else is on `tids` by their owned files (`held`: their credits as
    they stand). Each file names its own, a track all its files' (_named_by)."""
    from canon.occurrence import _Wait
    files = defaultdict(list)
    for f in _rows(cur, _OWNED_TEXTS_SQL, {"t": tids}):
        files[f["track"]].append(f)
    recs = sorted({f["rec"] for fs in files.values() for f in fs if f["rec"]})
    credits: Dict[str, List[dict]] = defaultdict(list)
    for c in _rows(cur, _ANSWER_RECORDING_SQL if read.checked else _DUMP_RECORDING_SQL, {"r": recs}) if recs else []:
        credits[c["rec"]].append(c)
    unanswered = ({r["rec"] for r in _rows(cur, _UNANSWERED_RECORDING_SQL, {"r": recs})}
                  if recs and read.checked else set())
    out = _Said({}, set(), defaultdict(set))
    for t in tids:
        firsts = [c for c in held.get(t, ()) if c["role"] == "primary"]
        guests: List[_Guest] = []
        asks, waits = set(), False
        for f in files.get(t, ()):
            credit = credits.get(f["rec"], [])
            out.texts[t] |= {f["artist"] or "", f["title"] or ""} | {n for c in credit for n in (c["name"], c["mb_name"])}
            if f["rec"] in unanswered:
                asks.add(("recording", f["rec"]))
            read.call_asks = set()
            try:
                speaks, named = _named_by(f, credit, firsts, read)
            except _Wait:
                waits = True
                asks |= read.call_asks
            else:
                guests += named
                if speaks:
                    out.spoken.add(t)
        if waits or asks:
            read.asks |= asks
            for c in firsts[:1]:
                waiting[c["artist"]] |= asks
        else:
            out.guests[t] = guests
    return out


def _named_by(f: dict, credit: List[dict], firsts: List[dict], read) -> Tuple[bool, List[_Guest]]:
    """Whether MusicBrainz credits the file's recording to the file's artist
    and others, and whom the file names beside its artist:

    1. MusicBrainz's others, where it so speaks — the file's artist by an MBID
       or a name of the track's first artist, or as the tag's own name is known
       to MusicBrainz; or all of its names, where the track's artist is one row
       of several of them ("Lauge & Baba Gnohm") — and a name of the tag's that
       exactly one artist of MusicBrainz's bears and its credit lacks (Q4).
    2. Where that is nobody — no recording, a credit to the artist alone, a
       credit to others without him (a composer as the artist, a DJ mix) — the
       tag's names after its first.
    3. Where that is nobody too, the title's "(feat. X)", MusicBrainz's names
       alone (Q3).

    Never the file's own artist, a composer MusicBrainz writes before its ";",
    a special-purpose artist, a name no artist is (_NOBODY), nor the last name
    of a tag cut at ID3v1's 30 characters that MusicBrainz does not know."""
    tag, title = f["artist"] or "", f["title"] or ""
    after = read.named_after(tag) if tag else []
    keys = {_key(c["name"]) for c in firsts}
    gids = {g for c in firsts for g in c["mbids"]}

    def borne(m: dict, keys: Set[str], gids: Iterable[str]) -> bool:
        return m["mbid"] in gids or not keys.isdisjoint((_key(m["name"]), _key(m["mb_name"])))

    own = {i for i, m in enumerate(credit) if borne(m, keys, gids)}
    several = False
    if len(credit) > 1 and not own:
        head = read.head(tag) if tag else None
        if head is not None:
            keys |= {_key(head.spelt), _key(head.name)}
            gids |= head.gids
            own = {i for i, m in enumerate(credit) if borne(m, keys, gids)}
        several = not own and any(sum(_within(m["name"], c["name"]) or _within(m["mb_name"], c["name"])
                                      for m in credit) > 1 for c in firsts)
    speaks = len(credit) > 1 and (bool(own) or several)
    # MusicBrainz's ";" ends a classical credit's composers
    composed = next((i for i, m in enumerate(credit) if ";" in m["join_phrase"]), -1)
    composers = [m for i, m in enumerate(credit) if i <= composed and i not in own]

    def someone(n) -> bool:
        """A name of the tag's or the title's that is another performer."""
        return not (name_key(n.spelt) in _NOBODY or not _is_name(n.spelt) or any(map(_special, n.gids))
                    or _key(n.spelt) in keys or _key(n.name) in keys or n.gids and n.gids <= gids
                    or any(borne(m, {_key(n.spelt)}, n.gids) for m in composers))

    def of(names) -> List[_Guest]:
        return [_Guest(next(iter(n.gids)) if len(n.gids) == 1 else None, n.spelt, n.name, "tag")
                for n in names if len(n.spelt) <= NAME_MAX]

    if speaks:
        guests = [_Guest(m["mbid"], m["name"], m["mb_name"], "mb") for i, m in enumerate(credit)
                  if i not in own and i > composed and not _special(m["mbid"]) and name_key(m["mb_name"]) not in _NOBODY]
        guests += of(n for n in after if len(n.gids) == 1 and someone(n)
                     and not any(borne(m, {_key(n.spelt)}, n.gids) for m in credit))
        if guests:
            return speaks, guests
    if len(tag) == _ID3V1_ARTIST and after and not after[-1].gids:
        after = after[:-1]
    return speaks, of(filter(someone, after)) or of(filter(someone, read.title_guests(title)))


def _derive_guests(db: Session, part: List[str], read,
                   waiting: Dict[str, set]) -> Tuple[Dict[str, int], Set[str], Set[str]]:
    """derive_featured's write for one part: the counts, the artists of the
    rows it took off, those of the rows it wrote. A guest only a file's tag
    names whom a slot of the track names too is MusicBrainz's word ('mb': it
    travels); where a slot's key is not held, a row there keeps the source it
    stands with."""
    # before the read, and of a track that waits for MusicBrainz's answer too:
    # no answer makes him his own guest
    again = db.execute(text(_OWN_AGAIN_SQL), {"t": part}).scalars().all()
    with _dict_cursor(db) as cur:
        held: Dict[str, List[dict]] = defaultdict(list)
        for c in _rows(cur, _TRACK_CREDITS_SQL, {"t": part}):
            held[c["track"]].append(c)
        said = _said(cur, part, held, read, waiting)
        # one row a track and artist of MusicBrainz's, whichever file or
        # credited name gave it: another file's tag may write the credited one
        rows: Dict[tuple, dict] = {}
        for t, guests in said.guests.items():
            credited = {_key(n) for g in guests if g.source == "mb" for n in (g.name, g.mb_name)}
            for g in sorted(guests, key=lambda g: (g.source != "mb", g.name)):
                if g.source == "mb" or credited.isdisjoint((_key(g.name), _key(g.mb_name))):
                    rows.setdefault((t, g.mbid or _key(g.name)), {**g._asdict(), "track_id": t})
        # never by a row an earlier derive wrote off a tag: what a track
        # reads is its files' word, not what they were read as before
        _resolve(cur, list(rows.values()),
                 {t: {c["artist"]: c["name"] for c in cs if c["source"] != "tag"} for t, cs in held.items()},
                 mint=True, of="track_id",
                 beside={t: [c["name"] for c in cs if c["role"] == "primary"] for t, cs in held.items()})
    named: Dict[str, Dict[str, str]] = {t: {} for t in said.guests}
    for r in rows.values():
        firsts = {c["artist"] for c in held.get(r["track_id"], ()) if c["role"] == "primary"}
        if r["artist_id"] and r["artist_id"] not in firsts:
            # 'mb' where both evidences name him
            was = named[r["track_id"]].get(r["artist_id"])
            named[r["track_id"]][r["artist_id"]] = "mb" if "mb" in (was, r["source"]) else "tag"
    tagged = sorted(t for t, now in named.items() if "tag" in now.values())
    slots, unkeyed = slot_guests(db, tagged)
    write, let_go = [], []
    for t, now in named.items():
        stood = {c["artist"]: c["source"] for c in held.get(t, ()) if c["role"] == "featured"}
        for a in [a for a, s in now.items() if s == "tag"]:
            if a in slots[t]:
                now[a] = "mb"
            elif t in unkeyed:
                now[a] = stood.get(a, "tag")
        write += [(t, a, s) for a, s in now.items() if stood.get(a, "") != s]
        let_go += [(t, a, s) for a, s in stood.items() if s and a not in now]
    if write:
        db.execute(text("""
            INSERT INTO track_artists (track_id, artist_id, role, source)
            SELECT t, a, 'featured', s
              FROM unnest(CAST(:t AS uuid[]), CAST(:a AS uuid[]), CAST(:s AS track_credit_source[])) AS x(t, a, s)
            ON CONFLICT (track_id, role, artist_id) DO UPDATE SET source = EXCLUDED.source"""),
            {"t": [w[0] for w in write], "a": [w[1] for w in write], "s": [w[2] for w in write]})
    dropped = _let_go(db, let_go) if let_go else set()
    return ({"written": len(write), "let_go": len(again) + len(let_go),
             "tracks": len({*again, *(r[0] for r in write + let_go)})},
            dropped, {w[1] for w in write})


def _let_go(db: Session, rows: List[tuple]) -> Set[str]:
    """The derive's rows [(track, artist, source)] no owned file names any
    more: one a slot of the track names is the mint's again, and so is
    MusicBrainz's word where that cannot be told — on a track no file is on,
    or one a slot of which this node holds no key for —; any other goes.
    Returns the artists of those gone."""
    tracks = sorted({t for t, _a, _s in rows})
    slots, unkeyed = slot_guests(db, tracks)
    owned = set(db.execute(text("SELECT DISTINCT track_id::text FROM owned_files "
                                "WHERE track_id = ANY(CAST(:t AS uuid[]))"), {"t": tracks}).scalars())
    kept = {(t, a) for t, a, s in rows
            if a in slots[t] or s == "mb" and (t in unkeyed or t not in owned)}
    for sql, some in (("UPDATE track_artists ta SET source = NULL FROM", kept),
                      ("DELETE FROM track_artists ta USING", {(t, a) for t, a, _s in rows} - kept)):
        if some:
            db.execute(text(f"""
                {sql} unnest(CAST(:t AS uuid[]), CAST(:a AS uuid[])) AS x(track_id, artist_id)
                 WHERE ta.track_id = x.track_id AND ta.artist_id = x.artist_id AND ta.role = 'featured'"""),
                {"t": [t for t, _a in sorted(some)], "a": [a for _t, a in sorted(some)]})
    return {a for t, a, _s in rows if (t, a) not in kept}


def slot_guests(db: Session, tracks: List[str]) -> Tuple[Dict[str, Set[str]], Set[str]]:
    """{track: the artists MusicBrainz's credit of a slot of it names after its
    head} (the mint's keys, discography.held_slot_keys), and the tracks a slot
    of which this node holds no key for."""
    from discography import held_slot_keys
    keys: Dict[str, dict] = {}
    named: Dict[str, Set[str]] = defaultdict(set)
    unkeyed: Set[str] = set()
    for part in id_batches(tracks):
        for r in db.execute(text("""
                SELECT track_id::text AS track, album_id::text AS album, disc, position
                  FROM album_tracks WHERE track_id = ANY(CAST(:t AS uuid[])) ORDER BY 1, 2, 3, 4"""),
                {"t": part}).all():
            if r.album not in keys:
                keys[r.album] = held_slot_keys(r.album, db) or {}
            key = keys[r.album].get((r.disc, r.position))
            if key is None:
                unkeyed.add(r.track)
            else:
                named[r.track] |= {fid for fid, _name in key["featured"]}
    return named, unkeyed


def drop_unnamed_featured(db: Session, read) -> Dict[str, int]:
    """Once (db_migrate's featured_credits_v1, after derive_featured ran over
    every owned track): the featured credits with no source an owned track
    still holds, which no derive judges, taken off where nothing bears them
    out (TAG-CREDITS-1 Q9, the owner's yes for that named step; its first
    artist, featured on it again, the derive took off):
    - `contradicted`: a piece of an act MusicBrainz knows whole
      (canon.occurrence.settle_featured, over every track);
    - `spoken`: beside MusicBrainz's credit of the file's artist and others,
      which names the people otherwise ("Yuki Numata" beside "Yuki Numata
      Resnick");
    - `nobody`: in no tag, title, credit or slot of the track.
    What a slot of the track names stays the mint's, and what a file's text
    names where MusicBrainz names no guest stays ("Bobby Womack" of "Gabor
    Szabo & Bobby Womack"): no rule tells a right one from a scrap there. A
    track that waits for MusicBrainz's answer or in credits_due, or a slot of
    which this node holds no key for, keeps its rows. Returns the counts, the
    kept too."""
    from canon.occurrence import settle_featured
    lock_credits(db)
    unsourced = text("""
        SELECT ta.track_id::text AS track, ta.artist_id::text AS artist, a.name
          FROM track_artists ta JOIN artists a ON a.id = ta.artist_id
         WHERE ta.role = 'featured' AND ta.source IS NULL
           AND EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = ta.track_id)
           AND NOT EXISTS (SELECT 1 FROM credits_due d WHERE d.track_id = ta.track_id)
         ORDER BY 1, 2""")
    st = {"contradicted": settle_featured(db, {r.track for r in db.execute(unsourced)}, read),
          "spoken": 0, "nobody": 0, "kept_waiting": 0, "kept_slot": 0, "kept_unkeyed": 0, "kept_text": 0}
    rows = db.execute(unsourced).all()
    on = defaultdict(list)
    for r in rows:
        on[r.track].append(r)
    waiting: Dict[str, set] = defaultdict(set)
    gone = []
    for part in id_batches(sorted(on)):
        with _dict_cursor(db) as cur:
            held = defaultdict(list)
            for c in _rows(cur, _TRACK_CREDITS_SQL, {"t": part}):
                held[c["track"]].append(c)
            said = _said(cur, part, held, read, waiting)
        slots, unkeyed = slot_guests(db, part)
        for r in (r for t in part for r in on[t]):
            why = ("kept_waiting" if r.track not in said.guests
                   else "kept_slot" if r.artist in slots[r.track]
                   else "kept_unkeyed" if r.track in unkeyed
                   else "spoken" if r.track in said.spoken
                   else "kept_text" if any(_within(r.name, x) for x in said.texts[r.track])
                   else "nobody")
            st[why] += 1
            if why in ("spoken", "nobody"):
                gone.append(r)
    if gone:
        db.execute(text("""
            DELETE FROM track_artists ta
             USING unnest(CAST(:t AS uuid[]), CAST(:a AS uuid[])) AS x(track_id, artist_id)
             WHERE ta.track_id = x.track_id AND ta.artist_id = x.artist_id AND ta.role = 'featured'"""),
                   {"t": [r.track for r in gone], "a": [r.artist for r in gone]})
    return st


# ─── An album's MusicBrainz credit (ALBUM-CREDITS-1, B-278) ──────────────
#
# What MusicBrainz credits an owned album to — "Robert Rich & B. Lustmord",
# "Johann Sebastian Bach; Shelley Katz" — is a local derived fact
# (album_credits): the album page's header and its "Artists on this album"
# row read it, and an artist it names is owned and lists the album on his
# page, though no file names him. It never names a file's identity: the
# tracks' artists stay the reading's (track_artists), and no binding is
# written — a credited name with no row is minted by the identity rule
# alone, its MBID kept beside it. A dump node reads the group's credit from
# the dump; a node fed by slices from MusicBrainz's answer for the group
# (mb_answers), never a slice's rows, which only nominate.

ALBUM_CREDITS_CHANNEL = "sautium_album_credits"
_ALBUM_BATCH = 200

# The albums with a copy (a variant here or at an HQPlayer) bound to a group
# — never one the AI canon gave: its credit would mint and own artists on a
# judgment, which nothing derives from (AI-CANON-ALBUM).
_OWNED_BOUND_SQL = """
    SELECT al.id::text AS album_id, al.musicbrainz_id::text AS rg
      FROM albums al
     WHERE al.musicbrainz_id IS NOT NULL AND al.mb_match_confidence IS DISTINCT FROM 'ai'
       AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)"""

# The albums whose credit of their current group is not here, and those
# holding rows of another group or with no copy left: the sweep's.
_DUE_SQL = f"""
    SELECT o.album_id FROM ({_OWNED_BOUND_SQL}) o
     WHERE NOT EXISTS (SELECT 1 FROM album_credits ac
                        WHERE ac.album_id = o.album_id::uuid AND ac.release_group = o.rg::uuid)
    UNION
    SELECT ac.album_id::text FROM album_credits ac JOIN albums al ON al.id = ac.album_id
     WHERE ac.release_group IS DISTINCT FROM al.musicbrainz_id
        OR al.mb_match_confidence = 'ai'
        OR NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)"""

_PAIRS = "unnest(CAST(%(a)s AS uuid[]), CAST(%(g)s AS uuid[])) AS x(album_id, rg)"

_DUMP_CREDIT_SQL = f"""
    SELECT x.album_id::text AS album_id, x.rg::text AS release_group, acn.position,
           acn.name, COALESCE(acn.join_phrase, '') AS join_phrase,
           ma.gid::text AS mbid, ma.name AS mb_name
      FROM {_PAIRS}
      JOIN mb_release_group rg ON rg.gid = x.rg
      JOIN mb_artist_credit_name acn ON acn.artist_credit = rg.artist_credit
      JOIN mb_artist ma ON ma.id = acn.artist
     ORDER BY 1, 3"""

# MusicBrainz's answer for the group: a merged MBID's credit is kept under
# the group it leads to (its target).
_ANSWER_CREDIT_SQL = f"""
    SELECT x.album_id::text AS album_id, x.rg::text AS release_group, c.position,
           c.credited_as AS name, c.join_phrase, c.artist::text AS mbid, c.artist_name AS mb_name
      FROM {_PAIRS}
      JOIN mbws_answers an ON an.kind = 'release_group' AND an.mbid = x.rg AND an.status <> 'unknown'
      JOIN mbws_credits c ON c.owner_kind = 'release_group' AND c.owner = an.target
     ORDER BY 1, 3"""

_UNANSWERED_SQL = f"""
    SELECT x.album_id::text AS album_id, x.rg::text AS rg
      FROM {_PAIRS}
     WHERE NOT EXISTS (SELECT 1 FROM mbws_answers an
                        WHERE an.kind = 'release_group' AND an.mbid = x.rg)"""


def _special(mbid: str) -> bool:
    from canon.positional import SPECIAL_PURPOSE_ARTISTS
    return mbid in SPECIAL_PURPOSE_ARTISTS


def _rows(cur, sql: str, params: dict) -> List[dict]:
    cur.execute(sql, params)
    return [dict(r) for r in cur.fetchall()]


def _read_credits(cur, pairs: List[tuple], ask: bool) -> tuple:
    """The credit rows of each (album, group) — the dump's, or on a node fed
    by slices MusicBrainz's kept answer — and the albums whose group's answer
    is not here yet. With `ask`, those are asked for (subject `album_credit`,
    the album its key), and the answer's arrival wakes their derive; an
    answer older than mb_answers.FRESH is used as it is: a credit seldom
    changes, and re-asking every owned group a month is not worth
    MusicBrainz's pace."""
    import mb_answers
    params = {"a": [p[0] for p in pairs], "g": [p[1] for p in pairs]}
    if not mb_answers.required():
        # an album whose group the node's rows lack (a group newer than the
        # dump, or the dump deleted with no slice to ask by) keeps what it has
        rows = _rows(cur, _DUMP_CREDIT_SQL, params)
        held = {r["album_id"] for r in rows}
        return rows, {a for a, _g in pairs if a not in held}
    waiting = _rows(cur, _UNANSWERED_SQL, params)
    if ask:
        for r in waiting:
            mb_answers.enqueue([("release_group", r["rg"])], mb_answers.PRIORITY_OWNED,
                               "album_credit", r["album_id"])
    return _rows(cur, _ANSWER_CREDIT_SQL, params), {r["album_id"] for r in waiting}


# The MBIDs held by a row that bears another's name, while a row of the artist's
# own name (`names`, `ids`: that name's identity) stands beside it with no MBID:
# "Marlowe", an alias of Marlow's and an artist of its own, which the owner's
# album by Marlow so tagged bound to him. A name MusicBrainz gives him and
# nobody else is another spelling of his, and that row is he; an own-named row
# bound to a namesake is that namesake. A node fed by slices holds an artist
# another's slice credits without his aliases: that he lacks one is known where
# any of his is here.
_UNDER_ANOTHERS_NAME_SQL = f"""
    SELECT g.mbid::text AS mbid
      FROM unnest(CAST(%(m)s AS uuid[]), CAST(%(n)s AS text[]), CAST(%(i)s AS uuid[])) AS g(mbid, name, own)
      JOIN artist_mbids am ON am.mbid = g.mbid
      JOIN artists a ON a.id = am.artist_id
      JOIN mb_artist m ON m.gid = am.mbid
     WHERE EXISTS (SELECT 1 FROM artists o WHERE (o.name = g.name OR o.id = g.own) AND o.id <> a.id
                      AND NOT EXISTS (SELECT 1 FROM artist_mbids x WHERE x.artist_id = o.id))
       AND (EXISTS (SELECT 1 FROM mb_artist x WHERE lower(x.name) = lower(a.name) AND x.id <> m.id)
            OR (EXISTS ({DUMP_HELD_SQL}) OR EXISTS (SELECT 1 FROM mb_artist_alias al WHERE al.artist = m.id))
               AND NOT EXISTS (SELECT 1 FROM mb_artist_alias al
                                WHERE al.artist = m.id AND lower(al.name) = lower(a.name)))"""


def _resolve(cur, rows: List[dict], performers: Dict[str, Dict[str, str]], mint: bool,
             of: str = "album_id", beside: Optional[Dict[str, List[str]]] = None) -> None:
    """Each credit row's artist (`artist_id` on the row; None for a
    special-purpose name or, without `mint`, a name no row holds): the row
    bound to its MBID (None: a tag's name of no one artist of MusicBrainz's)
    — but one whose name is his and another's of the same credit ("Jeff Golub
    With Brian Auger", which a canon of June bound to Brian Auger), who is
    neither: `rows` hold the credit, `beside` what else is in it; nor, of a
    track's guests (`of` "track_id"), one that bears another artist's name
    where a row of his own name stands (_UNDER_ANOTHERS_NAME_SQL);
    else a performer of the album's tracks — of the track, with `of`
    "track_id" — MusicBrainz's or the credited name is, by the name a row
    holds or by the identity rule (a tag's spelling, the orchestra's featured
    row): MusicBrainz's name before the credited one, so that a row a derive
    itself wrote is the one its next run takes; else the row holding
    MusicBrainz's name, whatever name its id was minted from (artists.name is
    unique: a canon rename keeps the id); else, with `mint`, a row minted by
    the identity rule — read back by name in the same transaction, so a row
    of that name a concurrent writer made is the one taken. `performers`:
    album (track) → {artist id: name}."""
    mbids = sorted({r["mbid"] for r in rows if r["mbid"]})
    bound = {r["mbid"]: r for r in _rows(cur, """
        SELECT am.mbid::text AS mbid, a.id::text AS artist_id, a.name
          FROM artist_mbids am JOIN artists a ON a.id = am.artist_id
         WHERE am.mbid = ANY(CAST(%(m)s AS uuid[]))""", {"m": mbids})} if mbids else {}
    if of == "track_id":
        other = {r["mbid"]: r["mb_name"] or r["name"] for r in rows
                 if r["mbid"] in bound and _key(r["mb_name"] or r["name"]) != _key(bound[r["mbid"]]["name"])}
        for r in _rows(cur, _UNDER_ANOTHERS_NAME_SQL, {
                "m": list(other), "n": list(other.values()),
                "i": [str(artist_uuid(n)) for n in other.values()]}) if other else []:
            del bound[r["mbid"]]
    credit: Dict[str, Set[str]] = defaultdict(set)
    for r in rows:
        credit[r[of]] |= {r["mb_name"] or r["name"], r["name"]}
    for key, names in (beside or {}).items():
        credit[key].update(names)

    def is_his(row: dict, r: dict) -> bool:
        his = {r["mb_name"] or r["name"], r["name"]}
        return not (any(_within(n, row["name"]) for n in his)
                    and any(_within(n, row["name"]) and not any(_within(n, h) for h in his) for n in credit[r[of]]))
    unresolved = []
    for r in rows:
        r["artist_id"] = None
        if _special(r["mbid"]):
            continue
        if r["mbid"] in bound and is_his(bound[r["mbid"]], r):
            r["artist_id"] = bound[r["mbid"]]["artist_id"]
            continue
        r["mb_name"] = (r["mb_name"] or r["name"])[:NAME_MAX]
        own = performers.get(r[of], {})
        named = {n: i for i, n in own.items()}
        r["artist_id"] = next((i for n in (r["mb_name"], r["name"][:NAME_MAX])
                               for i in (named.get(n), str(artist_uuid(n))) if i in own), None)
        if r["artist_id"] is None:
            unresolved.append(r)
    if not unresolved:
        return
    names = sorted({r["mb_name"] for r in unresolved})
    by_name = {r["name"]: r["id"] for r in _rows(
        cur, "SELECT name, id::text AS id FROM artists WHERE name = ANY(%(n)s)", {"n": names})}
    missing = sorted(n for n in names if n not in by_name)
    if missing and mint:
        execute_values(cur, "INSERT INTO artists (id, name, name_latin) VALUES %s ON CONFLICT DO NOTHING",
                       [(str(artist_uuid(n)), n, latinize(n)) for n in missing], template="(%s::uuid, %s, %s)")
        by_name.update({r["name"]: r["id"] for r in _rows(
            cur, "SELECT name, id::text AS id FROM artists WHERE name = ANY(%(n)s)", {"n": missing})})
        # A name whose identity-rule id another name's row holds (a rename
        # kept it): that row is the artist the rule names
        left = [n for n in missing if n not in by_name]
        if left:
            held = {r["id"] for r in _rows(cur, "SELECT id::text AS id FROM artists WHERE id = ANY(CAST(%(i)s AS uuid[]))",
                                           {"i": [str(artist_uuid(n)) for n in left]})}
            by_name.update({n: str(artist_uuid(n)) for n in left if str(artist_uuid(n)) in held})
    for r in unresolved:
        r["artist_id"] = by_name.get(r["mb_name"])


class Derived(NamedTuple):
    changed: List[str]      # the albums whose rows were written again
    artists: Set[str]       # the artists those rows named, before or after
    failed: List[str]       # the albums not written — folded just now, or a write that failed (logged): asked again


def derive_album_credits(album_ids: Iterable[str],
                         between: Optional[Callable[[], None]] = None) -> Derived:
    """The MusicBrainz credit of each of `album_ids` written again: an owned
    album bound to a group gets that group's credit (none while a slice-fed
    node waits for MusicBrainz's answer), any other loses its rows. Batch by
    batch, `between` called before each (the worker's hold while HQPlayer
    plays); album by album, one failure leaving the others written.
    Idempotent: a second derive of the same facts writes nothing."""
    ids = sorted({str(a) for a in album_ids})
    out = Derived([], set(), [])
    for i in range(0, len(ids), _ALBUM_BATCH):
        if between is not None:
            between()
        d = _derive_albums(ids[i:i + _ALBUM_BATCH])
        out.changed.extend(d.changed)
        out.artists.update(d.artists)
        out.failed.extend(d.failed)
    return out


def _derive_albums(ids: List[str]) -> Derived:
    # One transaction: what is read — the albums' groups, their performers,
    # the artists named — is what the rows are written against
    with transaction(cursor_factory=RealDictCursor) as cur:
        # The derives' lock first, before any row it writes (lock_credits):
        # a scan batch naming an artist this derive would sweep commits
        # before the sweep reads, or waits for it
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (CREDITS_LOCK_KEY,))
        pairs = [(r["album_id"], r["rg"]) for r in _rows(
            cur, _OWNED_BOUND_SQL + " AND al.id = ANY(CAST(%(ids)s AS uuid[]))", {"ids": ids})]
        rows, waiting = _read_credits(cur, pairs, ask=True) if pairs else ([], set())
        performers: Dict[str, Dict[str, str]] = {}
        for r in _rows(cur, """
                SELECT DISTINCT av.album_id::text AS album_id, a.id::text AS artist_id, a.name
                  FROM album_variants av JOIN owned_files f ON f.album_variant_id = av.id
                  JOIN track_artists ta ON ta.track_id = f.track_id
                  JOIN artists a ON a.id = ta.artist_id
                 WHERE av.album_id = ANY(CAST(%(ids)s AS uuid[]))""", {"ids": [p[0] for p in pairs]}) if pairs else []:
            performers.setdefault(r["album_id"], {})[r["artist_id"]] = r["name"]
        _resolve(cur, rows, performers, mint=True)
        new: Dict[str, list] = {}
        for r in rows:
            new.setdefault(r["album_id"], []).append(
                (r["album_id"], r["release_group"], r["position"], r["name"], r["join_phrase"] or "",
                 r["mbid"], r["artist_id"]))
        old: Dict[str, list] = {}
        for o in _rows(cur, """
                SELECT album_id::text, release_group::text, position, name, join_phrase,
                       mbid::text, artist_id::text
                  FROM album_credits WHERE album_id = ANY(CAST(%(ids)s AS uuid[]))
                 ORDER BY album_id, position""", {"ids": ids}):
            old.setdefault(o["album_id"], []).append(tuple(o.values()))
        # The reads order each album's rows by position, as this one does. An
        # album waiting for MusicBrainz's answer keeps what it has (the dump's
        # credit of a node that deleted its dump: the same facts, until the
        # answer says otherwise; a former group's rows no reader takes).
        due = sorted(a for a in old.keys() | new.keys()
                     if a not in waiting and old.get(a, []) != new.get(a, []))
        out = Derived([], set(), [])
        if due:
            # The canon's fold of an album takes no derives' lock. One it folds
            # since the read is not written here: gone, it needs no credit;
            # still in the fold's transaction, it is asked again, and the
            # fold's commit says both albums (trg_album_variants_credits_due).
            # Never waited for: a fold of two would wait for this one's first.
            held = {r["id"] for r in _rows(cur, """
                SELECT id::text AS id FROM albums WHERE id = ANY(CAST(%(d)s AS uuid[]))
                   FOR KEY SHARE SKIP LOCKED""", {"d": due})}
            out.failed.extend(r["id"] for r in _rows(cur, """
                SELECT id::text AS id FROM albums WHERE id = ANY(CAST(%(d)s AS uuid[]))""",
                {"d": [a for a in due if a not in held]}))
            due = [a for a in due if a in held]
        for album in due:
            cur.execute("SAVEPOINT album_credit")
            try:
                cur.execute("DELETE FROM album_credits WHERE album_id = %s::uuid", (album,))
                if new.get(album):
                    execute_values(cur, """INSERT INTO album_credits (album_id, release_group, position, name,
                                                                     join_phrase, mbid, artist_id)
                                           VALUES %s""", new[album],
                                   template="(%s::uuid, %s::uuid, %s, %s, %s, %s::uuid, %s::uuid)")
            except psycopg2.Error:
                # the album is asked again with the worker's next round, the
                # others stand
                cur.execute("ROLLBACK TO SAVEPOINT album_credit")
                logger.exception("album credits: album %s was not written", album)
                out.failed.append(album)
                continue
            cur.execute("RELEASE SAVEPOINT album_credit")
            out.changed.append(album)
            out.artists.update(t[6] for t in old.get(album, []) + new.get(album, []) if t[6])
        dropped = sorted({t[6] for a in out.changed for t in old.get(a, []) if t[6]}
                         - {t[6] for a in out.changed for t in new.get(a, []) if t[6]})
        if dropped:
            # The derive is no confirmed act of the owner: it removes only a
            # row its own credit alone made, as the composer derive does —
            # never one an MBID or a Last.fm similar edge names
            cur.execute(f"""
                DELETE FROM artists a WHERE a.id = ANY(CAST(%(a)s AS uuid[])) AND {ARTIST_UNCREDITED.format(a='a')}
                  AND {_KNOWN_BEYOND_CREDITS}""", {"a": dropped})
            if cur.rowcount:
                logger.info("album credits: %d artist(s) no credit names any more removed", cur.rowcount)
    return out


def album_credit_live(album_id: str, rg: str, performers: Dict[str, str]) -> List[dict]:
    """A phantom album's credit, read as the derive reads an owned one's but
    kept nowhere: nothing asked, nothing minted — a name with no row is text
    (artist_id None). `performers`: the artists of its tracklist, id → name."""
    with transaction(cursor_factory=RealDictCursor) as cur:
        rows, _waiting = _read_credits(cur, [(album_id, rg)], ask=False)
        _resolve(cur, rows, {album_id: performers}, mint=False)
    return rows


class AlbumCredits:
    """The album credits' one writer: a thread that derives the albums the
    database names on `sautium_album_credits` (a group set or changed on an
    owned album, a copy that arrives or goes), the sweep at every (re)connect
    of its listener — what was said while nobody listened, and the first
    derive after the delta — every owned album again after a dump job
    (sautium_mb_dump), and the albums whose MusicBrainz answer arrived
    (mb_answers.on_ready). Held while HQPlayer plays here, before each batch
    (background work, HARDWARE-TIERS § 7). An album whose write failed is
    taken again with the next round. Nothing polls: it sleeps on its event."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._due: Set[str] = set()
        self._failed: Set[str] = set()
        self._retried: Set[str] = set()
        self._sweep = False
        self._every = False
        self._thread: Optional[threading.Thread] = None
        self._listener = None

    def start(self) -> None:
        from db_pool import Listener
        self._thread = threading.Thread(target=self._run, daemon=True, name="album-credits")
        self._thread.start()
        self._listener = Listener("album-credits-listen", (ALBUM_CREDITS_CHANNEL, "sautium_mb_dump"),
                                  on_notify=self._heard, on_connect=self.sweep)
        self._listener.start()

    def stop(self) -> None:
        if self._listener is not None:
            self._listener.stop()

    def _heard(self, notifies: list) -> None:
        # sautium_mb_dump: a dump job ended or the dump was deleted — the
        # worker reads whether the node holds one (_run)
        self.due(n.payload for n in notifies if n.channel == ALBUM_CREDITS_CHANNEL)
        if any(n.channel == "sautium_mb_dump" for n in notifies):
            self.everything()

    def due(self, album_ids: Iterable[str]) -> None:
        with self._lock:
            self._due.update(str(a) for a in album_ids)
        self._wake.set()

    def sweep(self) -> None:
        with self._lock:
            self._sweep = True
        self._wake.set()

    def everything(self) -> None:
        with self._lock:
            self._every = True
        self._wake.set()

    def _run(self) -> None:
        from desktop.p2p import load_meter
        while True:
            self._wake.wait()
            with self._lock:
                self._wake.clear()
                due, sweep, asked_every = self._due | self._failed, self._sweep, self._every
                self._due, self._failed, self._sweep, self._every = set(), set(), False, False
            try:
                import mb_answers
                # After a dump job a node holding the dump reads every owned
                # album's credit from it again; one that deleted it keeps
                # what it has, each album asked for MusicBrainz's answer when
                # its own event comes (the rows are MusicBrainz's own facts)
                every = asked_every and not mb_answers.required()
                if every or sweep:
                    load_meter.listening.hold()
                    due |= {r["album_id"] for r in db_query(_OWNED_BOUND_SQL if every else _DUE_SQL)}
                done = derive_album_credits(due, between=load_meter.listening.hold)
            except Exception:
                # The round failed whole (the database restarts, a connection
                # broke): it is the next round's, what it was asked included,
                # which the database's next word — or the listener's sweep
                # when it connects again — starts; the thread lives on
                logger.exception("album credits: a round of %d album(s) failed; taken again with the next",
                                 len(due))
                with self._lock:
                    self._failed |= due
                    self._sweep |= sweep
                    self._every |= asked_every
                continue
            with self._lock:
                # A failed album is taken again at once, once — its next read
                # resolves to what a fold or a merge left; failing again, it
                # waits for the next round
                again = set(done.failed) - self._retried
                self._failed |= set(done.failed) & self._retried
                self._retried = again
                if again:
                    self._due |= again
                    self._wake.set()
            if done.changed:
                logger.info("album credits: %d album(s) derived again", len(done.changed))
                from routers.settings import tell_albums
                tell_albums(set(done.changed) | done.artists)
                # A credit names who is owned and who recorded together
                import artist_kin
                artist_kin.kin.wake()
                import library_counts
                library_counts.moved()      # who is owned: Beyond your library's artists


album_credits = AlbumCredits()
