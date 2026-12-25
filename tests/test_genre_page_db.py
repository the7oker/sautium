"""The genre page (UI-READS-1): the same artists, figures and popular tracks
as the queries it had before (QUERY-AUDIT-1 § 3.6: 11 s cold, 1.35 s warm on
the master's copy), read through the stored tag key (109_tag_name_key.sql)
and driven from the owned files; the artists come a page at a time, the
stat line counting all of them. One column changes on purpose: is_owned is
the product's one rule (sql_queries.ARTIST_OWNED_SET) — an artist owned
through a composer's credit is owned here as on his own page.

The database is real (conftest.scratch_dsn); OLD_* are the queries of dev
main 97c3cbb8, kept here as the identity's other side."""

import sys
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import mb_fakes  # noqa: E402

MIGRATIONS = Path(__file__).resolve().parent.parent / "desktop" / "migrations"

OLD_ARTISTS = """
    WITH g AS (
        SELECT id, regexp_replace(LOWER(name), '[^a-z0-9]', '', 'g') AS norm
        FROM genres WHERE id = %(id)s::uuid
    ),
    via_tag AS (
        SELECT a.id::text AS id, a.name, COALESCE(at.weight, 0)::int AS lastfm_weight,
               0::int AS track_count, 0::int AS plays
        FROM artists a
        JOIN artist_tags at ON at.artist_id = a.id
        JOIN tags ag ON ag.id = at.tag_id
        WHERE regexp_replace(LOWER(ag.name), '[^a-z0-9]', '', 'g') = (SELECT norm FROM g)
          AND COALESCE(at.weight, 0) >= 10
    ),
    via_track AS (
        SELECT a.id::text AS id, a.name, 0::int AS lastfm_weight,
               COUNT(DISTINCT t.id)::int AS track_count,
               COALESCE(SUM(lps.play_count), 0)::int AS plays
        FROM artists a
        JOIN track_artists ta ON ta.artist_id = a.id AND ta.role = 'primary'
        JOIN tracks t ON t.id = ta.track_id
        LEFT JOIN local_play_stats lps ON lps.track_id = t.id
        WHERE EXISTS (
            SELECT 1 FROM owned_files mf
            JOIN album_variants av ON av.id = mf.album_variant_id
            JOIN album_genres ag ON ag.album_id = av.album_id
            WHERE mf.track_id = t.id AND ag.genre_id = (SELECT id FROM g)
        )
        GROUP BY a.id, a.name
        HAVING COUNT(DISTINCT t.id) >= 5
    )
    SELECT id, name, MAX(lastfm_weight)::int AS weight, MAX(track_count)::int AS track_count,
           MAX(plays)::int AS plays,
           EXISTS (SELECT 1 FROM owned_files mf
                   JOIN track_artists ta ON ta.track_id = mf.track_id
                   WHERE ta.artist_id = u.id::uuid) AS is_owned
    FROM (SELECT * FROM via_tag UNION ALL SELECT * FROM via_track) u
    GROUP BY id, name
    ORDER BY weight DESC, track_count DESC, plays DESC, name
"""

OLD_COUNTS = """
    SELECT COUNT(DISTINCT t.id)::int AS tracks, COUNT(DISTINCT al.id)::int AS albums
    FROM track_artists ta
    JOIN tracks t ON t.id = ta.track_id
    JOIN owned_files mf ON mf.track_id = t.id
    JOIN album_variants av ON av.id = mf.album_variant_id
    JOIN albums al ON al.id = av.album_id
    WHERE ta.role = 'primary' AND ta.artist_id::text = ANY(%(ids)s)
"""


def _old_popular() -> str:
    from sql_queries import HERE, best_rip_order, owned_rank
    return f"""
    WITH g AS (
        SELECT id, regexp_replace(LOWER(name), '[^a-z0-9]', '', 'g') AS norm
        FROM genres WHERE id = %(id)s::uuid
    ),
    artist_weights AS (
        SELECT a.id AS artist_id, MAX(at.weight)::int AS weight
        FROM artists a
        JOIN artist_tags at ON at.artist_id = a.id
        JOIN tags tg ON tg.id = at.tag_id
        WHERE regexp_replace(LOWER(tg.name), '[^a-z0-9]', '', 'g') = (SELECT norm FROM g)
        GROUP BY a.id
    ),
    track_pop AS (
        SELECT tm.track_id, SUM(lr.listen_count) AS listens
        FROM track_mbids tm
        JOIN lb_recording lr ON lr.recording_mbid = tm.recording_mbid
        GROUP BY tm.track_id
    ),
    candidates AS (
        SELECT DISTINCT ON (t.id)
               t.id::text AS track_id,
               CASE WHEN f.location = 'local' THEN f.id END AS media_file_id,
               f.location::text AS location, t.title, al.title AS album, a.name AS artist,
               f.duration_seconds AS duration,
               GREATEST(CASE WHEN bool_or(ag.album_id IS NOT NULL) OVER (PARTITION BY t.id)
                             THEN 100 ELSE 0 END,
                        COALESCE(aw.weight, 0))::int AS relevance_pct,
               COALESCE(lps.play_count, 0)::int AS local_plays,
               COALESCE(tp.listens, 0)::bigint AS lb_listens
        FROM tracks t
        JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
        JOIN artists a ON a.id = ta.artist_id
        JOIN (
            SELECT mf.id, mf.track_id, mf.duration_seconds, mf.is_lossless, mf.sample_rate, mf.bit_depth,
                   av.location, av.hqp_endpoint_id, {HERE} AS here, av.album_id
            FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
            UNION ALL
            SELECT hf.id, hf.track_id, hf.duration_seconds, hf.is_lossless, hf.sample_rate, hf.bit_depth,
                   av.location, av.hqp_endpoint_id, true, av.album_id
            FROM hqp_library_files hf JOIN album_variants av ON av.id = hf.album_variant_id
        ) f ON f.track_id = t.id
        JOIN albums al ON al.id = f.album_id
        LEFT JOIN album_genres ag ON ag.album_id = f.album_id AND ag.genre_id = (SELECT id FROM g)
        LEFT JOIN artist_weights aw ON aw.artist_id = ta.artist_id
        LEFT JOIN local_play_stats lps ON lps.track_id = t.id
        LEFT JOIN track_pop tp ON tp.track_id = t.id
        ORDER BY t.id, {owned_rank('f')}, {best_rip_order('f')}
    )
    SELECT track_id, media_file_id, location, title, album, artist, duration,
           lb_listens > 0 AS from_listenbrainz
    FROM candidates
    WHERE relevance_pct > 0 AND (lb_listens > 0 OR local_plays > 0)
    ORDER BY CASE WHEN lb_listens > 0 THEN 0 ELSE 1 END,
             lb_listens * relevance_pct DESC, local_plays * relevance_pct DESC, title
    LIMIT 5
"""


class _Lib:
    def __init__(self, cur):
        self.cur = cur
        self.n = 0
        self.hqp = None

    def genre(self, name: str) -> str:
        gid = str(uuid.uuid4())
        self.cur.execute("INSERT INTO genres (id, name) VALUES (%s, %s)", (gid, name))
        return gid

    def artist(self, name: str, **tags) -> str:
        aid = str(uuid.uuid4())
        self.cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (aid, name))
        for tag, weight in tags.items():
            self.tag(aid, tag.replace("_", " "), weight)
        return aid

    def tag(self, artist: str, name: str, weight: int) -> None:
        self.cur.execute("INSERT INTO tags (id, name) VALUES (%s, %s) ON CONFLICT (name) DO NOTHING",
                         (str(uuid.uuid4()), name))
        self.cur.execute("INSERT INTO artist_tags (artist_id, tag_id, weight, source) "
                         "SELECT %s, id, %s, 'lastfm' FROM tags WHERE name = %s", (artist, weight, name))

    def album(self, artist: str, title: str, tracks, genre=None, owned="file") -> list:
        """`tracks`: (plays, listens) per track; owned 'file', 'hqp' or None
        (a phantom's tracklist)."""
        album = str(uuid.uuid4())
        self.cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (album, title))
        if genre:
            self.cur.execute("INSERT INTO album_genres (album_id, genre_id, source) VALUES (%s, %s, 'lastfm')",
                             (album, genre))
        variant = None
        if owned == "file":
            self.cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) RETURNING id",
                             (album, f"/music/{title}"))
            variant = self.cur.fetchone()[0]
        elif owned == "hqp":
            if self.hqp is None:
                self.cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('box') RETURNING id")
                self.hqp = self.cur.fetchone()[0]
            self.cur.execute("INSERT INTO album_variants (album_id, directory_path, location, hqp_endpoint_id) "
                             "VALUES (%s, %s, 'hqplayer', %s) RETURNING id", (album, f"/smb/{title}", self.hqp))
            variant = self.cur.fetchone()[0]
        ids = []
        for i, (plays, listens) in enumerate(tracks):
            self.n += 1
            tid = str(uuid.uuid4())
            ids.append(tid)
            self.cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tid, f"{title} {i + 1}"))
            self.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                             (tid, artist))
            self.cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, length_ms) "
                             "VALUES (%s, %s, 1, %s, 200000)", (album, tid, i + 1))
            if owned == "file":
                self.cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, duration_seconds) "
                                 "VALUES (%s, %s, %s, 200)", (tid, variant, f"/music/{title}/{i + 1:02d}.flac"))
            elif owned == "hqp":
                self.cur.execute("INSERT INTO hqp_library_files (track_id, album_variant_id, hqp_path, "
                                 "duration_seconds) VALUES (%s, %s, %s, 200)",
                                 (tid, variant, f"/smb/{title}/{i + 1:02d}.flac"))
            if plays:
                self.cur.execute("INSERT INTO local_play_stats (track_id, play_count) VALUES (%s, %s)",
                                 (tid, plays))
            if listens:
                mbid = str(uuid.uuid4())
                self.cur.execute("INSERT INTO track_mbids (recording_mbid, track_id) VALUES (%s, %s)", (mbid, tid))
                self.cur.execute("INSERT INTO lb_recording (recording_mbid, listen_count, user_count, dump_version) "
                                 "VALUES (%s, %s, 1, '20261201-000000')", (mbid, listens))
        return ids


@pytest.fixture
def lib(scratch_dsn, monkeypatch):
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    import lastfm
    from routers import genres
    monkeypatch.setattr(lastfm, "ask_genre", lambda genre_id, name: None)
    monkeypatch.setattr(genres, "active_hqp_endpoint", lambda: None)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE genres, tags, hqp_endpoints, lb_recording, local_play_stats CASCADE")
        yield _Lib(cur)
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def scene(lib):
    """A genre whose artists come by every road and none: tag keys spelled
    three ways, the five-track rule, a tag too light, a phantom, a composer
    owned through his credit alone, a copy at the HQPlayer, a track on an
    album of the genre and on one that is not."""
    hiphop = lib.genre("Hip-Hop")
    rock = lib.genre("Rock")
    alpha = lib.artist("Alpha", hip_hop=80)
    a1, _a2 = lib.album(alpha, "Alpha Tape", [(0, 1000), (3, 0)], genre=hiphop)
    bravo = lib.artist("Bravo")
    b = lib.album(bravo, "Bravo Set", [(1, 50)] + [(1, 0)] * 5, genre=hiphop)
    lib.album(bravo, "Bravo Best Of", [(0, 0)], genre=None)
    # the best-of's copy of a track of the set: the tag is read over every copy
    lib.cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path) "
                    "SELECT %s, id, '/music/Bravo Best Of/09.flac' FROM album_variants "
                    "WHERE directory_path = '/music/Bravo Best Of'", (b[2],))
    charlie = lib.artist("Charlie")
    lib.tag(charlie, "Hip Hop", 50)
    lib.tag(charlie, "hip-hop", 60)
    lib.album(charlie, "Charlie LP", [(2, 0)] + [(0, 0)] * 4, genre=hiphop)
    delta = lib.artist("Delta", hip_hop=5)
    lib.album(delta, "Delta Single", [(10, 0)])
    echo = lib.artist("Echo", hip_hop=30)
    lib.album(echo, "Echo Phantom", [(0, 0)] * 3, owned=None)
    foxtrot = lib.artist("Foxtrot", hip_hop=20)
    lib.cur.execute("INSERT INTO track_credits (track_id, role, artist_id, source, position) "
                    "VALUES (%s, 'composer', %s, 'tag', 0)", (a1, foxtrot))
    golf = lib.artist("Golf", hip_hop=40)
    lib.album(golf, "Golf At The Box", [(0, 200)], owned="hqp")
    hotel = lib.artist("Hotel", hip_hop=30)
    lib.album(hotel, "Hotel Rock", [(4, 0)], genre=rock)
    rocker = lib.artist("Rocker", rock=90)
    lib.album(rocker, "Rocker Hits", [(7, 70)], genre=rock)
    return {"genre": hiphop, "rock": rock, "foxtrot": foxtrot}


def _old(lib, genre_id):
    from db_pool import db_query, db_query_one
    from scanner import gone_prefixes
    artists = db_query(OLD_ARTISTS, {"id": genre_id})
    counts = db_query_one(OLD_COUNTS, {"ids": [a["id"] for a in artists]})
    popular = db_query(_old_popular(), {"id": genre_id, "hqp_id": None, "gone": gone_prefixes()})
    return artists, counts, popular


def _without(rows, key):
    return [{k: v for k, v in r.items() if k != key} for r in rows]


@pytest.mark.parametrize("which", ["genre", "rock"])
def test_the_page_reads_what_it_read_before_but_who_is_owned(lib, scene, monkeypatch, which):
    from routers import genres
    monkeypatch.setattr(genres, "ARTISTS_SHOWN", 100)
    genre_id = scene[which]
    old_artists, old_counts, old_popular = _old(lib, genre_id)
    page = genres.get_genre(genre_id)

    # `latin` came later (LATIN-NAME-1): nothing beside a name in Latin letters
    assert _without(page["artists"], "is_owned") == \
        [{**r, "latin": None} for r in _without(old_artists, "is_owned")]
    assert (page["artist_count"], page["track_count"], page["album_count"]) == \
        (len(old_artists), old_counts["tracks"], old_counts["albums"])
    old_listenbrainz = any(t.pop("from_listenbrainz") for t in old_popular)
    assert page["popular_tracks"] == old_popular and page["listenbrainz_used"] == old_listenbrainz
    # the one column changed on purpose: the composer, owned by his credit
    changed = {a["name"] for a, o in zip(page["artists"], old_artists) if a["is_owned"] != o["is_owned"]}
    assert changed == ({"Foxtrot"} if which == "genre" else set())


def test_the_scene_is_what_it_says(lib, scene, monkeypatch):
    """The seed reaches every road: so the identity above is not of two
    empty pages."""
    from routers import genres
    monkeypatch.setattr(genres, "ARTISTS_SHOWN", 100)
    page = genres.get_genre(scene["genre"])
    said = [(a["name"], a["weight"], a["track_count"], a["plays"], a["is_owned"]) for a in page["artists"]]
    assert said == [("Alpha", 80, 0, 0, True), ("Charlie", 60, 5, 2, True), ("Golf", 40, 0, 0, True),
                    ("Echo", 30, 0, 0, False), ("Hotel", 30, 0, 0, True), ("Foxtrot", 20, 0, 0, True),
                    ("Bravo", 0, 6, 6, True)]
    assert (page["track_count"], page["album_count"]) == (16, 6)
    assert [t["title"] for t in page["popular_tracks"]] == \
        ["Alpha Tape 1", "Golf At The Box 1", "Bravo Set 1", "Alpha Tape 2", "Charlie LP 1"]


def test_a_composer_owned_through_his_credit_reads_owned_as_on_his_own_page(lib, scene):
    """The artist page's rule (ARTIST_OWNED): owned through a credit is
    owned — the genre page dimmed him (B-391's finding)."""
    from routers import genres
    from db_pool import db_query_one
    from sql_queries import ARTIST_OWNED
    foxtrot = next(a for a in genres.get_genre(scene["genre"])["artists"] if a["id"] == scene["foxtrot"])
    assert foxtrot["is_owned"] is True
    assert db_query_one(f"SELECT {ARTIST_OWNED} AS owned FROM artists a WHERE a.id = %(id)s::uuid",
                        {"id": scene["foxtrot"]})["owned"] is True


def test_the_page_shows_the_first_artists_and_counts_them_all_see_all_brings_the_rest(lib, scene, monkeypatch):
    from routers import genres
    monkeypatch.setattr(genres, "ARTISTS_SHOWN", 100)
    every = genres.get_genre(scene["genre"])["artists"]
    monkeypatch.setattr(genres, "ARTISTS_SHOWN", 3)
    page = genres.get_genre(scene["genre"])
    assert page["artists"] == every[:3] and page["artist_count"] == len(every) == 7
    rest = genres.get_genre_artists(scene["genre"], offset=3)
    assert rest == {"artists": every[3:]}
    assert genres.get_genre_artists(scene["genre"], offset=7) == {"artists": []}


def test_a_genre_with_no_artists_reads_none(lib, scene, monkeypatch):
    from routers import genres
    empty = lib.genre("Polka")
    page = genres.get_genre(empty)
    assert (page["artists"], page["artist_count"], page["track_count"], page["album_count"],
            page["popular_tracks"]) == ([], 0, 0, 0, [])


def test_the_tag_key_is_stored_indexed_and_its_delta_runs_twice(lib):
    """109_tag_name_key.sql on a database from before it (the columns gone,
    their indexes with them): the key comes back, computed for the rows
    already there, and a second run changes nothing."""
    cur = lib.cur
    cur.execute("INSERT INTO tags (id, name) VALUES (%s, 'Nu-Jazz!')", (str(uuid.uuid4()),))
    cur.execute("INSERT INTO genres (id, name) VALUES (%s, 'Nu Jazz')", (str(uuid.uuid4()),))
    cur.execute("ALTER TABLE tags DROP COLUMN name_key")
    cur.execute("ALTER TABLE genres DROP COLUMN name_key")
    delta = (MIGRATIONS / "109_tag_name_key.sql").read_text()
    for _ in range(2):
        cur.execute(delta)
    cur.execute("SELECT t.name_key, g.name_key FROM tags t, genres g "
                "WHERE t.name = 'Nu-Jazz!' AND g.name = 'Nu Jazz'")
    assert cur.fetchone() == ("nujazz", "nujazz")
    cur.execute("SELECT indexname FROM pg_indexes WHERE indexname IN ('idx_tags_name_key', 'idx_genres_name_key') "
                "ORDER BY 1")
    assert [r[0] for r in cur.fetchall()] == ["idx_genres_name_key", "idx_tags_name_key"]
