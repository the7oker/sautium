"""What an artist wears in his round place (PHOTO-FREE-2, B-560, the owner's
decision of 2026-12-22): a photo the owner set by hand, else a picture from
the owner's own folders (folder_pictures), else one from Wikimedia Commons
(commons), else the cover of his best-known own album, else his initials.

THE ORDER is one view (artist_photo_choices over artist_photos): every
picture an artist may wear, a source after a source, the refused and the
sleeves left out. Its first row is his photo, everywhere — the tile, the
artist page, the credit line and the list of credits all read it. The album
cover (`own_albums`) is no photo of his: it stands in his place, shown as a
sleeve, and is stored nowhere as his.

"Not this photo" (`refuse`) names the picture refused, so the next one may
show; "Back to automatic" (`automatic`) takes back his own photo and every
refusal.

WHOSE FACE a row shows where it holds several MBIDs (two namesakes folded
into one name: "Space" holds the French disco group and the Liverpool band)
is `decide`'s: the one his OWNED tracks credit — a recording's own artist
credit (the dump, a slice), else the album's namesake the canon kept
(`album_artists.mbid`), the most owned seconds first, as the artist page
ranks namesakes — then the one his completed listens' recordings credit. The
phantom layer never decides it: with neither he shows no picture from Commons.

Nothing walks the photos: a picture of his folders is read, and one from
Commons fetched, when a page shows the artist (routers/covers' one worker),
and kept as a cover is. The library's word that it changed derives again
whose the folders' pictures are and drops a Commons picture of a namesake
the row no longer shows (`recheck`).

Local only: neither the pictures nor whose they are is synced, sealed,
carried, shared or seeded; the owner's backup holds them.
"""

import hashlib
import logging
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Set

from sqlalchemy import text
from sqlalchemy.orm import Session

import folder_pictures
from config import settings
from covers import DROP_ORPHAN_PHOTOS_SQL, SENTINEL_COVER_ID, ingest_cover, let_go
from desktop import commons_list
from sql_queries import ARTIST_VARIOUS

logger = logging.getLogger(__name__)

# A picture file past this is not read: a booklet scan of 89 MP, the most a
# cover is decoded at (covers.open_cover), is some 40 MB as a JPEG
FILE_MAX_BYTES = 48 * 2**20

# For each artist (:ids) the MBID whose face his row shows, NULL for none.
_DECISION = """
WITH a AS (SELECT unnest(CAST(:ids AS uuid[])) AS artist_id),
row_mbids AS (
    SELECT am.artist_id, am.mbid, count(*) OVER (PARTITION BY am.artist_id) AS n
      FROM artist_mbids am JOIN a USING (artist_id)
),
owned AS (
    -- one row per owned track: a rip here and a copy at the HQPlayer are one
    SELECT DISTINCT ON (ta.artist_id, f.track_id)
           ta.artist_id, f.track_id, f.recording_mbid, av.album_id,
           COALESCE(f.duration_seconds, 0) AS secs
      FROM a JOIN track_artists ta ON ta.artist_id = a.artist_id
      JOIN owned_files f ON f.track_id = ta.track_id
      JOIN album_variants av ON av.id = f.album_variant_id
     ORDER BY ta.artist_id, f.track_id, f.location
),
credited AS (
    -- the row's MBIDs each owned track credits: a row of one, that one; of
    -- several, its recording's own credit (a merged recording's through its
    -- redirect), else its album's namesake as the canon kept it
    SELECT DISTINCT o.artist_id, o.track_id, o.secs, m.mbid
      FROM owned o
      JOIN (SELECT artist_id, max(n) AS n, array_agg(mbid) AS mbids
              FROM row_mbids GROUP BY artist_id) r ON r.artist_id = o.artist_id
      LEFT JOIN LATERAL (
          -- the recording by its id first (its gid, else its redirect's), so
          -- one credit's names are read, never the namesakes' recordings
          SELECT array_agg(DISTINCT ma.gid) AS mbids
            FROM mb_recording rec
            JOIN mb_artist_credit_name acn ON acn.artist_credit = rec.artist_credit
            JOIN mb_artist ma ON ma.id = acn.artist
           WHERE r.n > 1
             AND rec.id = COALESCE((SELECT x.id FROM mb_recording x WHERE x.gid = o.recording_mbid),
                                   (SELECT g.new_id FROM mb_recording_gid_redirect g
                                     WHERE g.gid = o.recording_mbid))
             AND ma.gid = ANY(r.mbids)) rc ON true
      LEFT JOIN album_artists aa
             ON r.n > 1 AND aa.album_id = o.album_id AND aa.artist_id = o.artist_id
            AND aa.mbid = ANY(r.mbids)
     CROSS JOIN LATERAL unnest(CASE WHEN r.n = 1 THEN r.mbids
                                    ELSE COALESCE(rc.mbids, ARRAY[aa.mbid]) END) AS m(mbid)
     WHERE m.mbid IS NOT NULL
),
by_owned AS (
    SELECT artist_id, (array_agg(mbid ORDER BY secs DESC, tracks DESC, mbid))[1] AS mbid
      FROM (SELECT artist_id, mbid, sum(secs) AS secs, count(*) AS tracks
              FROM credited GROUP BY 1, 2) w
     GROUP BY artist_id
),
by_listens AS (
    -- a row of several MBIDs he owns none of: the one his completed listens'
    -- recordings credit
    SELECT artist_id, (array_agg(mbid ORDER BY plays DESC, mbid))[1] AS mbid
      FROM (SELECT ta.artist_id, rm.mbid, count(DISTINCT lh.id) AS plays
              FROM a JOIN track_artists ta ON ta.artist_id = a.artist_id
              JOIN listening_history lh ON lh.track_id = ta.track_id
                                       AND lh.completed AND NOT lh.skipped
              JOIN track_mbids tm ON tm.track_id = lh.track_id
              JOIN mb_recording rec ON rec.gid = tm.recording_mbid
              JOIN mb_artist_credit_name acn ON acn.artist_credit = rec.artist_credit
              JOIN mb_artist ma ON ma.id = acn.artist
              JOIN row_mbids rm ON rm.artist_id = ta.artist_id AND rm.mbid = ma.gid AND rm.n > 1
             GROUP BY 1, 2) h
     GROUP BY artist_id
)
SELECT a.artist_id::text,
       COALESCE((SELECT rm.mbid FROM row_mbids rm WHERE rm.artist_id = a.artist_id AND rm.n = 1),
                bo.mbid, bl.mbid)::text AS mbid
  FROM a
  LEFT JOIN by_owned bo USING (artist_id)
  LEFT JOIN by_listens bl USING (artist_id)
"""


def decide(db: Session, artist_ids: List[str]) -> Dict[str, Optional[str]]:
    """The MBID whose face each artist's row shows (the module docstring)."""
    return {r[0]: r[1] for r in db.execute(text(_DECISION), {"ids": list(artist_ids)})}


# ── what he wears ────────────────────────────────────────────────────────────

class Choice(NamedTuple):
    """A picture he may wear (artist_photo_choices)."""
    source: str
    cover_id: Optional[str]     # None: a file of the owner's not read yet
    path: Optional[str]
    mbid: Optional[str]
    file: Optional[str]


def choices(db: Session, artist_id: str) -> Optional[List[Choice]]:
    """The pictures the artist may wear, best first; None for no such artist."""
    rows = db.execute(text("""
        SELECT c.source::text, c.cover_id::text, c.path, c.mbid::text, c.file
          FROM artists a LEFT JOIN artist_photo_choices c ON c.artist_id = a.id
         WHERE a.id = :id ORDER BY c.source, c.place"""), {"id": artist_id}).fetchall()
    return [Choice(*r) for r in rows if r[0] is not None] if rows else None


def worn(found: List[Choice]) -> Optional[Choice]:
    """The one he wears now: the first that is here."""
    return next((c for c in found if c.cover_id), None)


def name_of(choice: Optional[Choice]) -> Optional[str]:
    """What a page tells one picture of his from another by (`photos`,
    routers/settings): the cover's id, or for a file not read yet its path's
    digest. None: he wears none."""
    if choice is None:
        return None
    return choice.cover_id or hashlib.md5(choice.path.encode()).hexdigest()


def _refused_file(alias: str) -> str:
    return (f"EXISTS (SELECT 1 FROM artist_photo_refusals r WHERE r.artist_id = am.artist_id "
            f"AND r.file = {alias}.file)")


def _on_commons(artist: str) -> str:
    """The pictures on Commons of an MBID of his that are neither here nor
    refused."""
    return f"""
    SELECT cp.mbid::text AS mbid, cp.file FROM artist_mbids am
      JOIN commons_pictures cp ON cp.mbid = am.mbid AND NOT cp.gone
     WHERE am.artist_id = {artist} AND NOT {_refused_file("cp")}
       AND NOT EXISTS (SELECT 1 FROM artist_photos p
                        WHERE p.artist_id = am.artist_id AND p.mbid = cp.mbid AND p.file = cp.file)"""


def wanting(db: Session, artist_ids: List[str]) -> Set[str]:
    """Of these artists those who wear no photo and may have one: a picture of
    the owner's folders still to be read, or one on Commons — whether it is
    worth the worker's turn, which decides on whose (`to_fetch`)."""
    return set(db.execute(text(f"""
        SELECT a.id::text FROM artists a
         WHERE a.id = ANY(CAST(:ids AS uuid[]))
           AND NOT EXISTS (SELECT 1 FROM artist_photo_choices c WHERE c.artist_id = a.id AND c.cover_id IS NOT NULL)
           AND (EXISTS (SELECT 1 FROM artist_photo_choices c WHERE c.artist_id = a.id)
                OR EXISTS ({_on_commons("a.id")}))"""), {"ids": list(artist_ids)}).scalars())


def to_fetch(db: Session, artist_id: str) -> Optional[tuple]:
    """(MBID, file) of the picture to bring from Commons for him, or None —
    none of the MBID his row shows, or a dump load holds the tables that say
    which it is: the next showing asks again."""
    from canon import _dump_lock_held
    with _dump_lock_held() as got:
        if not got:
            return None
        mbid = decide(db, [artist_id])[artist_id]
    return next(((r.mbid, r.file) for r in db.execute(text(_on_commons(":id")), {"id": artist_id}) if r.mbid == mbid), None)


def photo_mbid(db: Session, artist_id: str) -> Optional[str]:
    """The MBID whose photo the row shows — on a namesake split, the page of
    that namesake shows it (routers/artists, `wears_photo`)."""
    now = worn(choices(db, artist_id) or [])
    if now is not None and now.mbid:
        return now.mbid
    from canon import _dump_lock_held
    with _dump_lock_held() as got:
        return decide(db, [artist_id])[artist_id] if got else None


# ── a picture read ───────────────────────────────────────────────────────────

def read(db: Session, path: str) -> bool:
    """The owner's picture at this stored path, read into the covers: the
    file as it is now, bounded, decoded as a cover is. False where it is not
    to be had: its folder is not connected or the file went (a later showing
    tries again), or it is no picture (kept as such until the file changes)."""
    from scanner import gone_prefixes, link_admitted
    if any(path.startswith(p) for p in gone_prefixes()):
        return False
    local = Path(settings.translate_to_local_path(path))
    try:
        if local.is_symlink() and not link_admitted(str(local)):
            return False
        with open(local, "rb") as f:
            data = f.read(FILE_MAX_BYTES + 1)
        mtime = local.stat().st_mtime
    except OSError as e:
        logger.info("artist photo not read: %s", e)
        return False
    cover_id = None
    if len(data) <= FILE_MAX_BYTES:
        cover_id = ingest_cover(db, data, source_type="external", source_path=path, source_mtime=mtime)
    if cover_id is None:
        logger.info("artist photo: %s is no picture this node reads", path)
    db.execute(text("UPDATE library_pictures SET cover_id = :c, unreadable = :bad WHERE path = :p"),
               {"c": cover_id, "bad": cover_id is None, "p": path})
    return cover_id is not None


def bring(db: Session, artist_id: str) -> Optional[tuple]:
    """What this node can have of his without asking anybody: the pictures of
    his folders ahead of the one he wears are read, the first that can be is
    his. Then (MBID, file) of the one to ask Commons for, where he wears none
    still. The caller commits."""
    tried = set()
    while True:
        found = choices(db, artist_id) or []
        first = next((c for c in found if c.cover_id or c.path not in tried), None)
        if first is None:
            return to_fetch(db, artist_id)
        if first.cover_id:
            return None
        tried.add(first.path)
        read(db, first.path)


def put_commons(db: Session, artist_id: str, mbid: str, file: str, cover_id) -> None:
    """The picture fetched from Commons is one he may wear. Its row in the
    list — the credit — is what it hangs on (artist_photos_credited): one
    that left the list meanwhile is not kept."""
    db.execute(text("""
        INSERT INTO artist_photos (artist_id, source, cover_id, mbid, file)
        SELECT a.id, 'commons', :c, cp.mbid, cp.file FROM artists a, commons_pictures cp
         WHERE a.id = :id AND cp.mbid = :m AND cp.file = :f
        ON CONFLICT (artist_id, source, place) DO UPDATE
           SET cover_id = EXCLUDED.cover_id, mbid = EXCLUDED.mbid, file = EXCLUDED.file"""),
        {"id": artist_id, "c": cover_id, "m": mbid, "f": file})


# ── the owner's say ──────────────────────────────────────────────────────────

def set_own(db: Session, artist_id: str, data: bytes) -> Optional[str]:
    """The photo the owner chose for him, over every other. None where the
    bytes are no picture (nothing changes). The one he set before goes."""
    # the digest in its place keeps a better copy of the same picture apart from
    # the one before (ingest_cover takes two alike from one place for one)
    digest = hashlib.blake2b(data, digest_size=8).hexdigest()
    cover_id = ingest_cover(db, data, source_type="external", source_path=f"artist-own:{artist_id}:{digest}")
    if cover_id is None:
        return None
    before = db.execute(text("SELECT cover_id FROM artist_photos WHERE artist_id = :id AND source = 'owner'"),
                        {"id": artist_id}).scalar()
    db.execute(text("""INSERT INTO artist_photos (artist_id, source, cover_id) VALUES (:id, 'owner', :c)
                       ON CONFLICT (artist_id, source, place) DO UPDATE SET cover_id = EXCLUDED.cover_id"""),
               {"id": artist_id, "c": cover_id})
    if before is not None and before != cover_id:
        let_go(db, [before])
    return str(cover_id)


def refuse(db: Session, artist_id: str, picture: str) -> bool:
    """"Not this photo": the picture the page showed (its cover's id) is his
    no more. False where he wears it no longer: what shows now was not
    refused. His own photo is no guess to refuse — `automatic` takes it back."""
    now = worn(choices(db, artist_id) or [])
    if now is None or now.cover_id != picture or now.source == "owner":
        return False
    db.execute(text("""INSERT INTO artist_photo_refusals (artist_id, cover_id, file) VALUES (:id, :c, :f)
                       ON CONFLICT ON CONSTRAINT artist_photo_refusals_once DO NOTHING"""),
               {"id": artist_id, "c": None if now.file else now.cover_id, "f": now.file})
    return True


def automatic(db: Session, artist_id: str) -> None:
    """"Back to automatic": the photo the owner set and what he refused for
    this artist are taken back."""
    own = db.execute(text("DELETE FROM artist_photos WHERE artist_id = :id AND source = 'owner' RETURNING cover_id"),
                     {"id": artist_id}).scalar()
    db.execute(text("DELETE FROM artist_photo_refusals WHERE artist_id = :id"), {"id": artist_id})
    if own is not None:
        let_go(db, [own])


# ── the credit ───────────────────────────────────────────────────────────────

_CREDIT = """cp.file, cp.credit, cp.title, l.name AS licence, l.url AS licence_url"""


def _credit(r) -> dict:
    """What a picture from Commons is shown with: whom it is by, the licence
    and its text, the file's page, its title; and that it is shown cropped,
    where the licence asks for a change to be said (CC BY and BY-SA)."""
    return {"by": r.credit, "licence": r.licence, "licence_url": r.licence_url,
            "page": commons_list.page_url(r.file), "title": r.title or r.file.rsplit(".", 1)[0],
            "cropped": commons_list.asks_credit(r.licence_url)}


def described(db: Session, artist_id: str) -> dict:
    """What the artist page says beside the photo and offers: the source he
    wears, the picture's name, the credit where it is Commons', and whether
    there is anything to take back."""
    now = worn(choices(db, artist_id) or [])
    credit = None
    if now is not None and now.file:
        credit = _credit(db.execute(text(f"""
            SELECT {_CREDIT} FROM commons_pictures cp JOIN commons_licences l ON l.id = cp.licence_id
             WHERE cp.mbid = :m AND cp.file = :f"""), {"m": now.mbid, "f": now.file}).one())
    own = now is not None and now.source == "owner"
    refused = db.execute(text("SELECT EXISTS (SELECT 1 FROM artist_photo_refusals WHERE artist_id = :id)"),
                         {"id": artist_id}).scalar()
    return {"source": now and now.source, "picture": name_of(now), "credit": credit,
            "can_refuse": now is not None and not own, "can_revert": own or refused}


def credits(db: Session) -> List[dict]:
    """Every picture from Commons this node shows, by artist: the ones worn."""
    rows = db.execute(text(f"""
        SELECT a.id::text AS artist_id, a.name AS artist, {_CREDIT}
          FROM (SELECT DISTINCT ON (artist_id) artist_id, mbid, file FROM artist_photo_choices
                 WHERE artist_id IN (SELECT artist_id FROM artist_photos WHERE source = 'commons')
                   AND cover_id IS NOT NULL
                 ORDER BY artist_id, source, place) w
          JOIN artists a ON a.id = w.artist_id
          JOIN commons_pictures cp ON cp.mbid = w.mbid AND cp.file = w.file
          JOIN commons_licences l ON l.id = cp.licence_id
         ORDER BY lower(a.name), a.id""")).fetchall()
    return [{"artist_id": r.artist_id, "artist": r.artist, **_credit(r)} for r in rows]


# ── the sleeve in his place ──────────────────────────────────────────────────

_OWN_ALBUMS = f"""
WITH his AS (
    SELECT al.id, al.cover_url,
           CASE WHEN al.mb_match_confidence IS DISTINCT FROM 'ai' THEN al.musicbrainz_id END AS rg
      FROM album_artists aa JOIN albums al ON al.id = aa.album_id
     WHERE aa.artist_id = :id AND aa.role = 'primary' AND NOT al.loose
       AND NOT EXISTS (SELECT 1 FROM album_artists o
                        WHERE o.album_id = al.id AND o.role = 'primary' AND o.artist_id <> aa.artist_id)
       AND NOT EXISTS (SELECT 1 FROM artists a WHERE a.id = aa.artist_id AND {ARTIST_VARIOUS})
       AND NOT EXISTS (SELECT 1 FROM mb_release_group g
                         JOIN mb_release_group_secondary_type_join j ON j.release_group = g.id
                         JOIN mb_release_group_secondary_type t ON t.id = j.secondary_type
                        WHERE g.gid = al.musicbrainz_id AND t.name = ANY(CAST(:mixed AS text[])))
       AND NOT EXISTS (SELECT 1 FROM mbws_release_group_types t
                        WHERE t.release_group = al.musicbrainz_id AND t.secondary_type = ANY(CAST(:mixed AS text[])))
), music AS (
    SELECT his.id, f.track_id, tm.recording_mbid
      FROM his JOIN album_variants av ON av.album_id = his.id JOIN owned_files f ON f.album_variant_id = av.id
      LEFT JOIN track_mbids tm ON tm.track_id = f.track_id
    UNION
    SELECT his.id, at.track_id, at.recording_mbid FROM his JOIN album_tracks at ON at.album_id = his.id
), known AS (
    SELECT m.id, sum(lr.listen_count) AS listens
      FROM (SELECT DISTINCT id, recording_mbid FROM music) m
      JOIN lb_recording lr ON lr.recording_mbid = m.recording_mbid GROUP BY m.id
), played AS (
    SELECT m.id, sum(lh.duration_listened) AS seconds FROM (SELECT DISTINCT id, track_id FROM music) m
      JOIN listening_history lh ON lh.track_id = m.track_id GROUP BY m.id
)
SELECT * FROM (SELECT his.id, his.rg::text AS rg, his.cover_url,
       (SELECT mf.id FROM album_variants av JOIN media_files mf ON mf.album_variant_id = av.id
         WHERE av.album_id = his.id AND av.absent_since IS NULL AND mf.absent_since IS NULL
           AND mf.cover_id IS DISTINCT FROM CAST(:none AS uuid)
         ORDER BY mf.cover_id IS NULL, mf.id LIMIT 1) AS media_file_id
  FROM his) his LEFT JOIN known USING (id) LEFT JOIN played USING (id)
 ORDER BY media_file_id IS NULL, known.listens DESC NULLS LAST, played.seconds DESC NULLS LAST, id
 LIMIT :n"""

# What says nothing of one artist: other people's recordings between his
_MIXED = ["Compilation", "DJ-mix", "Mixtape/Street"]


def own_albums(db: Session, artist_id: str, n: int = 4) -> Optional[list]:
    """The albums whose sleeve may stand where he has no photo: his alone —
    no compilation, no album of several artists, not his loose tracks: the
    ones the owner has here before the rest, whose sleeve the Cover Art
    Archive would be asked for; of either the best known first (ListenBrainz's
    listens, as his page's Popularity, then the owner's own). Several, as one
    may have no sleeve anywhere. None while a dump load holds MusicBrainz's
    tables, which say what is a compilation: nobody waits for it."""
    from canon import _dump_lock_held
    with _dump_lock_held() as got:
        if not got:
            return None
        return db.execute(text(_OWN_ALBUMS), {"id": artist_id, "mixed": _MIXED, "n": n,
                                              "none": str(SENTINEL_COVER_ID)}).fetchall()


# ── the re-check ─────────────────────────────────────────────────────────────

def recheck() -> int:
    """The library changed: whose the pictures of its folders are, derived
    again; a picture from Commons goes where the row shows another namesake
    now, or holds that MBID no more; and so do the photos of artists who are
    no more. The pages that show one of
    these artists are told. Called at the library's word (a scan's end, files
    removed, the listener's connect — library_counts), a canon run's end and
    a MusicBrainz load's; while a load holds MusicBrainz's tables it is
    skipped (the load's end calls it). A failure is logged here, never the
    listener's to end on. Returns how many artists' pictures changed."""
    from canon import _dump_lock_held
    from database import get_db_context
    try:
        with _dump_lock_held() as got:
            if not got:
                return 0
            with get_db_context() as db:
                moved = set(folder_pictures.settle(db))
                asked = db.execute(text("""
                    SELECT p.artist_id::text, p.mbid::text FROM artist_photos p
                     WHERE p.source = 'commons'
                       AND ((SELECT count(*) FROM artist_mbids am WHERE am.artist_id = p.artist_id) <> 1
                            OR NOT EXISTS (SELECT 1 FROM artist_mbids am
                                            WHERE am.artist_id = p.artist_id AND am.mbid = p.mbid))""")).fetchall()
                shown = decide(db, [r[0] for r in asked]) if asked else {}
                other = [r[0] for r in asked if shown[r[0]] != r[1]]
                if other:
                    db.execute(text("""DELETE FROM artist_photos
                                        WHERE source = 'commons' AND artist_id = ANY(CAST(:a AS uuid[]))"""),
                               {"a": other})
                moved.update(other)
                db.execute(text(DROP_ORPHAN_PHOTOS_SQL))
                said = {a: name_of(next(iter(choices(db, a) or []), None)) for a in moved}
    except Exception as e:
        logger.error("artist photos: the re-check failed: %s", e, exc_info=True)
        return 0
    if said:
        from routers.settings import tell_photos
        tell_photos(said)
    return len(said)
