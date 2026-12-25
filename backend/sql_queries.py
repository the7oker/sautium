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


# A local file opens now when its copy is not away (album_variants.
# absent_since: a Rescan found none of its files) and its path lies under no
# folder the node knows unreachable (param `gone`: scanner.gone_prefixes(),
# the process's recorded observation — an empty array where every folder
# answers, and the query then plans as it did without it). A file in an
# HQPlayer's own library is `here` as it stands (its presence is that
# HQPlayer's). Every row source that feeds a choice of copy computes it as
# the column `here`, which owned_rank reads.

def here(mf: str = "mf", av: str = "av") -> str:
    """The expression, for a media_files row aliased `mf` joined to its
    album_variants row `av`."""
    return (f"({av}.absent_since IS NULL AND NOT EXISTS (SELECT 1 FROM unnest(%(gone)s::text[]) g "
            f"WHERE starts_with({mf}.file_path, g)))")


HERE = here()


def not_here_why(f: str) -> str:
    """SQL expression: why the copy `f` (a row carrying `here` and
    `absent_since`) does not open here now — NULL where it does, 'away'
    where a Rescan set it aside, else 'disk' (its folder does not answer).
    Ranked with the copies that are here first and the away ones last, the
    first row's is the track's: what an album page's row and a play's
    refusal say."""
    return (f"CASE WHEN {f}.here THEN NULL WHEN {f}.absent_since IS NOT NULL THEN 'away' "
            f"ELSE 'disk' END")


def album_away(album: str, variant: str = "NULL") -> str:
    """SQL expression: why no file of the album `album` (an albums.id
    expression) opens here now — 'disk' where a copy of it lies under a
    folder that does not answer, 'away' where every copy is one a Rescan set
    aside — and NULL while a file of it opens (a file in an HQPlayer's
    library is one), or it has no file at all (not owned). `variant`: that
    copy's files alone (the album page's pinned variant). Param `gone`, as
    HERE. THE definition of an album being away: the album payload's `away`
    and every tile's mark are this one expression — none of an album's
    files opens exactly when no track's best copy does (albums._PICKED_FILES
    picks a copy that is here wherever one is)."""
    copy = f"({variant} IS NULL OR xv.id = {variant})"
    return f"""(SELECT CASE WHEN count(*) = 0 OR bool_or(x.here) THEN NULL
                        WHEN bool_or(NOT x.absent) THEN 'disk' ELSE 'away' END
                 FROM (SELECT {here('xm', 'xv')} AS here, xv.absent_since IS NOT NULL AS absent
                         FROM media_files xm JOIN album_variants xv ON xv.id = xm.album_variant_id
                        WHERE xv.album_id = {album} AND {copy}
                       UNION ALL
                       SELECT true, false
                         FROM hqp_library_files xh JOIN album_variants xv ON xv.id = xh.album_variant_id
                        WHERE xv.album_id = {album} AND {copy}) x)"""


def loose_artist(album: str) -> str:
    """SQL expression: the artist whose loose tracks the album `album` (an
    albums alias) is (albums.loose, SINGLES-1 §3.5) — its one credit — and
    NULL for every other album. A tile wears that artist's photo, else the
    first file's art: loose tracks have no sleeve of their own."""
    return (f"CASE WHEN {album}.loose THEN (SELECT lka.artist_id::text FROM album_artists lka "
            f"WHERE lka.album_id = {album}.id AND lka.role = 'primary' LIMIT 1) END")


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
    SELECT mf.id, av.location, av.hqp_endpoint_id, av.absent_since, {HERE} AS here,
           mf.is_lossless, mf.sample_rate, mf.bit_depth
    FROM media_files mf
    JOIN album_variants av ON av.id = mf.album_variant_id
    WHERE mf.track_id = {track}
    UNION ALL
    SELECT hf.id, av.location, av.hqp_endpoint_id, av.absent_since, true,
           hf.is_lossless, hf.sample_rate, hf.bit_depth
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
    SELECT mf.id, av.location, av.hqp_endpoint_id, av.absent_since, {HERE} AS here,
           mf.track_id, mf.album_variant_id, mf.is_lossless, mf.sample_rate,
           mf.bit_depth, mf.duration_seconds, mf.disc_number, mf.track_number,
           mf.file_format, mf.file_path AS path
    FROM media_files mf
    JOIN album_variants av ON av.id = mf.album_variant_id
    WHERE av.album_id = %(id)s::uuid
    UNION ALL
    SELECT hf.id, av.location, av.hqp_endpoint_id, av.absent_since, true,
           hf.track_id, hf.album_variant_id, hf.is_lossless, hf.sample_rate,
           hf.bit_depth, hf.duration_seconds, hf.disc_number, hf.track_number,
           hf.file_format, hf.hqp_path
    FROM hqp_library_files hf
    JOIN album_variants av ON av.id = hf.album_variant_id
    WHERE av.album_id = %(id)s::uuid
"""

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
        ORDER BY (av.absent_since IS NOT NULL), {best_rip_order('mf')}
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
ARTIST_VARIOUS = f"""EXISTS (SELECT 1 FROM artist_mbids vam
                 WHERE vam.artist_id = a.id AND vam.mbid = '{VARIOUS_ARTISTS_MBID}'::uuid)"""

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
