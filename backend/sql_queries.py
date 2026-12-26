"""
Shared SQL building blocks for the canonical schema: the clauses, gates and
orderings that more than one query must say the same way. A block lives here
only while something imports it.

All queries use the schema:
  tracks → track_artists → artists
  tracks → media_files → album_variants → albums
  albums → album_genres → genres   (genre is album-grain, not track)
  tracks → embeddings (via track_id)
  tracks → audio_features (via track_id)
"""
import re
from typing import NamedTuple, Optional

from compare_key import fold
from desktop.p2p.mb_asks import DUMP_HELD_SQL

# ---------------------------------------------------------------------------
# Which rip plays when a caller names the music, not a file
# ---------------------------------------------------------------------------
# A track owned twice (a CD rip and a 24/96 one) plays its best file: lossless
# first, then sample rate, then bit depth, the lowest id breaking ties. Every
# path that turns a track UUID or an album into files ranks with this, and the
# album page lists its variants in the same order. Never `is_analysis_source`:
# that flag prefers the 16-bit rip on purpose, and borrowing it for playback
# queued the CD copy of an album also owned in hi-res.

def best_rip_order(alias: str) -> str:
    """ORDER BY terms, best rip first, for a media_files or album_variants row
    aliased `alias` (both carry the ranked columns)."""
    return (f"{alias}.is_lossless DESC NULLS LAST, "
            f"{alias}.sample_rate DESC NULLS LAST, "
            f"{alias}.bit_depth DESC NULLS LAST, {alias}.id")


# A local file opens now when neither it nor its copy is away (absent_since:
# a scan did not find the file, or any of the copy's) and its path lies under no
# folder the node knows unreachable (param `gone`: scanner.gone_prefixes(),
# the process's recorded observation — an empty array where every folder
# answers, and the query then plans as it did without it). A file in an
# HQPlayer's own library is `here` as it stands (its presence is that
# HQPlayer's). Every row source that feeds a choice of copy computes it as
# the column `here`, which owned_rank reads.

def here(mf: str = "mf", av: str = "av") -> str:
    """The expression, for a media_files row aliased `mf` joined to its
    album_variants row `av`."""
    return (f"({av}.absent_since IS NULL AND {mf}.absent_since IS NULL "
            f"AND NOT EXISTS (SELECT 1 FROM unnest(%(gone)s::text[]) g WHERE starts_with({mf}.file_path, g)))")


HERE = here()


# Why a file does not open here now, of several copies the first of these that
# holds of one: 'disk' — its folder does not answer —, 'refused' — its folder is
# there and the system does not let this node read it (param `refused`, beside
# `gone`: playback.queue.reach_params) —, 'away' — a scan did not find it
NOT_HERE = ("disk", "refused", "away")


def _refused(path: str) -> str:
    return f"EXISTS (SELECT 1 FROM unnest(%(refused)s::text[]) r WHERE starts_with({path}, r))"


def not_here_why(f: str, path: Optional[str] = None) -> str:
    """SQL expression: why the copy `f` (a row carrying `here`,
    `absent_since` and `path`, or `path` given) does not open here now
    (NOT_HERE) — NULL where it does. Ranked with the copies that are here
    first and the away ones last, the first row's is the track's: what an
    album page's row and a play's refusal say."""
    return (f"CASE WHEN {f}.here THEN NULL WHEN {f}.absent_since IS NOT NULL THEN 'away' "
            f"WHEN {_refused(path or f'{f}.path')} THEN 'refused' ELSE 'disk' END")


def track_out(track: str) -> str:
    """SQL expression, asked where no copy of the track `track` opens here
    now: why (NOT_HERE), over all its local copies together."""
    return f"""(SELECT CASE WHEN bool_or(NOT {_refused('m3.file_path')}) THEN 'disk'
                        WHEN count(*) > 0 THEN 'refused' ELSE 'away' END
                 FROM media_files m3 JOIN album_variants v3 ON v3.id = m3.album_variant_id
                WHERE m3.track_id = {track} AND v3.absent_since IS NULL AND m3.absent_since IS NULL)"""


def album_away(album: str, variant: str = "NULL") -> str:
    """SQL expression: why no file of the album `album` (an albums.id
    expression) opens here now (NOT_HERE) — and NULL while a file of it
    opens (a file in an HQPlayer's library is one), or it has no file at all
    (not owned). `variant`: that copy's files alone (the album page's pinned
    variant). Params `gone` and `refused`. THE definition of an album being away: the album payload's `away`
    and every tile's mark are this one expression — none of an album's
    files opens exactly when no track's best copy does (albums._PICKED_FILES
    picks a copy that is here wherever one is)."""
    copy = f"({variant} IS NULL OR xv.id = {variant})"
    return f"""(SELECT CASE WHEN count(*) = 0 OR bool_or(x.here) THEN NULL
                        WHEN bool_or(NOT x.absent AND NOT x.refused) THEN 'disk'
                        WHEN bool_or(NOT x.absent) THEN 'refused' ELSE 'away' END
                 FROM (SELECT {here('xm', 'xv')} AS here, COALESCE(xm.absent_since, xv.absent_since) IS NOT NULL AS absent,
                              {_refused('xm.file_path')} AS refused
                         FROM media_files xm JOIN album_variants xv ON xv.id = xm.album_variant_id
                        WHERE xv.album_id = {album} AND {copy}
                       UNION ALL
                       SELECT true, false, false
                         FROM hqp_library_files xh JOIN album_variants xv ON xv.id = xh.album_variant_id
                        WHERE xv.album_id = {album} AND {copy}) x)"""


def loose_artist(album: str) -> str:
    """SQL expression: the artist whose loose tracks the album `album` (an
    albums alias) is (albums.loose, SINGLES-1 §3.5) — its one credit — and
    NULL for every other album. A tile wears that artist's photo, else the
    first file's art: loose tracks have no sleeve of their own."""
    return (f"CASE WHEN {album}.loose THEN (SELECT lka.artist_id::text FROM album_artists lka "
            f"WHERE lka.album_id = {album}.id AND lka.role = 'primary' LIMIT 1) END")


# ---------------------------------------------------------------------------
# Whom an album is by: its page's header, and every tile, list and history row
# that names it (ALBUM-CREDITS-1 §0.2-0.3, TILE-NAME-1)
# ---------------------------------------------------------------------------
# MusicBrainz's credit of its release group, name by name with its joins: an
# owned album's as derived (album_credits, of its current group), a phantom's
# where the derive reads one (credits._read_credits) — the dump, or on a node
# fed by slices MusicBrainz's kept answer. A composer it writes before its ";"
# whom the album's tags name as one, and who performs on none of its tracks,
# leaves it; where he was the last, the name before him has no join. With no
# credit: the one primary artist of its tracks, or of several the one on more
# than half of them; else Various Artists, who is no artist row. An album is
# owned here as its page decides it: it has a copy.
#
# A load of the dump puts a new mb_release_group in the old one's place and
# builds this index after it (mb_dump_load._load_table), so for that long a
# group's credit would cost a scan of the table for every album of a shelf not
# owned. The table is not read then: the album's own primary artist
# (album_artists, minted from that credit) stands for it, the first by name —
# the credit's own line for 70 % of the albums not owned on a copy of the
# master's library, where its tracks' rule gives 67 % and takes a sampler from
# Various Artists. The rest the header reads by a primary key, which a load
# builds before the change of place.
RELEASE_GROUP_INDEX = "uq_mb_release_group_gid"


def album_header(album: str) -> str:
    """SELECT of that header for the albums row aliased `album`: (position,
    name, join_phrase, artist_id), a row a name and always one at least.
    `position` is the credit's, NULL where the name is not a credit's;
    `artist_id` is NULL for a name that opens no artist. A phantom's is the row
    bound to his MBID or of his name; its page reads the tracklist's spelling of
    him too (credits.album_credit_live)."""
    nobody = ", ".join(f"'{m}'" for m in SPECIAL_PURPOSE_MBIDS)

    def his(mbid: str, name: str) -> str:
        return (f"CASE WHEN {mbid} NOT IN ({nobody}) THEN "
                f"COALESCE((SELECT hm.artist_id FROM artist_mbids hm WHERE hm.mbid = {mbid}), "
                f"(SELECT hn.id FROM artists hn WHERE hn.name = {name})) END")
    indexed = f"to_regclass('{RELEASE_GROUP_INDEX}') IS NOT NULL"
    return f"""
        WITH own AS MATERIALIZED (
            SELECT EXISTS (SELECT 1 FROM album_variants hv WHERE hv.album_id = {album}.id) AS held),
        cr AS MATERIALIZED (
            SELECT ac.position, ac.name, ac.join_phrase, ac.artist_id
              FROM album_credits ac
             WHERE ac.album_id = {album}.id AND ac.release_group = {album}.musicbrainz_id
               AND (SELECT held FROM own)
            UNION ALL
            SELECT cn.position, cn.name, COALESCE(cn.join_phrase, ''), {his('cm.gid', 'cm.name')}
              FROM mb_release_group cg
              JOIN mb_artist_credit_name cn ON cn.artist_credit = cg.artist_credit
              JOIN mb_artist cm ON cm.id = cn.artist
             WHERE cg.gid = {album}.musicbrainz_id AND NOT (SELECT held FROM own) AND EXISTS ({DUMP_HELD_SQL})
               AND {indexed}
            UNION ALL
            SELECT wc.position, wc.credited_as, wc.join_phrase, {his('wc.artist', 'wc.artist_name')}
              FROM mbws_answers wa
              JOIN mbws_credits wc ON wc.owner_kind = 'release_group' AND wc.owner = wa.target
             WHERE wa.kind = 'release_group' AND wa.mbid = {album}.musicbrainz_id AND wa.status <> 'unknown'
               AND NOT (SELECT held FROM own) AND NOT EXISTS ({DUMP_HELD_SQL})),
        ht AS MATERIALIZED (
            SELECT hf.track_id FROM album_variants hv JOIN owned_files hf ON hf.album_variant_id = hv.id
             WHERE hv.album_id = {album}.id
            UNION
            SELECT hr.track_id FROM album_tracks hr
             WHERE hr.album_id = {album}.id AND NOT (SELECT held FROM own)),
        hd AS MATERIALIZED (
            SELECT cr.position, cr.name, cr.artist_id,
                   CASE WHEN cr.position = max(cr.position) OVER ()
                        THEN (SELECT z.join_phrase FROM cr z ORDER BY z.position DESC LIMIT 1)
                        ELSE cr.join_phrase END AS join_phrase
              FROM cr
             WHERE NOT (cr.position <= COALESCE((SELECT min(z.position) FROM cr z WHERE z.join_phrase ~ ';'), -1)
                        AND EXISTS (SELECT 1 FROM track_credits hc JOIN ht ON ht.track_id = hc.track_id
                                     WHERE hc.artist_id = cr.artist_id AND hc.role = 'composer')
                        AND NOT EXISTS (SELECT 1 FROM track_artists hp JOIN ht ON ht.track_id = hp.track_id
                                         WHERE hp.artist_id = cr.artist_id)))
        SELECT hd.position, hd.name, hd.join_phrase, hd.artist_id FROM hd
        UNION ALL
        SELECT NULL, COALESCE(minted.name, most.name, 'Various Artists'), '',
               CASE WHEN minted.name IS NULL THEN most.id ELSE minted.id END
          FROM (VALUES (1)) one
          LEFT JOIN LATERAL (
               SELECT ha.name, CASE WHEN hk.mbid NOT IN ({nobody}) THEN ha.id END AS id
                 FROM album_artists hk JOIN artists ha ON ha.id = hk.artist_id
                WHERE hk.album_id = {album}.id AND hk.role = 'primary' AND NOT (SELECT held FROM own)
                  AND EXISTS ({DUMP_HELD_SQL}) AND NOT ({indexed})
                ORDER BY ha.name
                LIMIT 1) minted ON TRUE
          LEFT JOIN LATERAL (
               SELECT ha.id, ha.name
                 FROM (SELECT hp.artist_id, count(*) AS n, count(*) OVER () AS several
                         FROM track_artists hp JOIN ht ON ht.track_id = hp.track_id
                        WHERE hp.role = 'primary' GROUP BY hp.artist_id) p
                 JOIN artists ha ON ha.id = p.artist_id
                WHERE p.several = 1 OR p.n * 2 > (SELECT count(*) FROM ht)
                ORDER BY p.n DESC, ha.name
                LIMIT 1) most ON TRUE
         WHERE NOT EXISTS (SELECT 1 FROM hd)"""


def album_artist(album: str) -> str:
    """SQL expression: album_header of the albums row aliased `album` as the
    one line its page's header reads as — what a tile, a list or a history row
    says the album is by."""
    return (f"(SELECT btrim(string_agg(hh.name || hh.join_phrase, '' ORDER BY hh.position)) "
            f"FROM ({album_header(album)}) hh)")


# The cover id of a file whose disk has no picture for it (covers.py)
NO_COVER = "00000000-0000-0000-0000-000000000000"


def album_cover(album: str, copy: str = "NULL") -> str:
    """SQL expression: the covers(id) most files of the album `album` (an
    albums.id expression) wear, those of the copy `copy` (an album_variants.id)
    first. NULL where they have none, and for an artist's loose tracks, which
    share no sleeve (loose_artist)."""
    return (f"(SELECT scf.cover_id FROM album_variants scv JOIN media_files scf ON scf.album_variant_id = scv.id "
            f"JOIN albums sca ON sca.id = scv.album_id AND NOT sca.loose "
            f"WHERE scv.album_id = {album} AND scf.cover_id <> '{NO_COVER}' "
            f"GROUP BY scf.cover_id ORDER BY count(*) FILTER (WHERE scv.id = {copy}) DESC, count(*) DESC, "
            f"scf.cover_id LIMIT 1)")


def shown_cover(mf: str = "mf", av: str = "av", bare: str = "FALSE") -> str:
    """SQL expression: the covers(id) a media_files row aliased `mf`, joined to
    its copy `av`, is shown with: its own, and where its disk has none — a
    damaged file, one nobody gave a picture — the one its album's other files
    wear (album_cover), its own copy's first. It is read here each time and
    never stored on the file: it follows them. NO_COVER where they have none
    either. `bare`: when a NULL, a file still to look for, is one its disk
    gave nothing for."""
    return (f"CASE WHEN {mf}.cover_id = '{NO_COVER}' OR ({mf}.cover_id IS NULL AND {bare}) "
            f"THEN COALESCE({album_cover(f'{av}.album_id', f'{av}.id')}, {mf}.cover_id) ELSE {mf}.cover_id END")


def owned_rank(alias: str, style: str = "psycopg") -> str:
    """ORDER BY term ahead of best_rip_order: the copy the active output
    plays natively first. A variant at the HQPlayer that IS the output
    (param `hqp_id`, its hqp_endpoints id — NULL when another output is
    active or that HQPlayer's library was never imported,
    playback.manager.active_hqp_endpoint) outranks the local files, which
    outrank copies at other HQPlayers (those play only as streams); a copy
    that is not here now (`here` false: away, or under a folder that does
    not answer — HERE) comes last, and is never a way in: a caller that
    picks a copy to open takes rank 3 for "none here". The row needs
    album_variants' location and hqp_endpoint_id, and `here` (ALBUM_FILES).
    `style` names the placeholder syntax: psycopg's %(name)s or
    SQLAlchemy's :name."""
    e = "%(hqp_id)s" if style == "psycopg" else ":hqp_id"
    return (f"CASE WHEN NOT {alias}.here THEN 3 "
            f"WHEN {alias}.location = 'hqplayer' "
            f"AND {alias}.hqp_endpoint_id = {e} THEN 0 "
            f"WHEN {alias}.location = 'local' THEN 1 ELSE 2 END")


# ---------------------------------------------------------------------------
# What a rip's quality badge says
# ---------------------------------------------------------------------------
# Hi-res is lossless past CD on either axis — more than 16 bits, or more than
# 48 kHz: JEITA's definition, and the one the hi-res stores label by. A 24/44.1
# rip is hi-res and so is DSD (1 bit at MHz rates); 16/48 (DAT) is CD-class.
# Every badge — the album header, an edition card, Now Playing — and the
# quality gate below are this one expression, so no two can call the same file
# different things.

def rip_quality(lossless: str, sample_rate: str, bit_depth: str) -> str:
    """SQL expression naming a rip 'hi-res', 'lossless' or 'lossy' from its
    three columns. Over several rips pass BOOL_OR of the flag and the maxima
    of the lossless ones only (`MAX(...) FILTER (WHERE is_lossless)`): either
    axis alone makes a rip hi-res, so the best rip decides."""
    return (f"CASE WHEN {lossless} AND ({bit_depth} > 16 OR {sample_rate} > 48000) "
            f"THEN 'hi-res' WHEN {lossless} THEN 'lossless' ELSE 'lossy' END")


# ---------------------------------------------------------------------------
# The year and quality gates: one predicate each for Discovery's engine
# (discovery_engine.TOOLS) and the CLI's track filter (track_filter.py)
# ---------------------------------------------------------------------------
# Year: the album's release year; a track has the years of its albums, and an
# album with no year matches no range. An open end binds as the outermost year.

YEAR_GATE = "al.release_year BETWEEN :year_from AND :year_to"


def year_params(year_from, year_to) -> dict:
    return {"year_from": 0 if year_from is None else year_from,
            "year_to": 9999 if year_to is None else year_to}


# Quality: a track's tier is its best copy's — a copy here or at the HQPlayer
# (owned_files) — so a CD rip owned beside a 24/96 one is hi-res. "Lossless"
# means lossless or better, the way a listener filters lossy out; "Lossy" is a
# track with no lossless copy, the one to replace. A track with no copy (a
# phantom, which plays as a stream) has no tier: what a stream delivers is the
# serving provider's, known only once it plays, so no quality gate passes it.

QUALITY_TIERS = ("lossy", "lossless", "hi-res")


def quality_params(tier: str) -> dict:
    """A tier's choice as the gate's two lists: some copy is one of
    `quality_in`, and no copy is one of `quality_above`."""
    if tier not in QUALITY_TIERS:
        raise ValueError(f"quality is one of {', '.join(QUALITY_TIERS)}, not {tier!r}")
    lo = QUALITY_TIERS.index(tier)
    hi = 0 if tier == "lossy" else len(QUALITY_TIERS) - 1
    return {"quality_in": list(QUALITY_TIERS[lo:hi + 1]),
            "quality_above": list(QUALITY_TIERS[hi + 1:])}


QUALITY_GATE = (
    "EXISTS (SELECT 1 FROM owned_files oq WHERE oq.track_id = t.id AND "
    f"{rip_quality('oq.is_lossless', 'oq.sample_rate', 'oq.bit_depth')} "
    "= ANY(CAST(:quality_in AS text[])) AND NOT EXISTS ("
    "SELECT 1 FROM owned_files oq2 WHERE oq2.track_id = t.id AND "
    f"{rip_quality('oq2.is_lossless', 'oq2.sample_rate', 'oq2.bit_depth')} "
    "= ANY(CAST(:quality_above AS text[]))))")


# One track's files from both places files live — the per-track form of
# ALBUM_FILES below. `track`: a tracks.id expression; TRACK_FILES names it
# by the param %(tid)s, for a play/queue by track uuid.
def track_files(track: str) -> str:
    return f"""
    SELECT mf.id, av.location, av.hqp_endpoint_id, COALESCE(mf.absent_since, av.absent_since) AS absent_since,
           {HERE} AS here, mf.is_lossless, mf.sample_rate, mf.bit_depth, mf.file_path AS path
    FROM media_files mf
    JOIN album_variants av ON av.id = mf.album_variant_id
    WHERE mf.track_id = {track}
    UNION ALL
    SELECT hf.id, av.location, av.hqp_endpoint_id, av.absent_since, true,
           hf.is_lossless, hf.sample_rate, hf.bit_depth, hf.hqp_path
    FROM hqp_library_files hf
    JOIN album_variants av ON av.id = hf.album_variant_id
    WHERE hf.track_id = {track}
"""


TRACK_FILES = track_files("%(tid)s::uuid")

# Every file of one album (%(id)s) from both places files live — a row per
# media_files / hqp_library_files entry with the variant's location and
# endpoint and whether the file opens now (`here`, HERE: param `gone`), so a
# picker can rank copies with owned_rank + best_rip_order. `id` is the row's
# id IN ITS TABLE; read it with `location`.
ALBUM_FILES = f"""
    SELECT mf.id, av.location, av.hqp_endpoint_id, COALESCE(mf.absent_since, av.absent_since) AS absent_since,
           {HERE} AS here, mf.track_id, mf.album_variant_id, mf.is_lossless, mf.sample_rate,
           mf.bit_depth, mf.duration_seconds, mf.disc, mf.disc_number, mf.track_number,
           mf.raw_album, mf.file_format, mf.file_path AS path
    FROM media_files mf
    JOIN album_variants av ON av.id = mf.album_variant_id
    WHERE av.album_id = %(id)s::uuid
    UNION ALL
    SELECT hf.id, av.location, av.hqp_endpoint_id, av.absent_since, true,
           hf.track_id, hf.album_variant_id, hf.is_lossless, hf.sample_rate,
           hf.bit_depth, hf.duration_seconds, hf.disc, hf.disc_number, hf.track_number,
           hf.raw_album, hf.file_format, hf.hqp_path
    FROM hqp_library_files hf
    JOIN album_variants av ON av.id = hf.album_variant_id
    WHERE av.album_id = %(id)s::uuid
"""


def song_disc(file: str) -> str:
    """The disc of its album a song is on: what the canon says (`disc`), else
    the file's own number."""
    return f"COALESCE({file}.disc, {file}.disc_number)"


def song_place(file: str) -> str:
    """What a list of an album has one row for, as DISTINCT ON terms: a song on
    a disc. A concert's CD and its DVD are the same songs, each one track, and
    where a card holds both the canon says the disc of every file of it
    (card_names.disc_numbers); it says none where a second row would be the
    same song of another rip."""
    return f"{file}.track_id, {file}.disc"


def song_count(album: str) -> str:
    """How many rows the list of an owned album has."""
    return f"""(SELECT count(DISTINCT ({song_place('sc')}))::int
                  FROM (SELECT track_id, disc, album_variant_id FROM media_files UNION ALL
                        SELECT track_id, disc, album_variant_id FROM hqp_library_files) sc
                  JOIN album_variants scv ON scv.id = sc.album_variant_id
                 WHERE scv.album_id = {album})"""


def song_order(file: str, title: str, loose: str) -> str:
    """ORDER BY terms of an album's songs, one file `file` of ALBUM_FILES for
    each: what the page lists is what plays, and what a session keeps. An
    artist's loose tracks (`loose`) have no positions: A–Z."""
    return (f"CASE WHEN {loose} THEN lower({title}) END, {song_disc(file)} NULLS LAST, "
            f"{file}.disc_number NULLS LAST, {file}.track_number NULLS LAST, {title}")

# ---------------------------------------------------------------------------
# Embedding similarity queries (track-centric, picks representative media_file)
# ---------------------------------------------------------------------------

EMBEDDING_SIMILARITY_SELECT = """\
    SELECT mf_rep.id, t.title, a.name as artist,
           mf_rep.album_title as album,
           (SELECT g.name FROM album_genres ag JOIN genres g ON g.id = ag.genre_id
            WHERE ag.album_id = mf_rep.album_id ORDER BY ag.count DESC NULLS LAST LIMIT 1) as genre,
           mf_rep.duration_seconds, mf_rep.track_number,
           mf_rep.sample_rate, mf_rep.bit_depth, mf_rep.is_lossless"""


def embedding_similarity_from(file_gate: str) -> str:
    """The FROM of a track-centric similarity query: a track is shown by one
    owned file, a present copy first, then its best rip. `file_gate` (" AND …"
    over `mf`, `av` and `al`, or "") narrows the files that may show it: a
    track with none such has no row, so an HNSW scan under the query's LIMIT
    walks on past it."""
    return f"""\
    FROM tracks t
    JOIN embeddings e ON e.track_id = t.id
    JOIN track_artists ta ON t.id = ta.track_id AND ta.role = 'primary'
    JOIN artists a ON ta.artist_id = a.id
    JOIN LATERAL (
        SELECT mf.id, mf.duration_seconds, mf.track_number,
               mf.sample_rate, mf.bit_depth, mf.is_lossless,
               al.title as album_title, al.id as album_id
        FROM media_files mf
        JOIN album_variants av ON mf.album_variant_id = av.id
        JOIN albums al ON av.album_id = al.id
        WHERE mf.track_id = t.id{file_gate}
        ORDER BY (COALESCE(mf.absent_since, av.absent_since) IS NOT NULL), {best_rip_order('mf')}
        LIMIT 1
    ) mf_rep ON true"""


# ---------------------------------------------------------------------------
# The names search's whole-word arm
# ---------------------------------------------------------------------------
# The strict word similarity a name's word must reach and the weight its
# score takes — a prefix's 0.85, so a whole word and a prefix tie and
# ownership breaks the tie (at 0.8 an owned "Johann Sebastian Bach" ranked
# 33rd behind phantom names that start with "bach"; CREDITS-1 Q13). The
# score and the retrieve both compare with WORD_ARM_MIN themselves: `<<%`
# alone reads the session's pg_trgm.strict_word_similarity_threshold
# (default 0.5), and a fragment it let in scores 0 — which the dominance cut
# keeps when nothing scores more. Discovery's run_search sets the threshold
# to WORD_ARM_MIN only so that the GIN index hands over no more rows than
# the predicate keeps. Shared by Discovery's names source and the
# assistant's name matcher (assistant_queries), so "Mozart" finds Wolfgang
# Amadeus Mozart on both.
WORD_ARM_MIN = 0.6
WORD_ARM_WEIGHT = 0.85


def word_arm(q: str, col: str) -> str:
    """The arm's score for query placeholder `q` against `col`: zero below
    WORD_ARM_MIN, so a word fragment another branch retrieved is not lifted
    by it either."""
    return (f"CASE WHEN strict_word_similarity({q}, {col}) >= {WORD_ARM_MIN} "
            f"THEN {WORD_ARM_WEIGHT} * strict_word_similarity({q}, {col}) ELSE 0 END")


def word_retrieve(q: str, col: str, style: str = "sqlalchemy") -> str:
    """The arm's retrieve: `<<%` for the GIN index, the comparison for the
    threshold whatever the session's setting. `style` 'psycopg' doubles the
    operator's percent sign for a string psycopg2 formats."""
    op = "<<%%" if style == "psycopg" else "<<%"
    return f"({q} {op} {col} AND strict_word_similarity({q}, {col}) >= {WORD_ARM_MIN})"


# ---------------------------------------------------------------------------
# What a person typed, against a name and against a title
# ---------------------------------------------------------------------------
# One rule for Discovery and the assistant (SEARCH-WORDS-1, 2026-12-25).
#
# A title is longer than a name and there are ten times as many, so its words
# are looked for as they are and not by the names' `<<%`, whose index scan
# hands back every title that shares some of a word's trigrams: on 3.4 M
# titles "moon" took 27 ms against 320, "the" 0.25 s against 1.2. What that
# gives up is a misspelt word inside a long title. The words side by side
# weigh a prefix's 0.85, as a whole word of a name does; every word, each
# somewhere in the title, less.
WORDS_APART = 0.7
_WORDS_MAX = 12     # of a longer query, its first twelve

# "rem", "bb king", "acdc" for R.E.M., B.B. King and AC/DC, whose Latin forms
# are "r e m", "b b king" and "ac dc" — and "r.e.m." for REM: the letters of a
# short word apart, and typed initials together. "pink", "asap" for P!nk and
# A$AP, "p nk" and "a ap": a sign written for a letter is a space in the Latin
# form, which finds the name, and the name itself says it was that sign. Each
# is looked for as the words it would be in the index (a pattern that lets a
# space stand anywhere took 60-120 ms of "you" and "in the end", these a few).
# A name takes few words; a longer query would find little by either.
_SPELT_WORDS = 3
_SIGN_FOR = {"i": "[i!¡]", "s": "[s$]"}

# Han, kana and Hangul are read by syllables that many words share: 愛 is "ai",
# and so are the beginnings of Aida and Aime.
_HAN_KANA_HANGUL = "[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uac00-\ud7af]"
_BY_SOUND = re.compile(_HAN_KANA_HANGUL)


# The Latin form drops the sign of "Rain & Snow", as it drops a "+": no word of
# the title answers a typed "and". So it is a word a title may lack, while
# another tells one, and between two words it is read both ways. English alone:
# "und" and "et" would each have to be named here.
_AND_BETWEEN = re.compile(r"(?<=\S) and(?= \S)")


class SearchTooLong(Exception):
    """The database ended a search at its limit (database.search_session, the
    assistant's login). Said to the assistant as it stands: an empty list
    would read as nothing found."""

    def __str__(self) -> str:
        return ("the search took too long and was ended, so what it would have found is not known. "
                "Name an artist, an album or a longer phrase")


def _spellings(words: list[str]) -> list[str]:
    """The Latin forms of a name spelt with its letters apart, or together."""
    if not words or len(words) > _SPELT_WORDS:
        return []
    typed = " ".join(words)
    short = 4 if len(words) == 1 else 3
    out = [" ".join(" ".join(w) if len(w) <= short else w for w in words),
           re.sub(r"\b(\w) (?=\w\b)", r"\1", typed)]
    if len(typed) == 4 and len(words) == 1:
        out.append(f"{typed[:2]} {typed[2:]}")
    elif [len(w) for w in words] == [2, 2]:
        out.append("".join(words))
    return [w for w in dict.fromkeys(out) if w != typed]


def _signs(words: list[str]) -> tuple[list[str], str]:
    """The Latin forms of a name with a sign for its every i, its every s or
    both, and the pattern of the name itself."""
    typed = " ".join(words)
    if not words or len(words) > _SPELT_WORDS:
        return [], ""
    forms = [" ".join(re.sub(f"[{letters}]", " ", typed).split()) for letters in ("i", "s", "is")]
    # a trigram to look for: three letters together, or two that begin a word
    forms = [f for f in dict.fromkeys(forms) if f != typed and re.search(r"\w{3}| \w{2}", f)]
    return forms, "".join(_SIGN_FOR.get(c, "[^[:alnum:]]+" if c == " " else c) for c in typed)


# "metallica one", "adele hello": a title and its artist, each word held by one
# or the other, in any order. The artists come first, being few — for each word
# the names that hold it, those holding more of the words and then the shortest
# ahead ("john williams", of the 5 000 Johns) — and their titles are read for
# the rest. Of two words or more, and only where neither holds them all: a
# title that does is found by itself, and an artist's name alone brings none of
# his titles ("the beatles" is no question about their every song). An artist is
# looked for by the words that tell one: 20 000 names hold a "the".
_HALVES_WORDS = 8
_NO_ONES = frozenset("a an and at by for from in of on or the to with".split())
_HALVES_ARTISTS = 200
_HALVES = {"albums": ("album_artists", "album_id"), "tracks": ("track_artists", "track_id")}


class Match(NamedTuple):
    score: str       # 0..1
    retrieve: str    # what an index serves
    order: str       # the score, cheap enough for a common word's 350 000 titles
    whole: str       # it is named so: it holds every word typed whole (Typed._joined:
                     # side by side) or begins with what was typed, and by its own
                     # letters where the reading is of sounds (_BY_SOUND)


class Typed:
    """`q` as it was typed and `ql`, its Latin form (transliterate.latinize:
    [a-z0-9] and single spaces) — None where it has none ("!!!", "÷"), and it
    is then the name or the title itself or nothing. The clauses bind
    `params`, each name beginning with `key`; `style` 'psycopg' writes them for
    a string psycopg2 formats."""

    def __init__(self, q: str, ql: Optional[str], key: str = "", style: str = "sqlalchemy"):
        self.ql, self._key, self._psycopg = ql, key, style == "psycopg"
        # The likeness is of a text's set of trigrams, each found for every row it
        # is read beside: a word said over adds nothing to it but its letters
        self.params = {f"{key}q": q, f"{key}q_once": " ".join(dict.fromkeys(q.split()))}
        words = list(dict.fromkeys(ql.split()))[:_WORDS_MAX] if ql else []
        # Asked for side by side alone: one word said over ("no no" is no title
        # with a "no"), and one typed word that reads as several, as those of a
        # script without spaces do (aoi is "qing i")
        self._joined = len(words) < 2 or len(re.findall(r"\w+", q)) < 2
        if any(w not in _NO_ONES for w in words):
            words = [w for w in words if w != "and"]
        # The longest first: of the titles another arm brings, most lack it
        self._words = sorted(words, key=len, reverse=True)
        self._by_sound = bool(_BY_SOUND.search(q))
        if not ql:
            return
        self.params[f"{key}ql_once"] = " ".join(dict.fromkeys(ql.split()))
        # As it was typed, and with a sign for its "and"
        said = {"": ql, "_and": _AND_BETWEEN.sub("", ql)}
        self._said = ("", "_and") if said["_and"] != ql else ("",)
        for form in self._said:
            self.params |= {f"{key}ql{form}": said[form], f"{key}pfx{form}": said[form] + "%"}
        for slot, words in [*((f"p{form}", said[form]) for form in self._said), *enumerate(self._words)]:
            self.params[f"{key}in{slot}"] = f"%{words}%"
            self.params[f"{key}w{slot}"] = f"(^| ){words}( |$)"
        # Of what was typed in Latin letters: a reading (qing tian) is no initials
        typed = ql.split() if q.isascii() else []
        self._spelt = _spellings(typed)
        self._signs, signed = _signs(typed)
        for i, form in enumerate(self._spelt):
            self.params |= {f"{key}spelt{i}": form, f"{key}inspelt{i}": f"%{form}%",
                            # not a stretch of a longer spelling: "in" in P.I.N.O.
                            f"{key}wspelt{i}": f"(^|[a-z0-9]{{2}} ){form}( [a-z0-9]{{2}}|$)"}
        for i, form in enumerate(self._signs):
            self.params[f"{key}insigns{i}"] = f"%{form}%"
        if self._signs:
            self.params |= {f"{key}signed": f"^{signed}$",
                            f"{key}wsigned": f"(^|[^[:alnum:]]){signed}([^[:alnum:]]|$)"}

    def _p(self, name: str) -> str:
        return f"%({self._key}{name})s" if self._psycopg else f":{self._key}{name}"

    def _itself(self, col: str) -> Match:
        same = f"{col} = {self._p('q')}"
        score = f"CASE WHEN {same} THEN 1.0 ELSE 0 END"
        return Match(score, f"({same})", score, f"({same})")

    def _holds(self, latin: str, *slots) -> str:
        """The whole words of each slot in `latin`: a word's, or the phrase's
        ('p'). The spaces are spelled out: pg_trgm reads no trigram from `\\m`
        and `\\M`, and a word of two letters then scans the table. The LIKEs
        beside the patterns find nothing of their own: they are read first, at
        a fifth of the price, on every row the trigrams bring for another arm."""
        return " AND ".join([f"{latin} LIKE {self._p(f'in{s}')}" for s in slots]
                            + [f"{latin} ~ {self._p(f'w{s}')}" for s in slots])

    def _begins(self, latin: str) -> str:
        return " OR ".join(f"{latin} LIKE {self._p(f'pfx{form}')}" for form in self._said)

    def _phrase(self, latin: str) -> str:
        """The words side by side."""
        return " OR ".join(f"({self._holds(latin, f'p{form}')})" for form in self._said)

    def _every(self, latin: str) -> str:
        if self._joined:
            return self._phrase(latin)
        words = self._holds(latin, *range(len(self._words)))
        # "on and on", where no other word tells a title, is "On & On" too
        return f"{words} OR {self._phrase(latin)}" if "and" in self._words else words

    def _named(self, held: str, col: Optional[str]) -> str:
        if not self._by_sound:
            return f"({held})"
        return f"(({held}) AND position({self._p('q')} in {col}) > 0)" if col else "false"

    def name(self, latin: str, col: Optional[str] = None) -> Match:
        """A name by its Latin form `latin`: its likeness by trigrams, its
        beginning, a whole word of it, and its letters spelt apart; by the
        name itself, `col` — an alias has only its reading —, its likeness in
        its own script and with signs for letters."""
        p, like = self._p, "%%" if self._psycopg else "%"
        if not self.ql:
            # Trigrams too: an assistant's process without the transliterator
            # reads no Latin form of another script
            same = self._itself(col or latin)
            if not any(c.isalnum() for c in self.params[f"{self._key}q"]):
                return same     # signs have no trigram, and `%` would scan the table for none
            score = f"GREATEST({same.score}, similarity({col or latin}, {p('q_once')}))"
            return Match(score, f"({same.retrieve} OR {col or latin} {like} {p('q_once')})", score, same.whole)
        style = "psycopg" if self._psycopg else "sqlalchemy"
        scores = [f"similarity({latin}, {p('ql_once')})",
                  f"CASE WHEN {self._begins(latin)} THEN {WORD_ARM_WEIGHT} ELSE 0 END",
                  word_arm(p("ql_once"), latin)]
        found = [f"{latin} {like} {p('ql_once')}", self._begins(latin),
                 word_retrieve(p("ql_once"), latin, style)]
        whole = [self._begins(latin), f"({self._every(latin)})"]
        if len(self._said) > 1:
            scores.append(f"CASE WHEN {latin} = {p('ql_and')} THEN 1.0 "
                          f"WHEN {self._phrase(latin)} THEN {WORD_ARM_WEIGHT} ELSE 0 END")
            found.append(whole[-1])
        if not self._joined:
            scores.append(f"CASE WHEN {self._every(latin)} THEN {WORDS_APART} ELSE 0 END")
        if self._spelt:
            slots = [f"spelt{i}" for i in range(len(self._spelt))]
            spelt = " OR ".join(f"({self._holds(latin, slot)})" for slot in slots)
            scores.append(f"CASE WHEN {latin} IN ({', '.join(map(p, slots))}) THEN 1.0 "
                          f"WHEN {spelt} THEN {WORD_ARM_WEIGHT} ELSE 0 END")
            found.append(spelt)
            whole.append(spelt)
        if col:
            scores.append(f"similarity({col}, {p('q_once')})")
            found.append(f"{col} {like} {p('q_once')}")
            if self._signs:
                held = " OR ".join(f"{latin} LIKE {p(f'insigns{i}')}" for i in range(len(self._signs)))
                signed = f"({held}) AND {col} ~ '[!¡$]' AND {col} ~* "
                scores.append(f"CASE WHEN {signed}{p('signed')} THEN 1.0 "
                              f"WHEN {signed}{p('wsigned')} THEN {WORD_ARM_WEIGHT} ELSE 0 END")
                found.append(f"({signed}{p('wsigned')})")
                whole.append(found[-1])
        score = f"GREATEST({', '.join(scores)})"
        return Match(score, f"({' OR '.join(found)})", score, self._named(" OR ".join(whole), col))

    def title(self, latin: str, col: str) -> Match:
        """A title by its Latin form `latin`: its likeness by trigrams, for
        what is misspelt, and its words."""
        if not self.ql:
            return self._itself(col)
        p, like = self._p, "%%" if self._psycopg else "%"
        every = self._every(latin)
        apart = f"WHEN {every} THEN {WORDS_APART} " if not self._joined else ""
        tier = (f"CASE WHEN {latin} IN ({', '.join(p(f'ql{form}') for form in self._said)}) THEN 1.0 "
                f"WHEN {self._begins(latin)} OR {self._phrase(latin)} THEN {WORD_ARM_WEIGHT} "
                f"{apart}ELSE 0 END")
        by_words = f"{self._begins(latin)} OR ({every})"
        alike = f"{latin} {like} {p('ql_once')}"
        likeness = f"similarity({latin}, {p('ql_once')})"
        score = f"GREATEST({likeness}, {tier})"
        named = self._named(by_words, col)
        # A title twice as long is not likelier than its words say, unless it is
        # them over again (Love Love Love), so a common word's titles are cut
        # without reading their likeness
        over = f"{latin} LIKE {p('pfx')} AND btrim(replace({latin}, {p('ql')}, '')) = ''"
        if len(self.ql) < 3:
            # Of two letters the likeness finds nothing the words do not, at
            # a second a query on 3.4 M titles
            return Match(score, f"({by_words})", f"CASE WHEN {over} THEN 1.0 ELSE {tier} END", named)
        # (the arm that brings the most rows is asked of them first: one common
        # word's titles, or what is like a phrase)
        found = [by_words, alike] if len(self._words) == 1 else [alike, by_words]
        return Match(score, f"({' OR '.join(found)})",
                     f"CASE WHEN length({latin}) > {2 * len(self.ql)} "
                     f"THEN CASE WHEN {over} THEN 1.0 ELSE COALESCE(NULLIF({tier}, 0), {likeness}) END "
                     f"ELSE {score} END", named)

    def halves(self, table: str, row: str, latin: str = "{}.title_latin", its: str = "") -> Optional[Match]:
        """A row of `table` (albums, tracks) by its title and its primary
        artist's name together; None where there is nothing to halve. An
        artist's name is matched in the title's stead, so the row is not
        named by what was typed (`whole` is never true). `latin` is the title
        of the row {}, `its` a join it is read over."""
        if not self.ql or self._joined or not 2 <= len(self._words) <= _HALVES_WORDS:
            return None
        link, col = _HALVES[table]
        slots = range(len(self._words))
        tell = [i for i in slots if self._words[i] not in _NO_ONES] or slots

        def named(i) -> str:
            others = " + ".join(f"(hn.name_latin LIKE {self._p(f'in{j}')})::int" for j in slots if j != i)
            return (f"(SELECT hn.id FROM artists hn WHERE {self._holds('hn.name_latin', i)} "
                    f"ORDER BY {others} DESC, length(hn.name_latin), hn.name_latin, hn.id "
                    f"LIMIT {_HALVES_ARTISTS})")

        def shared(title: str) -> str:
            each = " AND ".join(f"(ha.name_latin ~ {self._p(f'w{i}')} OR {title} ~ {self._p(f'w{i}')})"
                                for i in slots)
            return f"{each} AND NOT ({self._every('ha.name_latin')}) AND NOT ({self._every(title)})"

        score = (f"COALESCE((SELECT max(GREATEST({WORDS_APART}, "
                 f"similarity(ha.name_latin || ' ' || {latin.format(row)}, {self._p('ql_once')}))) "
                 f"FROM {link} hl JOIN artists ha ON ha.id = hl.artist_id {its.format(row)}"
                 f"WHERE hl.{col} = {row}.id AND hl.role = 'primary' AND {shared(latin.format(row))}), 0)")
        # An array, which is read once whatever the row is joined with: as an IN
        # it is a join of its own, and the planner made the set anew for every
        # owned track ("for you", 295 s of a library's 38 000)
        found = (f"{row}.id = ANY(ARRAY(SELECT ht.id FROM ({' UNION '.join(named(i) for i in tell)}) hn "
                 f"JOIN artists ha ON ha.id = hn.id "
                 f"JOIN {link} hl ON hl.artist_id = ha.id AND hl.role = 'primary' "
                 f"JOIN {table} ht ON ht.id = hl.{col} {its.format('ht')}"
                 f"WHERE {shared(latin.format('ht'))}))")
        return Match(score, found, score, "false")


# An album is named after what it is, its files by their own tags: "Sunset",
# where the album is called what it was issued as, and "Vol. 2 (CD 1)" still
# find it, below what its title does (CARD-NAME-1). The files' tags and not
# their copy's (album_variants.raw_title), which two discs of one folder share.
# A tag is read by the key the files' indexes have it under, in its own
# script: it has no reading of its own.
TAG_WEIGHT = 0.5
_FILES = ("media_files", "hqp_library_files")


def _tags_of(album: str) -> str:
    """The album tags its files carry, each once: `raw_album` and its key."""
    return "(" + " UNION ".join(
        f"SELECT f.album_key, f.raw_album FROM {files} f JOIN album_variants v ON v.id = f.album_variant_id "
        f"WHERE v.album_id = {album}" for files in _FILES) + ")"


class TypedAlbum(Typed):
    """What was typed, and it against the tags of an album's files: they
    answer only what asks for an album (album, album_halves)."""

    def __init__(self, q: str, ql: Optional[str], key: str = "", style: str = "sqlalchemy"):
        super().__init__(q, ql, key, style)
        self._tag = Typed(q, fold(q)[:255] or None, f"{key}tag_", style)
        self.params |= self._tag.params

    @staticmethod
    def _either(title: Optional[Match], tag: Optional[Match]) -> Optional[Match]:
        if title is None or tag is None:
            return title
        return Match(f"GREATEST({title.score}, {TAG_WEIGHT} * {tag.score})", f"({title.retrieve} OR {tag.retrieve})",
                     f"GREATEST({title.order}, {TAG_WEIGHT} * {tag.score})", f"({title.whole} OR {tag.whole})")

    def album(self, row: str) -> Match:
        """An album by its title, and weaker by a file's tag."""
        found = self._tag.title("f.album_key", "f.raw_album").retrieve
        its = self._tag.title("g.album_key", "g.raw_album")
        tags = f"FROM {_tags_of(f'{row}.id')} g"
        files = " UNION ".join(f"SELECT v.album_id FROM {files} f JOIN album_variants v ON v.id = f.album_variant_id "
                               f"WHERE {found}" for files in _FILES)
        return self._either(self.title(f"{row}.title_latin", f"{row}.title"), Match(
            f"COALESCE((SELECT max({its.score}) {tags}), 0)", f"{row}.id = ANY(ARRAY({files}))", "",
            f"EXISTS (SELECT 1 {tags} WHERE {its.whole})"))

    def album_halves(self, row: str) -> Optional[Match]:
        """An album by its artist's name with its title, or with a file's tag."""
        return self._either(self.halves("albums", row), self._tag.halves(
            "albums", row, "{}_g.album_key", f"JOIN LATERAL {_tags_of('{0}.id')} {{0}}_g ON true "))


# ---------------------------------------------------------------------------
# Human engagement gate
# ---------------------------------------------------------------------------
# Anything that fans out per artist — one Last.fm call each — must be gated on
# a signal linear in human behaviour, and so must every coverage figure that
# reports on it. `track_artists` alone is not such a signal: the phantom
# tracklist mint credits every slot to its own artist, so on a dump node that
# column names a quarter-million stubs nobody asked about.
#
# Owned file OR completed, unskipped listen (the scrobble rule) — the listen
# arm is what makes streamed phantoms count in the catalog-less mode.
#
# Written as a set, not as correlated EXISTS on `artists`: both arms are driven
# from the small side (owned_files, listening_history), so it costs one pass
# instead of one index probe per artist row — 63 ms against 5.3 s here.

ARTIST_ENGAGED_SET = """\
        SELECT ta.artist_id FROM track_artists ta
          JOIN owned_files f ON f.track_id = ta.track_id
        UNION
        SELECT ta.artist_id FROM track_artists ta
          JOIN listening_history lh ON lh.track_id = ta.track_id
         WHERE lh.completed AND NOT lh.skipped"""

# ---------------------------------------------------------------------------
# Various Artists (correlates against an `artists` row aliased `a`)
# ---------------------------------------------------------------------------
# MusicBrainz's "Various Artists" (the first of canon.positional
# .SPECIAL_PURPOSE_ARTISTS): the credit of every compilation, no artist. Its
# page shows the compilations owned here and nothing it would have to fan out
# for — its discography is every compilation MusicBrainz has (the shelf's
# sync: 219 s, 40 000 groups), its Last.fm text describes no one — so no
# phantom shelf is read or synced for it and Last.fm is never asked of it
# (B-410). Known by its MBID, never its name.
VARIOUS_ARTISTS_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"
# All of them, whom a credit names and who are nobody: canon.match
# .SPECIAL_PURPOSE_ARTISTS, which imports this module's importers
# (tests/test_tile_names_db.py holds the two lists equal).
SPECIAL_PURPOSE_MBIDS = (
    VARIOUS_ARTISTS_MBID,                      # and in brackets:
    "f731ccc4-e22a-43af-a747-64213329e088",    # anonymous
    "33cf029c-63b0-41a0-9855-be2a3665fb3b",    # data
    "314e1c25-dde7-4e4d-b2f4-0a7b9f7c56dc",    # dialogue
    "eec63d3c-3b81-4ad4-b1e4-7c147d4d2b61",    # no artist
    "9be7f096-97ec-4615-8957-8d40b5dcbc41",    # traditional
    "125ec42a-7229-4250-afc5-e057484327fe",    # unknown
)
ARTIST_VARIOUS = f"""EXISTS (SELECT 1 FROM artist_mbids vam
                 WHERE vam.artist_id = a.id AND vam.mbid = '{VARIOUS_ARTISTS_MBID}'::uuid)"""

# ---------------------------------------------------------------------------
# The Latin form of a name in another script, for who cannot read it
# ---------------------------------------------------------------------------
# Said beside the name, never in its place (LATIN-NAME-1): MusicBrainz's word
# alone, read with the rows a page reads anyway — never our transliteration
# (artists.name_latin, the search's), and never stored, as a slice or a newer
# dump brings another. A fragment and no SQL function: nothing in the schema
# depends on it, so the rule changes with the code that shows it.

# A letter no Latin alphabet has: \w less the digits, "_" and the Latin
# letters with their modifiers. Under PostgreSQL's own Unicode rules, as
# compare_key is, whatever locale the database was made in; no POSIX class by
# its name, whose colons text() reads as a bind parameter.
_LATIN_LETTERS = (r"A-Za-z\u00AA\u00BA\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u02FF\u1D00-\u1DBF\u1E00-\u1EFF"
                  r"\u2071\u207F\u212A\u212B\u2160-\u2188\u2C60-\u2C7F\uA722-\uA7FF\uAB30-\uAB64"
                  r"\uFB00-\uFB06\uFF21-\uFF3A\uFF41-\uFF5A")
_SIGNS = "''’ʼʹʺ′″"         # what a soft or a hard sign leaves in a romanization


def _beyond_latin(name: str) -> str:
    return rf"""{name} COLLATE "pg_unicode_fast" ~ '(?![\d_{_LATIN_LETTERS}])\w'"""


def _in_latin(name: str) -> str:
    return f"({name} ~ '[{_LATIN_LETTERS}]' AND NOT {_beyond_latin(name)})"


def _words(name: str) -> str:
    return rf"ARRAY(SELECT w FROM regexp_split_to_table(f_unaccent({name}), '\s+') w ORDER BY w)"


def mb_latin_name(m: str, name: str) -> str:
    """SQL expression: the Latin form MusicBrainz has for `name`, the name as
    the card writes it, by its artist's mb_artist row `m`. NULL for a name in
    Latin letters, and for one that is not that artist's (a joint credit bound
    to one of its people, a garbled tag). In this order: his primary English
    alias, but for a legal name (alias type 2), which is not the one he plays
    under; his own name, where the card wears an alias of it; his sort name.
    A person's is turned round ("Vysotsky, Vladimir"), and for a name in Han,
    kana or Hangul only loses its comma ("Ikeda, Masanori": the family name
    stands first there too), but where the legal name has the very same words:
    that is their order in English ("Yumi Matsutoya"). The apostrophe of a
    soft sign goes ("Troll'")."""
    sort = f"{m}.sort_name"
    english = (f"SELECT lna.name FROM mb_artist_alias lna WHERE lna.artist = {m}.id "
               "AND lna.locale = 'en' AND lna.primary_for_locale")
    plain = (f"CASE WHEN {name} ~ '[ьъЬЪ]' AND {name} !~ '[{_SIGNS}]' "
             f"THEN translate({sort}, '{_SIGNS}', '') ELSE {sort} END")
    return rf"""CASE WHEN {_beyond_latin(name)}
              AND (f_unaccent({m}.name) = f_unaccent({name})
                   OR EXISTS (SELECT 1 FROM mb_artist_alias lna
                               WHERE lna.artist = {m}.id AND f_unaccent(lna.name) = f_unaccent({name})))
         THEN coalesce(
              ({english} AND lna.type IS DISTINCT FROM 2 AND {_in_latin("lna.name")}
                ORDER BY lna.id LIMIT 1),
              CASE WHEN {_in_latin(f"{m}.name")} THEN {m}.name END,
              CASE WHEN NOT {_in_latin(sort)} THEN NULL
                   WHEN {sort} !~ ',' THEN {plain}
                   WHEN coalesce({m}.type, 1) <> 1 OR {sort} ~ ',.*,' THEN NULL
                   WHEN {name} ~ '{_HAN_KANA_HANGUL}' THEN coalesce(
                        ({english} AND {_words("lna.name")} = {_words(f"replace({sort}, ',', ' ')")}
                          ORDER BY lna.id LIMIT 1),
                        regexp_replace({sort}, '\s*,\s*', ' '))
                   ELSE regexp_replace({plain}, '^\s*(.*?)\s*,\s*(.*?)\s*$', '\2 \1') END)
         END"""


# The same for an `artists` row aliased `a`, by the MBIDs it is bound to: only
# where each of them gives the same form, as mb_artist_gender reads theirs.
# The outer test spares a name in Latin letters every read.
ARTIST_LATIN = f"""(CASE WHEN {_beyond_latin("a.name")} THEN
          (SELECT CASE WHEN count(*) = count(lnf.form) AND min(lnf.form) = max(lnf.form) THEN min(lnf.form) END
             FROM artist_mbids lnb
             LEFT JOIN mb_artist lnm ON lnm.gid = lnb.mbid
            CROSS JOIN LATERAL (SELECT {mb_latin_name("lnm", "a.name")} AS form) lnf
            WHERE lnb.artist_id = a.id) END)"""

# ---------------------------------------------------------------------------
# Owned vs phantom (correlates against an `artists` row aliased `a`)
# ---------------------------------------------------------------------------
# The product's definition of a phantom artist, and the `is_owned` of the
# artist/discovery surfaces: any owned file — here or at the HQPlayer
# (owned_files) — crediting them in ANY role, or naming them as its composer,
# or an owned album MusicBrainz credits to them (album_credits, B-278: Lustmord
# on "Stalker", on none of its tracks). A featured artist on a track you own
# is owned — the UI shows them undimmed — so `role = 'primary'` is the wrong
# line here.

# An owned album MusicBrainz credits the artist on: the credit of the album's
# current group (album_credits' readers' rule).
ARTIST_ALBUM_CREDITED = """EXISTS (SELECT 1 FROM album_credits ac
                  JOIN albums cal ON cal.id = ac.album_id AND cal.musicbrainz_id = ac.release_group
                  JOIN album_variants cav ON cav.album_id = ac.album_id
                  JOIN owned_files f ON f.album_variant_id = cav.id
                 WHERE ac.artist_id = a.id)"""

# An owned file names him as its composer
ARTIST_CREDIT_OWNED = """EXISTS (SELECT 1 FROM track_credits tc
                  JOIN owned_files f ON f.track_id = tc.track_id
                 WHERE tc.artist_id = a.id)"""


def artist_owned_given(performs: str) -> str:
    """ARTIST_OWNED with its first arm — an owned file names him as a
    performer — given as `performs`: a page's rows read it from a set of
    their own artists (routers/artists' tiles), where the per-row arm walks
    every track of an artist not owned. The other two arms are a credit's
    few rows."""
    return f"""({performs}
     OR {ARTIST_CREDIT_OWNED}
     OR {ARTIST_ALBUM_CREDITED})"""


ARTIST_OWNED = artist_owned_given("""EXISTS (SELECT 1 FROM track_artists ta
                     JOIN owned_files f ON f.track_id = ta.track_id
                    WHERE ta.artist_id = a.id)""")

# The same rule in set form: the ids of the owned artists, driven from the
# owned files (about 1 % of the tracks), so its cost is theirs whatever the
# planner estimates. Per row, ARTIST_OWNED stops at an owned artist's first
# owned file but walks every track of a phantom, and the planner hashes it
# only where it expects many rows. A count of phantoms, or any pass that
# judges every artist, therefore takes this set. The per-row form is for one
# artist; a page's row of many (the similar tiles) reads the performing arm
# from a set of its own artists (artist_owned_given). Discovery's filters and sorts and the
# assistant's name match keep it, as a measured exception. When to use which,
# and the measurements: DATABASE_ARCHITECTURE § "An owned artist is one rule
# in two forms". Read the set with NOT EXISTS (an anti-join). NOT IN reads no row
# once the set holds a NULL. album_credits names an artist it has no row for as
# a NULL, which is filtered here, and the anti-join stays exact even without
# that filter. tests/test_artist_kin_db.py holds the two forms to one set.
ARTIST_OWNED_SET = """SELECT ta.artist_id FROM owned_files f
                      JOIN track_artists ta ON ta.track_id = f.track_id
                    UNION
                    SELECT tc.artist_id FROM owned_files f
                      JOIN track_credits tc ON tc.track_id = f.track_id
                    UNION
                    SELECT ac.artist_id FROM album_credits ac
                      JOIN albums cal ON cal.id = ac.album_id AND cal.musicbrainz_id = ac.release_group
                      JOIN album_variants cav ON cav.album_id = ac.album_id
                      JOIN owned_files f ON f.album_variant_id = cav.id
                     WHERE ac.artist_id IS NOT NULL"""

# The owned albums and tracks as ids to join by, where a search's order asks it
# of every row it finds: the query's workers do a join, and a guard in the first
# sort key takes the parallel plan away (3.4 M tracks: "you" 236 ms, 559 with
# the guard, 339 with the join where the old order then took 348). An artist's
# is no list to join (100 ms to build): ARTIST_OWNED, of the few found.
OWNED_IDS = {
    "album": "SELECT DISTINCT album_id AS id FROM album_variants",
    "track": "SELECT DISTINCT track_id AS id FROM owned_files",
}

# A credit (track_credits) is no performing credit: the composer of an owned
# file is owned — no phantom (ARTIST_OWNED) — while every engagement gate
# above reads track_artists alone, so he engages nothing. The tiles and the
# page name him by what he did here: an owned credit and no owned
# performance.
ARTIST_COMPOSER_ONLY = """(NOT EXISTS (SELECT 1 FROM track_artists ta
                          JOIN owned_files f ON f.track_id = ta.track_id
                         WHERE ta.artist_id = a.id)
     AND EXISTS (SELECT 1 FROM track_credits tc
                   JOIN owned_files f ON f.track_id = tc.track_id
                  WHERE tc.artist_id = a.id))"""

# Owned, and on no owned track: a composer, or an artist MusicBrainz credits
# an owned album to and no file names. He engages nothing — no slice, no
# background bio — so what his page has comes from the page itself (an opened
# page asks Last.fm, lastfm.ask_page, as every artist's does since
# LASTFM-LAZY-1).
ARTIST_UNPERFORMED = f"""(NOT EXISTS (SELECT 1 FROM track_artists ta
                          JOIN owned_files f ON f.track_id = ta.track_id
                         WHERE ta.artist_id = a.id)
     AND (EXISTS (SELECT 1 FROM track_credits tc
                    JOIN owned_files f ON f.track_id = tc.track_id
                   WHERE tc.artist_id = a.id)
          OR {ARTIST_ALBUM_CREDITED}))"""

# How long the source's verdict on an entity keeps it out of a planner
# (external_metadata `em`, its updated_at the time it was asked). It expires
# because none of these are permanent facts: a Last.fm HTTP 500 is a bad
# minute, an artist absent today gets added tomorrow, a bio no one wrote today
# gets written — without a window the first bad answer we ever got about an
# entity is the last answer we ever accept. An error is kept 7 days; a "not
# found" and a "found, no bio" (`success` with no text stored) a year (the
# owner's word of 2026-12-15, LASTFM-WORKER-2: 90 days until then) — a node
# asks the network's share of Last.fm again for a page it said is not there
# once a year, not four times. The window is read here alone: a verdict's
# updated_at stays when it was asked, so no row changes with it.
#
# No attempt counter and no exponential curve: a repeated failure refreshes
# updated_at, so the window itself already spaces the retries.
VERDICT_KEPT = {"error": "7 days", "not_found": "1 year"}
NEGATIVE_CACHE_WINDOW = f"""
    AND em.updated_at > NOW() - (CASE em.fetch_status
                                     WHEN 'error' THEN INTERVAL '{VERDICT_KEPT["error"]}'
                                     ELSE INTERVAL '{VERDICT_KEPT["not_found"]}' END)
"""

# A part of Last.fm's answer on an artist (aliased `a`) kept past the Worker's
# word on how long it may be (artist_bios' info_/tags_/similar_expires_at,
# LASTFM-WORKER-2): asked again by the top set and by a page (the full set) or
# a show (the bio) — a refreshed copy, never a static one (the terms' 4.3.4).
# The info's clock only where a text is stored: a page with no bio is Last.fm's
# "no bio", which waits out its year (NEGATIVE_CACHE_WINDOW). A refresh Last.fm
# answered "not found" or with an error waits out that verdict's window too,
# every part of it: the copy stays as it was, and is not asked again each pass.
_NO_RECENT_MISS = """NOT EXISTS (SELECT 1 FROM external_metadata em
                      WHERE em.entity_type = 'artist' AND em.entity_id = a.id::text
                        AND em.source = 'lastfm' AND em.metadata_type = 'bio'
                        AND em.fetch_status IN ('not_found', 'error')""" + NEGATIVE_CACHE_WINDOW + ")"
ARTIST_INFO_EXPIRED = f"""(EXISTS (SELECT 1 FROM artist_bios abx
                 WHERE abx.artist_id = a.id AND abx.source = 'lastfm' AND abx.info_expires_at <= now()
                   AND (abx.summary IS NOT NULL OR abx.content IS NOT NULL))
     AND {_NO_RECENT_MISS})"""
ARTIST_TAGS_EXPIRED = f"""(EXISTS (SELECT 1 FROM artist_bios abx
                 WHERE abx.artist_id = a.id AND abx.source = 'lastfm' AND abx.tags_expires_at <= now())
     AND {_NO_RECENT_MISS})"""
# The similars' clock where his row has none — they were stored before it
# (lastfm.backfill_similar asks the top set's, a bio or not): their answer's
# day and the Worker's longest
ARTIST_SIMILAR_EXPIRED = f"""(coalesce((SELECT abx.similar_expires_at FROM artist_bios abx
                WHERE abx.artist_id = a.id AND abx.source = 'lastfm'),
               a.last_similar_sync + INTERVAL '30 days') <= now()
     AND {_NO_RECENT_MISS})"""
# Any of the three: the top set's step takes him again
ARTIST_LASTFM_EXPIRED = f"({ARTIST_INFO_EXPIRED} OR {ARTIST_TAGS_EXPIRED} OR {ARTIST_SIMILAR_EXPIRED})"

# Whether an artist (aliased `a`) was asked of Last.fm under a spelling it
# no longer asks by — his `reask` mark (lastfm_folded_ask_v1, B-407): every
# call of his is due, whatever he holds and whatever Last.fm said of that
# spelling, until its word on the new one (lastfm.LastFmService._answered).
ARTIST_REASK = """EXISTS (SELECT 1 FROM external_metadata em
                 WHERE em.entity_type = 'artist' AND em.entity_id = a.id::text
                   AND em.source = 'lastfm' AND em.metadata_type = 'reask')"""

# Whether Last.fm is due to be asked for the bio of an `artists` row aliased
# `a`: no text of one stored (a row of its page and counts alone is no bio,
# B-27) and no verdict of the source within its window, the stored text past
# the Worker's word (ARTIST_INFO_EXPIRED), or his reask mark —
# the precondition of the background step's top set and of every on-request
# ask (lastfm.ask_page, ask_shown). Never of Various Artists (ARTIST_VARIOUS),
# a reask mark or not, nor his full set or similars below, and LASTFM_TOP_SET
# never names him: where each ask's artists are chosen.
ARTIST_BIO_DUE = f"""NOT {ARTIST_VARIOUS}
     AND ((NOT EXISTS (SELECT 1 FROM artist_bios ab
                    WHERE ab.artist_id = a.id AND ab.source = 'lastfm'
                      AND (ab.summary IS NOT NULL OR ab.content IS NOT NULL))
     AND NOT EXISTS (SELECT 1 FROM external_metadata em
                      WHERE em.entity_type = 'artist' AND em.entity_id = a.id::text
                        AND em.source = 'lastfm' AND em.metadata_type = 'bio'""" \
    + NEGATIVE_CACHE_WINDOW + "))\n     OR " + ARTIST_INFO_EXPIRED + "\n     OR " + ARTIST_REASK + ")"

# Whether an artist (aliased `a`) of whom only the bio was fetched — the
# `info` row a passive show leaves (lastfm.enrich_artist, LASTFM-LAZY-1) —
# still owes the full set: unless Last.fm's verdict on the full fetch is an
# error within its window, which the row would otherwise re-ask every pass.
ARTIST_FULL_OWED = f"""NOT {ARTIST_VARIOUS}
     AND EXISTS (SELECT 1 FROM external_metadata em
                 WHERE em.entity_type = 'artist' AND em.entity_id = a.id::text
                   AND em.source = 'lastfm' AND em.metadata_type = 'info')
     AND NOT EXISTS (SELECT 1 FROM external_metadata em
                      WHERE em.entity_type = 'artist' AND em.entity_id = a.id::text
                        AND em.source = 'lastfm' AND em.metadata_type = 'bio'
                        AND em.fetch_status = 'error'""" + NEGATIVE_CACHE_WINDOW + ")"

# Which of Last.fm's three artist calls an artist (aliased `a`) still lacks,
# as the columns `info`, `tags`, `similar` (LASTFM-LAZY-1): getInfo while his
# bio is due; getTopTags where a passive show fetched the bio alone (the
# `info` row) or nothing was ever fetched; getSimilar where none was ever
# answered (`last_similar_sync`) and Last.fm's last verdict on the name is
# not a miss or an error within its window; the tags and the similars also
# once past the Worker's word on them (ARTIST_TAGS_EXPIRED,
# ARTIST_SIMILAR_EXPIRED). All three while his reask mark stands. An opened
# page and the top set's fill ask exactly these, each counted.
ARTIST_LASTFM_LACKS = f"""
       ({ARTIST_BIO_DUE}) AS info,
       ({ARTIST_FULL_OWED}
        OR (NOT {ARTIST_VARIOUS} AND ({ARTIST_REASK} OR {ARTIST_TAGS_EXPIRED}))
        OR ({ARTIST_BIO_DUE}
            AND NOT EXISTS (SELECT 1 FROM artist_tags at
                             WHERE at.artist_id = a.id AND at.source = 'lastfm'))) AS tags,
       (NOT {ARTIST_VARIOUS}
        AND ({ARTIST_REASK}
             OR {ARTIST_SIMILAR_EXPIRED}
             OR (a.last_similar_sync IS NULL
                 AND NOT EXISTS (SELECT 1 FROM external_metadata em
                                  WHERE em.entity_type = 'artist' AND em.entity_id = a.id::text
                                    AND em.source = 'lastfm' AND em.metadata_type = 'bio'
                                    AND em.fetch_status IN ('not_found', 'error')""" + NEGATIVE_CACHE_WINDOW + """)))) AS similar"""

# An artist nothing credits — no track, no album, no credit, no album credit — correlated
# against an `artists` row aliased {a}: the clause every sweep of artists
# carries (track_credits.artist_id RESTRICTs, so one without it fails).
ARTIST_UNCREDITED = """NOT EXISTS (SELECT 1 FROM track_artists ta WHERE ta.artist_id = {a}.id)
              AND NOT EXISTS (SELECT 1 FROM album_artists aa WHERE aa.artist_id = {a}.id)
              AND NOT EXISTS (SELECT 1 FROM track_credits tc WHERE tc.artist_id = {a}.id)
              AND NOT EXISTS (SELECT 1 FROM album_credits ac WHERE ac.artist_id = {a}.id)"""

# The owner said nothing of the artist's photo: he set none and refused none.
# Asked beside ARTIST_UNCREDITED by every sweep that is no act of his own (a
# canon's pass, a derive), against an `artists` row aliased {a}.
ARTIST_PHOTO_NOT_HIS = """NOT EXISTS (SELECT 1 FROM artist_photos op WHERE op.artist_id = {a}.id AND op.source = 'owner')
              AND NOT EXISTS (SELECT 1 FROM artist_photo_refusals opr WHERE opr.artist_id = {a}.id)"""

# Whether Last.fm is due to be asked for the text of a `genres` row aliased
# `g`: none stored and no verdict within its window, or the stored one past the
# Worker's word on it (LASTFM-WORKER-2). Asked only by an opened genre page
# (lastfm.ask_genre, LASTFM-LAZY-1).
GENRE_TEXT_DUE = """((NOT EXISTS (SELECT 1 FROM genre_descriptions gd
                    WHERE gd.genre_id = g.id AND gd.source = 'lastfm')
     AND NOT EXISTS (SELECT 1 FROM external_metadata em
                      WHERE em.entity_type = 'genre' AND em.entity_id = g.id::text
                        AND em.source = 'lastfm' AND em.metadata_type = 'description'""" \
    + NEGATIVE_CACHE_WINDOW + """))
     OR (EXISTS (SELECT 1 FROM genre_descriptions gd
                  WHERE gd.genre_id = g.id AND gd.source = 'lastfm' AND gd.expires_at <= now())
         AND NOT EXISTS (SELECT 1 FROM external_metadata em
                          WHERE em.entity_type = 'genre' AND em.entity_id = g.id::text
                            AND em.source = 'lastfm' AND em.metadata_type = 'description'
                            AND em.fetch_status IN ('not_found', 'error')""" + NEGATIVE_CACHE_WINDOW + """)))"""

# ---------------------------------------------------------------------------
# The top set: the artists Last.fm is asked about AHEAD (LASTFM-LAZY-1)
# ---------------------------------------------------------------------------
# The node's share of the network's lookups (the Worker's word, lastfm.share)
# cannot fetch every engaged artist ahead, and a person reads few of them: the background fetches the
# artists of the person's own listening, the rest are asked when shown
# (lastfm.ask_page / ask_shown). Ranked by the listening time of the last
# LASTFM_TOP_DAYS (completed, unskipped listens, native and imported) of each
# track's primary artists, then by owned duration (a track once, whatever
# copies it has); K is the smallest count whose artists hold
# LASTFM_TOP_COVER of that listening, clamped to [FLOOR, CEILING] — so a node
# with no recent listening ranks by owned duration alone and takes the floor.
# The clamps from the master's own listening (2026-11-30): 31 artists held
# 80 % of its 90 days (56 held 90 %), 2–3 of them new each month. A set's
# first fill costs three requests an artist: the ceiling's 300 fit the
# background's 350 of one month, the floor's 150 leave it room.
# Columns: artist_id, rank (1 = first).
LASTFM_TOP_DAYS = 90
LASTFM_TOP_COVER = 0.8
LASTFM_TOP_FLOOR = 50
LASTFM_TOP_CEILING = 100

LASTFM_TOP_SET = f"""
        WITH listened AS (
            SELECT ta.artist_id, sum(lh.duration_listened) AS secs
              FROM listening_history lh
              JOIN track_artists ta ON ta.track_id = lh.track_id AND ta.role = 'primary'
             WHERE lh.completed AND NOT lh.skipped
               AND lh.started_at > now() - INTERVAL '{LASTFM_TOP_DAYS} days'
             GROUP BY ta.artist_id
        ), owned AS (
            SELECT ta.artist_id, sum(o.secs) AS secs
              FROM (SELECT DISTINCT ON (f.track_id) f.track_id, f.duration_seconds AS secs
                      FROM owned_files f ORDER BY f.track_id) o
              JOIN track_artists ta ON ta.track_id = o.track_id AND ta.role = 'primary'
             GROUP BY ta.artist_id
        ), ranked AS (
            SELECT artist_id,
                   row_number() OVER w AS rank,
                   sum(coalesce(l.secs, 0)) OVER (w ROWS UNBOUNDED PRECEDING) AS covered,
                   sum(coalesce(l.secs, 0)) OVER () AS total
              FROM listened l FULL JOIN owned o USING (artist_id)
             -- never Various Artists (ARTIST_VARIOUS): nothing asks Last.fm of him
             WHERE artist_id NOT IN (SELECT artist_id FROM artist_mbids
                                      WHERE mbid = '{VARIOUS_ARTISTS_MBID}'::uuid)
            WINDOW w AS (ORDER BY coalesce(l.secs, 0) DESC, coalesce(o.secs, 0) DESC, artist_id)
        )
        SELECT artist_id, rank FROM ranked
         WHERE rank <= (SELECT LEAST({LASTFM_TOP_CEILING}, GREATEST({LASTFM_TOP_FLOOR},
                                     coalesce(min(rank) FILTER (WHERE total > 0
                                                  AND covered >= {LASTFM_TOP_COVER} * total), 0)))
                          FROM ranked)"""


# ---------------------------------------------------------------------------
# When a listening session was the live queue
# ---------------------------------------------------------------------------
# A Play from Listening history goes on with the session it plays (B-503): it
# is the active one again, so it may have been the live queue more than once.
# listening_sessions.live_spans holds those spans once that happened; NULL is
# a session never continued, its one span from started_at to ended_at — open
# while it is the active one. LEAST: a card generated from imported listens
# carries their times, never checked against each other.

def live_spans(session: str) -> str:
    """The tstzmultirange of the times the listening_sessions row aliased
    `session` was the live queue."""
    return (f"COALESCE({session}.live_spans, tstzmultirange(tstzrange("
            f"LEAST({session}.started_at, {session}.ended_at), {session}.ended_at, '[]')))")
