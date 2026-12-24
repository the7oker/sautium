"""Our own similar artists (ARTIST-KIN-1): artist_kin, computed on the node
from what it holds. The pass is idempotent, skips what is current, computes
again on a changed input and follows a merge; the kin arm's fragment reads
ours first and Last.fm's rows only for a seed ours does not answer; the
artist page shows the stated links, the owned neighbours, then those not in
the library, each with its reason.

On a real PostgreSQL built from the migrations — the module's scratch
database — with a planted library: three scenes of eight owned artists, each
scene around its own sound and its own genres, and artists nobody owns that
MusicBrainz files under the same genres. The names are made up. Skipped
without a cluster."""

import itertools
import sys
import threading
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")
sqlalchemy = pytest.importorskip("sqlalchemy")
np = pytest.importorskip("numpy")
pytest.importorskip("scipy")

import mb_fakes  # noqa: E402

MODEL = "5b1f7a52-0c1e-5d2a-9a55-3f1c2d4e6a01"
SCENES = {"dub": ("dub", "reggae"), "bop": ("bebop", "hard bop"), "kraut": ("krautrock", "space rock")}
YEARS = {"dub": 1976, "bop": 1958, "kraut": 1972}
_ids = itertools.count(7000)


def _vector(v) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


class Library:
    """The scratch database as a node with a dump: artists with MusicBrainz
    rows (a credit, a studio album with its tags, year and language), owned
    files and analysed tracks."""

    def __init__(self, cur):
        self.cur = cur
        self.rng = np.random.default_rng(20261209)
        self.centres = {scene: self._unit(self.rng.normal(size=512)) for scene in SCENES}
        self.tags, self.mb, self.credits = {}, {}, {}
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'planted', 512) "
                    "ON CONFLICT DO NOTHING", (MODEL,))
        self.mb_version("20261201-000000")

    @staticmethod
    def _unit(v):
        return v / np.linalg.norm(v)

    def mb_version(self, version: str) -> None:
        """MusicBrainz's rows here are another load's: what says they changed."""
        self.cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', %s) "
                         "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (f'"{version}"',))

    def tag(self, name: str) -> int:
        if name not in self.tags:
            self.tags[name] = next(_ids)
            self.cur.execute("INSERT INTO mb_tag (id, name, ref_count) VALUES (%s, %s, 1)", (self.tags[name], name))
            self.cur.execute("INSERT INTO mb_genre (id, gid, name) VALUES (%s, %s, %s)",
                             (next(_ids), str(uuid.uuid4()), name))
        return self.tags[name]

    def credit(self, names: list, joins: list, uses: int = 10) -> int:
        """A MusicBrainz credit of `names` (already artists here), used
        `uses` times."""
        cid = next(_ids)
        self.cur.execute("INSERT INTO mb_artist_credit (id, name, artist_count, ref_count) VALUES (%s, %s, %s, %s)",
                         (cid, "".join(n + j for n, j in zip(names, joins)), len(names), uses))
        for pos, (name, join) in enumerate(zip(names, joins)):
            self.cur.execute("INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name, join_phrase) "
                             "VALUES (%s, %s, %s, %s, %s)", (cid, pos, self.mb[name], name, join))
        return cid

    def artist(self, name: str, scene: str, owned: bool = True, tracks: int = 3, bound: bool = True,
               year: int = None, language: int = None, sings: bool = False) -> str:
        from uuid_utils import artist_uuid
        aid = str(artist_uuid(name))
        self.cur.execute("INSERT INTO artists (id, name, is_vocalist) VALUES (%s, %s, %s)",
                         (aid, name, "vocal" if sings else None))
        if bound:
            gid = str(uuid.uuid4())
            self.mb[name] = next(_ids)
            self.cur.execute("INSERT INTO mb_artist (id, gid, name, sort_name) VALUES (%s, %s, %s, %s)",
                             (self.mb[name], gid, name, name))
            self.cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, %s)",
                             (gid, aid, "name_exact" if owned else "phantom"))
            self.credits[name] = self.credit([name], [""])
            rg, release = next(_ids), next(_ids)
            self.cur.execute("INSERT INTO mb_release_group (id, gid, name, artist_credit, type) "
                             "VALUES (%s, %s, %s, %s, 1)", (rg, str(uuid.uuid4()), name + " I", self.credits[name]))
            self.cur.execute("INSERT INTO mb_release (id, gid, name, artist_credit, release_group, language) "
                             "VALUES (%s, %s, %s, %s, %s, %s)",
                             (release, str(uuid.uuid4()), name + " I", self.credits[name], rg, language))
            self.cur.execute("INSERT INTO mb_release_country (release, country, date_year) VALUES (%s, 1, %s)",
                             (release, year or YEARS[scene]))
            for weight, genre in zip((5, 3), SCENES[scene]):
                self.cur.execute("INSERT INTO mb_release_group_tag (release_group, tag, count) VALUES (%s, %s, %s)",
                                 (rg, self.tag(genre), weight))
                self.cur.execute("INSERT INTO mb_artist_tag (artist, tag, count) VALUES (%s, %s, %s)",
                                 (self.mb[name], self.tag(genre), weight))
        if owned:
            for n in range(tracks):
                self.track(aid, name, scene, n)
        return aid

    def track(self, aid: str, name: str, scene: str, n: int, featured: str = None) -> str:
        """An owned, analysed track of the artist's, around its scene's sound."""
        tid = str(uuid.uuid4())
        album = str(uuid.uuid4())
        self.cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tid, f"{name} {n}"))
        self.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (tid, aid))
        if featured:
            self.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'featured')",
                             (tid, featured))
        self.cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (album, f"{name} {n}"))
        self.cur.execute("INSERT INTO album_variants (album_id, directory_path, raw_title) VALUES (%s, %s, %s) "
                         "RETURNING id", (album, f"/music/{tid}", f"{name} {n}"))
        self.cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, sample_rate, bit_depth, "
                         "duration_seconds, track_number, disc_number) VALUES (%s, %s, %s, 44100, 16, 200, 1, 1)",
                         (tid, self.cur.fetchone()[0], f"/music/{tid}/01.flac"))
        vector = self._unit(self.centres[scene] + 0.6 * self._unit(self.rng.normal(size=512)))
        self.cur.execute("INSERT INTO embeddings (vector, model_id, track_id) VALUES (%s::vector, %s, %s)",
                         (_vector(vector), MODEL, tid))
        return tid

    def scenes(self) -> dict:
        """Three scenes of eight owned artists: {scene: [artist ids]}."""
        return {scene: [self.artist(f"{scene.title()} {chr(65 + n)}", scene) for n in range(8)] for scene in SCENES}

    def rows(self, artist: str = None) -> list:
        self.cur.execute("""SELECT artist_id::text, kin_artist_id::text, reason::text, side::text, score, position,
                                   detail, xmin::text FROM artist_kin
                             WHERE %(a)s::uuid IS NULL OR artist_id = %(a)s::uuid
                             ORDER BY artist_id, side NULLS FIRST, position, kin_artist_id, reason""", {"a": artist})
        return self.cur.fetchall()

    def ranked(self, artist: str, side: str) -> list:
        return [r[1] for r in self.rows(artist) if r[3] == side]

    def links(self, artist: str) -> set:
        return {(r[1], r[2]) for r in self.rows(artist) if r[3] is None}


@pytest.fixture
def lib(scratch_dsn, monkeypatch):
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    with conn.cursor() as cur:
        cur.execute("""TRUNCATE mb_tag, mb_genre, mb_release_group_tag, mb_artist_tag, mb_release_country,
                                mb_release_unknown_country, mb_release_group_secondary_type_join,
                                embedding_models, similar_artists, listening_history, listening_sessions,
                                mbws_artist_members, hqp_endpoints CASCADE""")
        import artist_kin
        # a planted library is a few dozen tracks: a track's vote goes to its nearest few
        monkeypatch.setattr(artist_kin, "KNN_K", 12)
        yield Library(cur)
    conn.close()
    pool.closeall()
    engine.dispose()


def _round(**kw):
    import artist_kin
    return artist_kin.run_round(**kw)


def _parts(library=0, outward=0, links=0, sittings=0) -> dict:
    """A round's seeds computed in each part."""
    return {"library": library, "outward": outward, "links": links, "sittings": sittings}


def _every(n: int) -> dict:
    return _parts(n, n, n, n)


# ─── the pass ────────────────────────────────────────────────────────────

def test_a_round_lists_each_seeds_scene_first_and_the_next_round_writes_nothing(lib):
    scenes = lib.scenes()
    done = _round()
    assert (done.computed, done.held) == (_every(24), False)
    for scene, artists in scenes.items():
        for a in artists:
            mates = set(artists) - {a}
            ranked = lib.ranked(a, "library")
            # its seven scene mates are its nearest seven, and nobody is its own neighbour
            assert set(ranked[:7]) == mates
            assert a not in ranked
    rows = lib.rows(scenes["dub"][0])
    assert [r[5] for r in rows if r[3] == "library"] == list(range(1, len(rows) + 1))
    assert {r[2] for r in rows[:7]} <= {"sound", "genres", "era"}
    assert all(r[6] == ["dub", "reggae"] for r in rows if r[2] == "genres")
    # a row's score fell with its place
    scores = [r[4] for r in rows]
    assert scores == sorted(scores, reverse=True) and scores[-1] > 0

    before = lib.rows()
    done = _round()
    assert done.computed == _parts() and done.said() is None
    # not a row written again: every xmin as it was
    assert lib.rows() == before


def test_a_changed_input_brings_the_lists_again_and_a_row_that_stayed_is_not_rewritten(lib):
    scenes = lib.scenes()
    _round()
    before = lib.rows()
    # computed again on the same data, a list is written as a diff: a row
    # whose place, score and line stayed keeps its version
    assert _round(force=True).computed == _every(24)
    assert lib.rows() == before

    # a ninth artist comes to the dub scene: files scanned and analysed; its
    # sittings are a new seed's alone (no listen moved)
    new = lib.artist("Dub New", "dub")
    done = _round()
    assert done.computed == _parts(25, 25, 25, 1)
    assert set(lib.ranked(new, "library")[:8]) == set(scenes["dub"])
    assert all(new in lib.ranked(a, "library")[:8] for a in scenes["dub"])

    # MusicBrainz reloaded with another year for one artist: the mark moves
    a = scenes["bop"][0]
    lib.cur.execute("""UPDATE mb_release_country SET date_year = 1999
                        WHERE release IN (SELECT r.id FROM mb_release r WHERE r.artist_credit = %s)""",
                    (lib.credits["Bop A"],))
    assert _round().computed == _parts()          # nothing says the rows changed
    lib.mb_version("20261208-000000")
    assert _round().computed == _parts(25, 25, 25)
    assert not any(r[2] == "era" for r in lib.rows(a) if r[3] == "library")


def test_what_is_no_input_of_the_lists_brings_no_round(lib):
    scenes = lib.scenes()
    far = lib.artist("Far Dub", "dub", owned=False)
    _round()
    # a stream of an artist nobody owns is analysed, a peer's analysis of one arrives
    tid = str(uuid.uuid4())
    lib.cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Streamed')", (tid,))
    lib.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (tid, far))
    lib.cur.execute("INSERT INTO embeddings (vector, model_id, track_id) VALUES (%s::vector, %s, %s)",
                    (_vector(lib._unit(lib.centres["dub"])), MODEL, tid))
    lib.cur.execute("INSERT INTO track_instruments (track_id, instruments, analysis_version) "
                    "VALUES (%s, '{\"piano\": 0.9}', 1)", (tid,))
    # a bio says an artist not owned sings: a line's matter, for the next round another input brings
    lib.cur.execute("UPDATE artists SET is_vocalist = 'vocal' WHERE id = %s", (far,))
    # a binding checked again under another matcher is the same binding
    lib.cur.execute("UPDATE artist_mbids SET confidence = 'overlap_verified' WHERE artist_id = %s", (far,))
    done = _round()
    assert done.computed == _parts()
    lib.cur.execute("SELECT count(*) FROM artist_kin_seeds s JOIN artist_kin k USING (artist_id) "
                    "WHERE s.artist_id = %s AND k.side = 'library'", (scenes["dub"][0],))
    before = lib.cur.fetchone()[0]

    # the vocabulary that says which tags are genres arrives after the dump's load
    lib.cur.execute("INSERT INTO mb_genre (id, gid, name) VALUES (%s, %s, 'ambient dub')", (next(_ids), str(uuid.uuid4())))
    assert _round().computed == _parts(24, 24) and before > 0

    # a stream of an OWNED artist's track no file holds is that artist's sound: an input
    tid = str(uuid.uuid4())
    lib.cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Streamed Too')", (tid,))
    lib.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (tid, scenes["dub"][0]))
    lib.cur.execute("INSERT INTO embeddings (vector, model_id, track_id) VALUES (%s::vector, %s, %s)",
                    (_vector(lib._unit(lib.centres["dub"])), MODEL, tid))
    assert _round().computed == _parts(24)


def test_a_zero_shot_label_read_anew_brings_the_lists_again(lib):
    lib.scenes()
    _round()
    lib.cur.execute("INSERT INTO zero_shot_labels (model_id, label_set, key, prompt, vector) "
                    "VALUES (%s, 'moods', 'calm and relaxing', 'calm music', %s::vector)",
                    (MODEL, _vector(lib._unit(lib.centres["dub"]))))
    assert _round().computed == _parts(24)
    # the same label under another prompt: its id and key stay, every score derived from it moved
    lib.cur.execute("UPDATE zero_shot_labels SET prompt = 'quiet music', vector = %s::vector",
                    (_vector(lib._unit(lib.centres["bop"])),))
    assert _round().computed == _parts(24)
    assert _round().computed == _parts()


def _stream(lib, artist: str, scene: str) -> None:
    """A stream of the artist's track no file holds, analysed."""
    tid = str(uuid.uuid4())
    lib.cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Streamed')", (tid,))
    lib.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (tid, artist))
    lib.cur.execute("INSERT INTO embeddings (vector, model_id, track_id) VALUES (%s::vector, %s, %s)",
                    (_vector(lib._unit(lib.centres[scene])), MODEL, tid))


def test_a_binding_of_an_artist_nobody_owns_computes_the_outward_lists_and_the_links_and_no_library_list(lib):
    """B-419: the phantom canon binds artists nobody owns in every background
    cycle. An MBID is an input of the outward lists (a new candidate) and of
    the links (a new shared credit), never of a library list, whose vote
    graph is the round's dearest step."""
    scenes = lib.scenes()
    seen = _round().inputs
    library = [r for r in lib.rows() if r[3] == "library"]
    far = lib.artist("Far Dub", "dub", owned=False)
    lib.credit(["Far Dub", "Dub A"], [" & ", ""])
    done = _round(since=seen)
    assert (done.computed, done.moved) == (_parts(outward=24, links=24), ["mbids"])
    assert done.said() == "artist kin: outward 24, links 24 seed(s) computed (moved: mbids)"
    # not a library row written: every xmin as it was
    assert [r for r in lib.rows() if r[3] == "library"] == library
    assert far in lib.ranked(scenes["dub"][1], "outward")
    assert (far, "recorded_with") in lib.links(scenes["dub"][0])
    # what the parts wrote is what a whole round writes: a forced one rewrites no row
    rows = lib.rows()
    assert _round(force=True).computed == _every(24)
    assert lib.rows() == rows


def test_a_slice_for_an_artist_nobody_owns_computes_the_outward_lists_and_the_links_and_no_library_list(lib):
    """A node with no dump takes MusicBrainz in slices, for phantom and
    scrobbled names as the canon meets them. A slice is the outward side's
    pool and the links' credits; the library lists read only the owned
    artists' rows, and one that brings none of them moves no library list."""
    lib.scenes()
    lib.cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.db_version'")

    def landed(name: str) -> None:
        lib.cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids, payload_sha256) VALUES (%s, 1, %s)",
                        (name, uuid.uuid4().hex))

    def group(credit: int, name: str, genre: str) -> None:
        rg, release = next(_ids), next(_ids)
        lib.cur.execute("INSERT INTO mb_release_group (id, gid, name, artist_credit, type) VALUES (%s, %s, %s, %s, 1)",
                        (rg, str(uuid.uuid4()), name, credit))
        lib.cur.execute("INSERT INTO mb_release (id, gid, name, artist_credit, release_group) "
                        "VALUES (%s, %s, %s, %s, %s)", (release, str(uuid.uuid4()), name, credit, rg))
        lib.cur.execute("INSERT INTO mb_release_country (release, country, date_year) VALUES (%s, 1, 1977)",
                        (release,))
        lib.cur.execute("INSERT INTO mb_release_group_tag (release_group, tag, count) VALUES (%s, %s, 4)",
                        (rg, lib.tag(genre)))

    landed("dub a")
    seen = _round().inputs
    library = [r for r in lib.rows() if r[3] == "library"]

    # a scrobbled name's slice: an artist here by no row, its credit and album
    landed("far dub")
    far = next(_ids)
    lib.mb["Far Dub"] = far
    lib.cur.execute("INSERT INTO mb_artist (id, gid, name, sort_name) VALUES (%s, %s, 'Far Dub', 'Far Dub')",
                    (far, str(uuid.uuid4())))
    group(lib.credit(["Far Dub"], [""]), "Far Dub I", "dub")
    done = _round(since=seen)
    assert (done.computed, done.moved) == (_parts(outward=24, links=24), ["musicbrainz"])
    assert [r for r in lib.rows() if r[3] == "library"] == library

    # a slice that brings an owned artist's album: the library lists too
    landed("dub b")
    group(lib.credits["Dub B"], "Dub B II", "reggae")
    done = _round(since=done.inputs)
    assert (done.computed, done.moved) == (_parts(24, 24, 24), ["musicbrainz", "owned_musicbrainz"])
    rows = lib.rows()
    assert _round(force=True).computed == _every(24)
    assert lib.rows() == rows


def test_an_owned_artists_new_analysis_computes_the_library_lists_alone(lib):
    scenes = lib.scenes()
    lib.artist("Far Dub", "dub", owned=False)
    seen = _round().inputs
    others = [r for r in lib.rows() if r[3] != "library"]
    assert any(r[3] == "outward" for r in others)
    _stream(lib, scenes["dub"][0], "bop")
    done = _round(since=seen)
    assert (done.computed, done.moved) == (_parts(library=24), ["analysis"])
    assert [r for r in lib.rows() if r[3] != "library"] == others
    rows = lib.rows()
    _round(force=True)
    assert lib.rows() == rows


def test_a_track_two_artists_are_primarily_by_is_no_vote_between_them():
    import artist_kin
    rng = np.random.default_rng(3)
    centre = rng.normal(size=16)
    # two artists far apart in sound, three tracks each, and one track both are primarily by
    own = np.vstack([centre + 0.05 * rng.normal(size=16) for _ in range(3)]
                    + [-centre + 0.05 * rng.normal(size=16) for _ in range(3)])
    joint = rng.normal(size=16)
    T = np.vstack([own, joint, joint]).astype(np.float32)
    art = np.array([0, 0, 0, 1, 1, 1, 0, 1])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(artist_kin, "KNN_K", 1)
        apart = artist_kin.vote_graph(T.copy(), art, np.arange(8), 2)
        shared = artist_kin.vote_graph(T.copy(), art, np.array([0, 1, 2, 3, 4, 5, 6, 6]), 2)
    # read as two tracks, the joint one's rows are each other's nearest; as one track, they are not
    assert apart[0, 1] > 0.3 and shared[0, 1] < apart[0, 1] / 3


def test_the_vote_graph_is_the_formula_whatever_its_blocks(monkeypatch):
    import artist_kin
    rng = np.random.default_rng(5)
    T = rng.normal(size=(40, 16)).astype(np.float32)
    art = np.arange(40) % 6
    track = np.arange(40)
    track[30] = track[3]            # one track two artists are primarily by, its rows blocks apart
    T[30] = T[3]
    monkeypatch.setattr(artist_kin, "KNN_K", 5)
    whole = artist_kin.vote_graph(T.copy(), art, track, 6).toarray()
    monkeypatch.setattr(artist_kin, "KNN_CELLS", 40 * 7)
    assert np.allclose(artist_kin.vote_graph(T.copy(), art, track, 6).toarray(), whole)

    X = T - T.mean(axis=0)
    X /= np.linalg.norm(X, axis=1, keepdims=True)
    S = (X @ X.T).astype(np.float64)
    np.fill_diagonal(S, -np.inf)
    S[3, 30] = S[30, 3] = -np.inf
    cast = np.zeros((6, 6))
    for r in range(40):
        for c in np.argsort(-S[r])[:5]:
            if art[r] != art[c]:
                cast[art[r], art[c]] += max(S[r, c], 0)
    tracks = np.bincount(art, minlength=6)
    assert np.allclose(whole, (cast + cast.T) / np.sqrt(np.outer(tracks, tracks)), atol=1e-5)


def test_a_line_names_only_what_is_true_of_the_pair(lib):
    scenes = lib.scenes()
    seed, singer, mute = scenes["dub"][0], scenes["kraut"][0], scenes["bop"][0]
    # every artist's releases have a language; three share a rare one, two of them sing
    lib.cur.execute("UPDATE mb_release SET language = 120")
    lib.cur.execute("UPDATE mb_release SET language = 441 WHERE artist_credit = ANY(%s)",
                    ([lib.credits[n] for n in ("Dub A", "Kraut A", "Bop A")],))
    lib.cur.execute("UPDATE artists SET is_vocalist = 'vocal' WHERE id = ANY(%s::uuid[])", ([seed, singer],))
    _round()
    rows = {r[1]: r for r in lib.rows(seed) if r[3] == "library"}
    # far in sound and genre, near by the language both sing in
    assert (rows[singer][2], rows[singer][6]) == ("language", ["Ukrainian"])
    # the third does not sing, is of another decade and shares no genre: the
    # pair's strongest signal has nothing true to name, and "similar in
    # sound" is not said of two that are not
    assert (rows[mute][2], rows[mute][6]) == ("language", [])
    # a decade is the pair's: 1976 and 1972 are both pages' 1970s
    lib.cur.execute("UPDATE artists SET is_vocalist = 'unknown' WHERE id = %s", (singer,))
    _round()
    row = next(r for r in lib.rows(seed) if r[1] == singer and r[3] == "library")
    assert (row[2], row[6]) == ("era", ["1970s"])


def test_a_round_is_cut_between_the_blocks_of_its_vote_graph(lib, monkeypatch):
    """H9 of PRECHECK-1: the graph compares every track with every other,
    ten minutes at 200,000 of them on a fast laptop, and asked nothing until
    it was done: HQPlayer played beside it."""
    import artist_kin
    lib.scenes()
    monkeypatch.setattr(artist_kin, "KNN_CELLS", 1)         # a block a track
    compared = []
    real = np.argpartition
    monkeypatch.setattr(artist_kin.np, "argpartition", lambda *a, **k: compared.append(1) or real(*a, **k))
    done = _round(ends=lambda: len(compared) >= 3)
    assert (done.computed, done.held, len(compared)) == (_parts(), True, 3)
    assert _round().computed == _every(24)


def test_a_round_cut_between_chunks_leaves_what_it_wrote_current_and_the_next_takes_the_rest(lib, monkeypatch):
    import artist_kin
    from desktop.p2p import load_meter
    lib.scenes()
    monkeypatch.setattr(artist_kin, "SEEDS_PER_WRITE", 10)
    asked = itertools.count()                       # the vote graph's one block, the first chunk, the second
    done = _round(ends=lambda: next(asked) >= 2)
    assert (done.computed, done.held) == (_parts(10), True)
    lib.cur.execute("SELECT count(*) FILTER (WHERE library_mark IS NOT NULL), count(*) FROM artist_kin_seeds")
    assert lib.cur.fetchone() == (10, 24)
    first = lib.rows()
    # the next round takes the seeds the cut one left, and those alone
    done = _round(since=done.inputs)
    assert (done.computed, done.held) == (_parts(14, 24, 24, 24), False)
    assert "seeds new, asked or left by a round cut short" in done.said()
    # what the cut round wrote was not written again
    assert [r for r in lib.rows() if r in first] == first

    done = _round(force=True)
    assert done.computed == _every(24)

    # the worker's own question between chunks: the music here ends a round where it stands
    load_meter.listening.set(True)
    done = _round(force=True, ends=artist_kin.ArtistKin()._ends)
    assert (done.computed, done.held) == (_parts(), True)
    load_meter.listening.set(False)
    assert _round(ends=artist_kin.ArtistKin()._ends).computed == _every(24)


def test_the_table_follows_a_merge_and_a_delete(lib):
    import database
    from canon.identity import recanonicalize_artist
    scenes = lib.scenes()
    _round()
    source, target = scenes["dub"][0], scenes["dub"][1]
    assert lib.rows(source)
    with database.SessionLocal() as db:
        # the identity rule's own merge: the one that moves an artist files name
        assert recanonicalize_artist(db, source, "Dub B", rekey=True) == target
        db.commit()
    # the source's rows went with its row, as a neighbour too
    lib.cur.execute("SELECT count(*) FROM artist_kin WHERE %s IN (artist_id, kin_artist_id)", (source,))
    assert lib.cur.fetchone()[0] == 0
    lib.cur.execute("SELECT count(*) FROM artist_kin_seeds WHERE artist_id = %s", (source,))
    assert lib.cur.fetchone()[0] == 0
    # its tracks are the target's now: the mark moved, the target is computed on all six
    done = _round()
    assert done.computed == _parts(23, 23, 23)
    assert set(lib.ranked(target, "library")[:6]) == set(scenes["dub"][2:])

    gone = scenes["kraut"][0]
    lib.cur.execute("DELETE FROM tracks WHERE id IN (SELECT track_id FROM track_artists WHERE artist_id = %s)", (gone,))
    lib.cur.execute("DELETE FROM artists WHERE id = %s", (gone,))
    assert _round().computed["library"] == 22
    lib.cur.execute("SELECT count(*) FROM artist_kin WHERE %s IN (artist_id, kin_artist_id)", (gone,))
    assert lib.cur.fetchone()[0] == 0


def test_a_seed_needs_one_analysed_track_and_a_neighbour_three(lib):
    scenes = lib.scenes()
    one = lib.artist("Dub Single", "dub", tracks=1)
    _round()
    # one track is a seed: its scene is its list
    assert set(lib.ranked(one, "library")[:8]) == set(scenes["dub"])
    # and nobody's neighbour
    lib.cur.execute("SELECT count(*) FROM artist_kin WHERE kin_artist_id = %s AND score IS NOT NULL", (one,))
    assert lib.cur.fetchone()[0] == 0


def test_a_row_that_is_no_artist_is_nobodys_neighbour_and_nobodys_link(lib):
    scenes = lib.scenes()
    # a compilation's tracks filed under the name, one with a guest
    va = lib.artist("Various Artists", "dub", bound=False)
    lib.track(va, "Various Artists", "dub", 9, featured=scenes["dub"][0])
    anonymous = lib.artist("Somebody Unnamed", "dub", bound=False)
    lib.cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES "
                    "('f731ccc4-e22a-43af-a747-64213329e088', %s, 'name_exact')", (anonymous,))
    _round()
    lib.cur.execute("SELECT count(*) FROM artist_kin WHERE artist_id = ANY(%(n)s::uuid[]) "
                    "OR kin_artist_id = ANY(%(n)s::uuid[])", {"n": [va, anonymous]})
    assert lib.cur.fetchone()[0] == 0
    assert set(lib.ranked(scenes["dub"][0], "library")[:7]) == set(scenes["dub"][1:])


def _album_of(lib, artist: str) -> tuple:
    """(track id, album id) of the artist's first owned track."""
    lib.cur.execute("""SELECT ta.track_id, av.album_id FROM track_artists ta
                         JOIN media_files mf ON mf.track_id = ta.track_id
                         JOIN album_variants av ON av.id = mf.album_variant_id
                        WHERE ta.artist_id = %s ORDER BY mf.id LIMIT 1""", (artist,))
    return lib.cur.fetchone()


def _credit(lib, album: str, group: str, position: int, name: str, artist) -> None:
    lib.cur.execute("INSERT INTO album_credits (album_id, release_group, position, name, mbid, artist_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s)", (album, group, position, name, str(uuid.uuid4()), artist))


def test_the_owned_set_is_the_owned_predicate_and_the_streaming_librarys_counts_read_it(lib):
    """ARTIST_OWNED (per artist) and ARTIST_OWNED_SET (the set) name the same
    artists on every road to owning one and on the phantoms beside them, and
    the Streaming library's phantom counts (the set, PHANTOM-STATS-1) are
    the per-artist predicate's."""
    from routers.settings import _phantom_section
    from sql_queries import ARTIST_OWNED, ARTIST_OWNED_SET
    scenes = lib.scenes()
    far = lib.artist("Far Dub", "dub", owned=False)
    # owned through a composer's credit alone, and through an album's credit alone
    composer = lib.artist("Pen Only", "bop", owned=False, bound=False)
    headliner = lib.artist("Name On The Sleeve", "bop", owned=False, bound=False)
    track, album = _album_of(lib, scenes["bop"][0])
    lib.cur.execute("INSERT INTO track_credits (track_id, role, artist_id, source, position) "
                    "VALUES (%s, 'composer', %s, 'tag', 0)", (track, composer))
    group = str(uuid.uuid4())
    lib.cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (group, album))
    _credit(lib, album, group, 0, "Name On The Sleeve", headliner)
    # a name of the credit with no artist here: a NULL in album_credits
    _credit(lib, album, group, 1, "Nobody Here", None)
    # a credit left from the album's former group: it owns no one
    stale = lib.artist("Former Sleeve", "bop", owned=False, bound=False)
    _, other = _album_of(lib, scenes["bop"][1])
    lib.cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (str(uuid.uuid4()), other))
    _credit(lib, other, str(uuid.uuid4()), 0, "Former Sleeve", stale)
    # a featured artist on an owned track
    guest = lib.artist("Guest Only", "dub", owned=False, bound=False)
    lib.track(scenes["dub"][0], "Dub A", "dub", 9, featured=guest)
    # owned through a file at the HQPlayer alone
    boxed = lib.artist("Box Only", "kraut", owned=False, bound=False)
    box_track, box_album = str(uuid.uuid4()), str(uuid.uuid4())
    lib.cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Box Only 1')", (box_track,))
    lib.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (box_track, boxed))
    lib.cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Box Only 1')", (box_album,))
    lib.cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('box') RETURNING id")
    lib.cur.execute("INSERT INTO album_variants (album_id, directory_path, location, hqp_endpoint_id) "
                    "VALUES (%s, '/smb/Box Only 1', 'hqplayer', %s) RETURNING id", (box_album, lib.cur.fetchone()[0]))
    lib.cur.execute("INSERT INTO hqp_library_files (track_id, album_variant_id, hqp_path) "
                    "VALUES (%s, %s, '/smb/Box Only 1/01.flac')", (box_track, lib.cur.fetchone()[0]))
    # a phantom of many tracks (the per-row form walks them all; this proves
    # the membership, not the cost), and an album credit on a phantom album
    many = lib.artist("Long Phantom", "kraut", owned=False, bound=False)
    sleeve = lib.artist("Sleeve Of A Phantom", "kraut", owned=False, bound=False)
    phantom_album, phantom_group = str(uuid.uuid4()), str(uuid.uuid4())
    lib.cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'Long Phantom I', %s)",
                    (phantom_album, phantom_group))
    for n in range(60):
        tid = str(uuid.uuid4())
        lib.cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tid, f"Long Phantom {n}"))
        lib.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                        (tid, many))
        lib.cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, length_ms) "
                        "VALUES (%s, %s, 1, %s, 200000)", (phantom_album, tid, n + 1))
    _credit(lib, phantom_album, phantom_group, 0, "Sleeve Of A Phantom", sleeve)
    # Last.fm's bios: of a phantom, of an owned artist, and another source's of a phantom
    for artist, source in ((many, "lastfm"), (scenes["dub"][1], "lastfm"), (far, "wikipedia")):
        lib.cur.execute("INSERT INTO artist_bios (artist_id, source, summary) VALUES (%s, %s, 'A bio.')",
                        (artist, source))

    lib.cur.execute(f"SELECT a.id::text FROM artists a WHERE {ARTIST_OWNED} ORDER BY 1")
    by_predicate = [r[0] for r in lib.cur.fetchall()]
    lib.cur.execute(f"SELECT o.artist_id::text FROM ({ARTIST_OWNED_SET}) o ORDER BY 1")
    assert [r[0] for r in lib.cur.fetchall()] == by_predicate
    owned = set(by_predicate)
    assert {composer, headliner, guest, boxed} < owned and len(owned) == 28
    assert not {far, stale, many, sleeve} & owned

    lib.cur.execute(f"""SELECT count(*), count(*) FILTER (WHERE EXISTS (
                               SELECT 1 FROM artist_bios ab WHERE ab.artist_id = a.id AND ab.source = 'lastfm'))
                          FROM artists a WHERE NOT {ARTIST_OWNED}""")
    phantoms, with_bio = lib.cur.fetchone()
    section = _phantom_section()
    assert (section["artists"], section["enrichment"]["lastfm"]) == (phantoms, with_bio) == (4, 1)


# ─── the worker ──────────────────────────────────────────────────────────

def test_the_worker_runs_a_round_at_its_listeners_connect_and_at_each_word_and_none_while_the_music_plays(
        lib, scratch_dsn, monkeypatch):
    import artist_kin
    import db_pool
    import device
    from desktop.p2p import load_meter
    # the listener's own connection is the scratch database's
    monkeypatch.setattr(type(db_pool.settings), "database_url", property(lambda self: scratch_dsn))
    rounds, ran = [], threading.Semaphore(0)

    held = []

    def round_(**kw):
        rounds.append(artist_kin.Round(held=bool(held) and held.pop()))
        ran.release()
        return rounds[-1]

    monkeypatch.setattr(artist_kin, "run_round", round_)
    settled, consulted, holding = [True], threading.Event(), threading.Event()

    def settled_():
        consulted.set()
        return settled[0]

    hold = load_meter.listening.hold

    def hold_(**kw):
        holding.set()
        return hold(**kw)

    monkeypatch.setattr(artist_kin, "_settled", settled_)
    monkeypatch.setattr(load_meter.listening, "hold", hold_)
    monkeypatch.setattr(device, "_lane", device._Lane())
    monkeypatch.setattr(device, "empty_cache", lambda dev=None: None)
    worker = artist_kin.ArtistKin()
    worker.start()
    try:
        # the listener's connect: what was said while nobody listened
        assert ran.acquire(timeout=20)
        # the database's word that something the table reads changed
        lib.cur.execute("SELECT pg_notify('sautium_scan_done', '')")
        assert ran.acquire(timeout=20)
        # an analysis run under way: its end is the event, the word meanwhile is not
        settled[0] = False
        consulted.clear()
        lib.cur.execute("SELECT pg_notify('sautium_sync_done', '')")
        assert consulted.wait(20) and not ran.acquire(timeout=0.2)
        settled[0] = True
        with device.heavy_pass("an analysis run"):
            pass
        assert ran.acquire(timeout=20)
        assert len(rounds) == 3
        # HQPlayer plays here: the word waits for the music's end, which is the event
        load_meter.listening.set(True)
        holding.clear()
        lib.cur.execute("SELECT pg_notify('sautium_scan_done', '')")
        assert holding.wait(20) and not ran.acquire(timeout=0.2) and worker._ends()
        load_meter.listening.set(False)
        assert ran.acquire(timeout=20)
        # a round the music cut mid-way: the rest is taken with no further word
        held.append(True)
        worker.wake()
        assert ran.acquire(timeout=20) and ran.acquire(timeout=20)
        assert [r.held for r in rounds[-2:]] == [True, False]
    finally:
        worker.stop()
    worker._thread.join(20)
    assert device._lane.standing == [] and not worker._thread.is_alive()
    worker.wake()
    assert not ran.acquire(timeout=0.5)


def test_a_word_with_nothing_changed_computes_nothing_and_one_after_a_change_names_the_input(
        lib, scratch_dsn, monkeypatch, caplog):
    """The background cycle's own word (sautium_sync_done) with no input
    moved: the round reads the digests and computes nothing, said at
    debug. After a binding, the round says what it computed and why."""
    import logging
    import queue
    import artist_kin
    import db_pool
    import device
    from routers import artists
    monkeypatch.setattr(type(db_pool.settings), "database_url", property(lambda self: scratch_dsn))
    lib.scenes()
    rounds = []
    whole = artist_kin.run_round

    def round_(**kw):
        rounds.append(whole(**kw))
        return rounds[-1]

    # The worker says a round after run_round returns, on its own thread:
    # the record itself is what the test waits for, never the return.
    said: "queue.Queue[logging.LogRecord]" = queue.Queue()

    class Said(logging.Handler):
        def emit(self, record):
            said.put(record)

    def next_said():
        r = said.get(timeout=60)
        return r.levelname, r.getMessage()

    monkeypatch.setattr(artist_kin, "run_round", round_)
    monkeypatch.setattr(artist_kin, "_settled", lambda: True)
    monkeypatch.setattr(artists, "wake_artist_clients", lambda ids: None)
    monkeypatch.setattr(device, "_lane", device._Lane())
    caplog.set_level(logging.DEBUG, logger="artist_kin")
    handler = Said()
    artist_kin.logger.addHandler(handler)
    worker = artist_kin.ArtistKin()
    worker.start()
    try:
        # the listener's connect: every part of every seed, never computed
        assert next_said() == ("INFO", "artist kin: library 24, outward 24, links 24, sittings 24 seed(s) computed "
                                       "(their marks are not the current ones)")
        assert rounds[-1].computed == _every(24)
        lib.cur.execute("SELECT pg_notify('sautium_sync_done', '')")
        assert next_said() == ("DEBUG", "artist kin: nothing changed, nothing to do")
        assert rounds[-1].computed == _parts()
        lib.artist("Far Dub", "dub", owned=False)
        lib.cur.execute("SELECT pg_notify('sautium_sync_done', '')")
        assert next_said() == ("INFO", "artist kin: outward 24, links 24 seed(s) computed (moved: mbids)")
        assert rounds[-1].computed == _parts(outward=24, links=24)
    finally:
        worker.stop()
        artist_kin.logger.removeHandler(handler)
    worker._thread.join(60)
    assert said.empty()


def test_a_round_waits_for_an_analysis_run_a_canon_run_and_a_maintenance_pass_and_for_no_drain(monkeypatch):
    import artist_kin
    import background_enrichment
    import canon
    import db_migrate
    import device
    monkeypatch.setattr(device, "_lane", device._Lane())
    # the background loop's network steps write nothing the lists read
    monkeypatch.setitem(background_enrichment._state, "current_step", "lyrics")
    assert artist_kin._settled() is True
    monkeypatch.setattr(canon, "_algo_wants", 1)
    assert artist_kin._settled() is False
    monkeypatch.setattr(canon, "_algo_wants", 0)
    monkeypatch.setattr(device._lane, "holder", "analysis")
    assert artist_kin._settled() is False
    monkeypatch.setattr(device._lane, "holder", None)
    assert artist_kin._settled() is True
    # the database's maintenance pass due or under way (B-405)
    due = threading.Event()
    due.set()
    monkeypatch.setattr(db_migrate, "_due", due)
    assert artist_kin._settled() is False


# ─── the outward side ────────────────────────────────────────────────────

def test_an_owned_seeds_outward_list_is_the_artists_not_owned_that_share_its_genres(lib):
    scenes = lib.scenes()
    far = [lib.artist(f"Far Dub {n}", "dub", owned=False) for n in range(3)]
    other = lib.artist("Far Bop", "bop", owned=False)
    _round()
    seed = scenes["dub"][0]
    assert set(lib.ranked(seed, "outward")) == set(far)
    assert other not in lib.ranked(seed, "outward")
    rows = [r for r in lib.rows(seed) if r[3] == "outward"]
    assert [r[5] for r in rows] == [1, 2, 3]
    assert all(r[2] == "genres" and r[6] == ["dub", "reggae"] for r in rows)
    # an artist nobody owns and nobody asked for is no seed
    lib.cur.execute("SELECT count(*) FROM artist_kin WHERE artist_id = ANY(%s::uuid[])", (far,))
    assert lib.cur.fetchone()[0] == 0


# ─── the stated links ────────────────────────────────────────────────────

def test_a_shared_credit_links_both_ways_and_a_mashups_or_a_one_offs_does_not(lib):
    import artist_kin
    scenes = lib.scenes()
    a, b, c, d = scenes["dub"][0], scenes["bop"][0], scenes["kraut"][0], scenes["kraut"][1]
    lib.credit(["Dub A", "Bop A"], [" & ", ""], uses=artist_kin.CREDIT_USES_MIN)
    lib.credit(["Dub A", "Kraut A"], [" vs. ", ""], uses=300)      # a mashup
    lib.credit(["Dub A", "Kraut A"], [" & ", ""], uses=8)          # ... outweighs its few joint uses
    lib.credit(["Dub A", "Kraut B"], [" feat. ", ""], uses=artist_kin.CREDIT_USES_MIN - 1)
    lib.mb_version("20261208-000000")
    _round()
    assert lib.links(a) == {(b, "recorded_with")}
    assert lib.links(b) == {(a, "recorded_with")}
    assert lib.links(c) == set() and lib.links(d) == set()
    # a link is a row of its own beside the pair's place in the ranking,
    # never a part of the score: the ranking is as it was without the credit
    assert b not in lib.ranked(a, "library")[:7]
    lib.cur.execute("SELECT count(*) FROM artist_kin WHERE score IS NULL AND side IS NOT NULL")
    assert lib.cur.fetchone()[0] == 0


def test_a_guest_on_an_owned_file_a_composer_who_performs_and_a_listening_habit_are_links(lib):
    scenes = lib.scenes()
    a, guest, writer = scenes["dub"][0], scenes["bop"][0], scenes["kraut"][0]
    tid = lib.track(a, "Dub A", "dub", 9, featured=guest)
    lib.cur.execute("INSERT INTO track_credits (track_id, role, artist_id, source, position) "
                    "VALUES (%s, 'composer', %s, 'tag', 0)", (tid, writer))
    evenings = itertools.count()

    def evening(*artists, source="sautium"):
        day = next(evenings)
        for minute, artist in enumerate(artists):
            lib.cur.execute("""INSERT INTO listening_history (track_id, started_at, ended_at, completed, skipped,
                                                              source)
                               SELECT ta.track_id, t, t + interval '4 minutes', TRUE, FALSE, %s
                                 FROM track_artists ta,
                                      LATERAL (SELECT '2026-10-01 20:00+00'::timestamptz
                                                      + make_interval(days => %s, mins => %s)) at(t)
                                WHERE ta.artist_id = %s LIMIT 1""", (source, day, minute * 5, artist))
        return day

    # two evenings, each with the same two artists and nobody else's music
    x, y = scenes["bop"][1], scenes["kraut"][1]
    evening(x, y, x, y), evening(x, y, x, y)
    # other evenings of other pairs, each met once
    for pair in zip(scenes["dub"][2:5], scenes["dub"][5:8]):
        evening(*pair)
    # two met twice as well, but each on four more evenings with someone else:
    # no more often together than their own counts give
    u, v = scenes["bop"][2], scenes["bop"][3]
    evening(u, v), evening(u, v)
    for other_u, other_v in zip(scenes["bop"][4:8], scenes["kraut"][4:8]):
        evening(u, other_u), evening(v, other_v)
    # two the radio played together twice, and two an imported history names twice
    m, n = scenes["kraut"][2], scenes["kraut"][3]
    for _ in range(2):
        day = evening(m, n)
        lib.cur.execute("""INSERT INTO listening_sessions (origin, source, started_at, ended_at)
                           SELECT 'radio', 'sautium', t - interval '1 minute', t + interval '1 hour'
                             FROM (SELECT '2026-10-01 20:00+00'::timestamptz + make_interval(days => %s)) at(t)""",
                        (day,))
        evening(scenes["dub"][1], scenes["bop"][0], source="lastfm")
    seen = _round().inputs
    assert lib.links(a) == {(guest, "recorded_with"), (writer, "plays_songs_by")}
    assert lib.links(guest) == {(a, "recorded_with")}
    assert lib.links(writer) == {(a, "songs_played_by")}
    assert lib.links(x) == {(y, "played_together")} and lib.links(y) == {(x, "played_together")}
    assert lib.links(scenes["dub"][2]) == set()
    assert lib.links(u) == set() and lib.links(v) == set()
    assert lib.links(m) == set() and lib.links(scenes["dub"][1]) == set()

    # a listen moves the sittings' mark alone: no list and no credit is read again
    lib.cur.execute("""INSERT INTO listening_history (track_id, started_at, completed, skipped, source)
                       SELECT ta.track_id, '2026-12-05 20:00+00', TRUE, FALSE, 'sautium'
                         FROM track_artists ta WHERE ta.artist_id = %s LIMIT 1""", (a,))
    done = _round(since=seen)
    assert (done.computed, done.moved) == (_parts(sittings=24), ["listens"])
    assert done.said() == "artist kin: sittings 24 seed(s) computed (moved: listens)"


def test_a_radio_gone_on_with_leaves_out_the_listens_of_its_spans_alone(lib):
    """B-503: a radio a Play from Listening history went on with was the live
    queue in spans, days apart: the listens inside them are the radio's, left
    out of the sittings; those between them are the owner's own, a habit.
    A span more is a mark moved."""
    scenes = lib.scenes()
    evenings = itertools.count()

    def evening(*artists):
        day = next(evenings)
        for minute, artist in enumerate(artists):
            lib.cur.execute("""INSERT INTO listening_history (track_id, started_at, ended_at, completed, skipped,
                                                              source)
                               SELECT ta.track_id, t, t + interval '4 minutes', TRUE, FALSE, 'sautium'
                                 FROM track_artists ta,
                                      LATERAL (SELECT '2026-10-01 20:00+00'::timestamptz
                                                      + make_interval(days => %s, mins => %s)) at(t)
                                WHERE ta.artist_id = %s LIMIT 1""", (day, minute * 5, artist))
        return day

    m, n = scenes["kraut"][2], scenes["kraut"][3]       # the radio's, inside its spans
    x, y = scenes["bop"][1], scenes["kraut"][1]         # the owner's own, between them
    first, _, _, last = evening(m, n), evening(x, y, x, y), evening(x, y, x, y), evening(m, n)
    for pair in zip(scenes["dub"][2:5], scenes["dub"][5:8]):
        evening(*pair)
    span = "tstzrange(d + make_interval(days => %s) - interval '1 minute', " \
           "d + make_interval(days => %s) + interval '1 hour')"
    lib.cur.execute(f"""INSERT INTO listening_sessions (origin, source, started_at, ended_at, live_spans)
                        SELECT 'radio', 'sautium', lower(r), upper(r), r
                          FROM (SELECT tstzmultirange({span}, {span}) AS r
                                  FROM (SELECT '2026-10-01 20:00+00'::timestamptz) at(d)) s""",
                    (first, first, last, last))
    seen = _round().inputs
    assert lib.links(x) == {(y, "played_together")}
    assert lib.links(m) == set() and lib.links(n) == set()

    lib.cur.execute("UPDATE listening_sessions SET live_spans = live_spans + tstzmultirange(tstzrange("
                    "upper(live_spans) + interval '1 day', upper(live_spans) + interval '1 day 1 hour'))")
    assert _round(since=seen).moved == ["sessions"]


def test_a_band_and_its_member_an_albums_credit_two_on_one_track_and_a_compounds_parts_are_links(lib):
    scenes = lib.scenes()
    band, member = scenes["dub"][0], scenes["dub"][1]
    x, y = scenes["bop"][0], scenes["bop"][1]
    p, q, r = scenes["kraut"][:3]
    duet = scenes["dub"][2], scenes["dub"][3]

    def mbid(artist):
        lib.cur.execute("SELECT mbid::text FROM artist_mbids WHERE artist_id = %s", (artist,))
        return lib.cur.fetchone()[0]

    # MusicBrainz's answer about the band names its member
    lib.cur.execute("INSERT INTO mbws_artists (mbid, name) VALUES (%s, 'Dub A')", (mbid(band),))
    lib.cur.execute("INSERT INTO mbws_artist_members (artist, group_mbid, member_mbid) VALUES (%s, %s, %s)",
                    (mbid(band), mbid(band), mbid(member)))
    # an owned album MusicBrainz credits to two
    lib.cur.execute("""SELECT av.album_id FROM track_artists ta
                         JOIN media_files mf ON mf.track_id = ta.track_id
                         JOIN album_variants av ON av.id = mf.album_variant_id
                        WHERE ta.artist_id = %s LIMIT 1""", (x,))
    album, group = lib.cur.fetchone()[0], str(uuid.uuid4())
    lib.cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (group, album))
    for position, (artist, name, join) in enumerate(((x, "Bop A", " & "), (y, "Bop B", ""))):
        lib.cur.execute("INSERT INTO album_credits (album_id, release_group, position, name, join_phrase, mbid, "
                        "artist_id) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                        (album, group, position, name, join, mbid(artist), artist))
    # one owned track two artists are primarily by
    tid = lib.track(duet[0], "Dub C", "dub", 9)
    lib.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (tid, duet[1]))
    # a compound credit's parts; a mashup's name sets its two side by side
    for name, parts in (("Kraut A feat. Kraut B", (p, q)), ("Kraut A vs. Kraut C", (p, r))):
        compound = lib.artist(name, "kraut", owned=False, bound=False)
        for part in parts:
            lib.cur.execute("INSERT INTO artist_members (compound_artist_id, member_artist_id) VALUES (%s, %s)",
                            (compound, part))
    _round()
    assert lib.links(band) == {(member, "member")} and lib.links(member) == {(band, "member_of")}
    assert lib.links(x) == {(y, "recorded_with")} and lib.links(y) == {(x, "recorded_with")}
    assert lib.links(duet[0]) == {(duet[1], "recorded_with")}
    assert lib.links(p) == {(q, "recorded_with")} and lib.links(r) == set()


def test_a_seeds_links_stand_the_most_attested_first_and_the_page_shows_the_first_of_them(lib, monkeypatch):
    import artist_kin
    from routers import artists
    scenes = lib.scenes()
    seed, often, twice, once = scenes["dub"][0], scenes["bop"][0], scenes["bop"][1], scenes["dub"][1]
    lib.credit(["Dub A", "Bop A"], [" & ", ""], uses=40)
    lib.credit(["Dub A", "Bop B"], [" & ", ""], uses=20)
    lib.credit(["Dub A", "Bop B"], [" feat. ", ""], uses=5)     # a pair's credits add up
    lib.credit(["Dub A", "Dub B"], [" & ", ""], uses=6)
    lib.mb_version("20261208-000000")
    _round()
    assert [(r[1], r[5]) for r in lib.rows(seed) if r[3] is None] == [(often, 1), (twice, 2), (once, 3)]

    monkeypatch.setattr(artists, "PAGE_LINK_TILES", 2)
    tiles = _page(seed)["similar_artists"]
    assert [(t["id"], t["reason"]) for t in tiles[:2]] == [(often, "recorded_with"), (twice, "recorded_with")]
    # the third is on the page as the neighbour it is, under its own line
    third = next(t for t in tiles if t["id"] == once)
    assert third["reason"] in ("sound", "genres", "era") and tiles.index(third) >= 2

    # of each reason a seed keeps its LINKS_KEPT most attested
    monkeypatch.setattr(artist_kin, "LINKS_KEPT", 2)
    _round()
    assert lib.links(seed) == {(often, "recorded_with"), (twice, "recorded_with")}
    assert (seed, "recorded_with") in lib.links(once)


# ─── the readers ─────────────────────────────────────────────────────────

def _kin_of(lib, seed: str) -> set:
    import artist_kin
    lib.cur.execute("CREATE TEMP TABLE seed_artists AS SELECT %s::uuid AS artist_id", (seed,))
    try:
        lib.cur.execute(artist_kin.KIN_SQL)
        return {str(r[0]) for r in lib.cur.fetchall()}
    finally:
        lib.cur.execute("DROP TABLE seed_artists")


def test_the_kin_arm_reads_ours_first_and_lastfm_only_for_a_seed_ours_does_not_answer(lib, monkeypatch):
    import artist_kin
    import discovery_engine
    import track_similarity
    scenes = lib.scenes()
    seed, stranger = scenes["dub"][0], scenes["bop"][0]
    lib.credit(["Dub A", "Kraut A"], [" & ", ""])
    lastfm_only = lib.artist("Heard Of", "bop", owned=False, bound=False)
    for src in (seed, lastfm_only):
        lib.cur.execute("INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source) "
                        "VALUES (%s, %s, 0.9, 'lastfm')", (src, stranger))

    # before the pass has run: Last.fm's rows are all there is
    assert _kin_of(lib, seed) == {seed, stranger}
    _round()
    # ours: the seed, its ranked neighbours and its link — and no row of Last.fm's
    kin = _kin_of(lib, seed)
    assert set(scenes["dub"]) <= kin and scenes["kraut"][0] in kin
    assert stranger not in kin
    # a seed ours has no ranked row for keeps Last.fm's
    assert _kin_of(lib, lastfm_only) == {lastfm_only, stranger}

    # Discovery's seed_kin as the database runs it: the analysed tracks of the seed's kin
    import database
    from sqlalchemy import text
    lib.cur.execute("SELECT track_id::text FROM track_artists WHERE artist_id = %s LIMIT 1", (seed,))
    with database.SessionLocal() as db:
        found = {str(r[0]) for r in db.execute(text(
            "SELECT DISTINCT ta.artist_id FROM embeddings e JOIN track_artists ta ON ta.track_id = e.track_id "
            f"WHERE {discovery_engine._SEED_KIN_PRED}"), {"seed_tid": lib.cur.fetchone()[0]})}
    assert found == kin

    # the neighbours past KIN_ARM_NEIGHBOURS stay out of the arm, and so do the links past it
    lib.cur.execute("UPDATE artist_kin SET position = position + %s WHERE artist_id = %s AND side = 'library'",
                    (artist_kin.KIN_ARM_NEIGHBOURS, seed))
    assert _kin_of(lib, seed) == {seed, scenes["kraut"][0]}
    lib.cur.execute("UPDATE artist_kin SET position = position + %s WHERE artist_id = %s AND score IS NULL",
                    (artist_kin.KIN_ARM_NEIGHBOURS, seed))
    assert _kin_of(lib, seed) == {seed}

    # one fragment, both readers
    assert artist_kin.KIN_SQL in discovery_engine._SEED_KIN_PRED
    asked = []
    monkeypatch.setattr(track_similarity, "db_query_with_ef_search", lambda sql, *a, **k: asked.append(sql) or [])
    track_similarity.similar_tracks(str(uuid.uuid4()))
    assert artist_kin.KIN_SQL in asked[0]


# ─── the artist page ─────────────────────────────────────────────────────

def _page(artist: str) -> dict:
    from routers.artists import get_artist
    return get_artist(artist, sort="release_year", mbid=None)


def test_an_owned_artists_page_shows_links_then_owned_neighbours_then_those_not_in_the_library(lib):
    scenes = lib.scenes()
    seed, partner, stranger = scenes["dub"][0], scenes["dub"][3], scenes["bop"][0]
    far = [lib.artist(f"Far Dub {n}", "dub", owned=False) for n in range(2)]
    lib.credit(["Dub A", "Dub D"], [" & ", ""])
    lib.cur.execute("INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source) "
                    "VALUES (%s, %s, 0.9, 'lastfm')", (seed, stranger))

    # before the pass: Last.fm's list, said as such
    tiles = _page(seed)["similar_artists"]
    assert [(t["id"], t["source"], t["group"], t["reason"]) for t in tiles] == [(stranger, "lastfm", None, None)]

    _round()
    page = _page(seed)
    tiles = page["similar_artists"]
    assert page["kin_pending"] is False
    assert all(t["source"] == "ours" for t in tiles)
    groups = [t["group"] for t in tiles]
    assert groups == sorted(groups) and set(groups) == {"library", "outward"}
    # the link first, one tile under the link's line; then the ranking
    assert (tiles[0]["id"], tiles[0]["reason"], tiles[0]["detail"]) == (partner, "recorded_with", [])
    assert [t["id"] for t in tiles].count(partner) == 1
    assert {t["id"] for t in tiles[:7]} == set(scenes["dub"]) - {seed}
    assert [t["id"] for t in tiles if t["group"] == "outward"] == lib.ranked(seed, "outward")
    assert {t["id"] for t in tiles if t["group"] == "outward"} == set(far)
    assert all(t["is_owned"] == (t["group"] == "library") for t in tiles)
    genres = next(t for t in tiles if t["reason"] == "genres")
    assert genres["detail"] == ["dub", "reggae"]
    assert "position" not in tiles[0]


def test_a_page_ours_has_only_links_for_shows_them_and_lastfms_list_with_no_divide(lib):
    scenes = lib.scenes()
    # a guest with no analysed track of its own and no MusicBrainz row: no ranked row
    guest = lib.artist("Guest Only", "dub", owned=False, bound=False)
    host, far = scenes["dub"][0], lib.artist("Far Bop", "bop", owned=False)
    lib.track(host, "Dub A", "dub", 9, featured=guest)
    # two links to one artist: the tile reads the first of them, at that link's own place
    other = scenes["dub"][1]
    for n in (10, 11):
        lib.track(other, "Dub B", "dub", n, featured=guest)
    lib.cur.execute("INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source) "
                    "VALUES (%(g)s, %(far)s, 0.9, 'lastfm'), (%(g)s, %(owned)s, 0.8, 'lastfm'), "
                    "(%(g)s, %(host)s, 0.7, 'lastfm')", {"g": guest, "far": far, "owned": scenes["bop"][0],
                                                         "host": host})
    _round()
    assert lib.links(guest) == {(other, "recorded_with"), (host, "recorded_with")}
    tiles = _page(guest)["similar_artists"]
    assert [(t["id"], t["source"], t["reason"]) for t in tiles] == [
        (other, "ours", "recorded_with"), (host, "ours", "recorded_with"),
        (far, "lastfm", None), (scenes["bop"][0], "lastfm", None)]
    # the owned and the not-owned stand in Last.fm's order: no group, so no label
    assert {t["group"] for t in tiles} == {None}


def test_the_page_shows_the_tables_first_owned_neighbours(lib, monkeypatch):
    from routers import artists
    scenes = lib.scenes()
    _round()
    seed = scenes["dub"][0]
    whole = lib.ranked(seed, "library")
    assert len(whole) > 5
    monkeypatch.setattr(artists, "PAGE_LIBRARY_TILES", 5)
    assert [t["id"] for t in _page(seed)["similar_artists"]] == whole[:5]


@pytest.mark.kin_asks
def test_a_not_owned_artists_first_open_computes_its_list_and_tells_the_page(lib, monkeypatch):
    from routers import artists
    scenes = lib.scenes()
    far = lib.artist("Far Dub", "dub", owned=False)
    other = lib.artist("Far Dub Too", "dub", owned=False)
    lib.credit(["Far Dub", "Bop A"], [" & ", ""])
    _round()
    told = threading.Event()
    monkeypatch.setattr(artists, "wake_artist_clients", lambda ids: ids == [far] and told.set())

    page = _page(far)
    assert page["kin_pending"] is True and page["similar_artists"] == []
    assert told.wait(30)
    page = _page(far)
    assert page["kin_pending"] is False
    tiles = page["similar_artists"]
    # its link, then every artist the node has rows for that shares its genres: the owned first
    assert (tiles[0]["id"], tiles[0]["reason"]) == (scenes["bop"][0], "recorded_with")
    assert {t["id"] for t in tiles[1:]} == set(scenes["dub"]) | {other}
    assert [t["group"] for t in tiles[1:]] == ["library"] * 8 + ["outward"]
    # an asked artist is a seed the rounds keep current
    lib.cur.execute("SELECT asked FROM artist_kin_seeds WHERE artist_id = %s", (far,))
    assert lib.cur.fetchone() == (True,)
    assert _round().computed == _parts()
    lib.artist("Dub New", "dub")
    assert _round().computed == _parts(26, 26, 26, 1)
    assert len(_page(far)["similar_artists"]) == len(tiles) + 1


@pytest.mark.kin_asks
def test_a_first_open_that_fails_is_asked_once_and_left_to_the_rounds(lib, monkeypatch):
    import artist_kin
    from routers import artists
    lib.scenes()
    far = lib.artist("Far Dub", "dub", owned=False)
    lib.artist("Far Dub Too", "dub", owned=False)
    _round()
    told, woken = threading.Event(), threading.Event()
    monkeypatch.setattr(artists, "wake_artist_clients", lambda ids: ids == [far] and told.set())
    monkeypatch.setattr(artist_kin.kin, "wake", woken.set)
    whole = artist_kin.outward_list

    def broken(*a, **kw):
        raise RuntimeError("planted")
    monkeypatch.setattr(artist_kin, "outward_list", broken)
    assert _page(far)["kin_pending"] is True
    assert told.wait(30) and woken.is_set()
    for t in threading.enumerate():
        if t.name == "artist-kin-ask":
            t.join(30)
    # the page that reads again is not told to wait again, and no second list is started
    assert _page(far)["kin_pending"] is False
    assert not any(t.name == "artist-kin-ask" for t in threading.enumerate())
    lib.cur.execute("SELECT asked, outward_mark FROM artist_kin_seeds WHERE artist_id = %s", (far,))
    assert lib.cur.fetchone() == (True, None)
    monkeypatch.setattr(artist_kin, "outward_list", whole)
    assert _round().computed == _every(1)
    assert len(lib.ranked(far, "outward")) == 9


@pytest.mark.kin_asks
def test_a_seed_whose_files_went_has_its_library_rows_replaced_by_its_first_open(lib, monkeypatch):
    from routers import artists
    scenes = lib.scenes()
    gone = scenes["dub"][0]
    _round()
    assert lib.ranked(gone, "library")
    lib.cur.execute("DELETE FROM media_files WHERE track_id IN "
                    "(SELECT track_id FROM track_artists WHERE artist_id = %s)", (gone,))
    told = threading.Event()
    monkeypatch.setattr(artists, "wake_artist_clients", lambda ids: ids == [gone] and told.set())
    # no round since: its library rows name the very artists its outward list will
    assert _page(gone)["kin_pending"] is True and told.wait(30)
    for t in threading.enumerate():
        if t.name == "artist-kin-ask":
            t.join(30)
    assert lib.ranked(gone, "library") == []
    assert set(lib.ranked(gone, "outward")) == set(scenes["dub"][1:])
    lib.cur.execute("SELECT library_mark IS NOT NULL AND outward_mark IS NOT NULL AND links_mark IS NOT NULL "
                    "AND sittings_mark IS NOT NULL FROM artist_kin_seeds WHERE artist_id = %s", (gone,))
    assert lib.cur.fetchone() == (True,)


@pytest.mark.kin_asks
def test_a_bare_names_first_open_loads_nothing_and_is_answered(lib, monkeypatch):
    import artist_kin
    from routers import artists
    lib.scenes()
    bare = lib.artist("Bare Name", "dub", owned=False, bound=False)
    _round()
    told = threading.Event()
    monkeypatch.setattr(artists, "wake_artist_clients", lambda ids: ids == [bare] and told.set())
    monkeypatch.setattr(artist_kin, "load_outward", lambda cur: pytest.fail("loaded for a bare name"))
    assert _page(bare)["kin_pending"] is True and told.wait(30)
    for t in threading.enumerate():
        if t.name == "artist-kin-ask":
            t.join(30)
    lib.cur.execute("SELECT outward_mark IS NOT NULL FROM artist_kin_seeds WHERE artist_id = %s", (bare,))
    assert lib.cur.fetchone() == (True,) and lib.rows(bare) == []


# ─── the schema ──────────────────────────────────────────────────────────

def test_the_deltas_are_the_baselines_blocks_and_run_again_as_no_ops(lib):
    migrations = REPO / "desktop" / "migrations"
    delta = (migrations / "100_artist_kin.sql").read_text(encoding="utf-8")
    parts = (migrations / "112_artist_kin_parts.sql").read_text(encoding="utf-8")
    lib.cur.execute("SELECT count(*) FROM pg_class WHERE relname IN ('artist_kin', 'artist_kin_seeds')")
    assert lib.cur.fetchone()[0] == 2
    for sql in (delta, parts, delta, parts):
        lib.cur.execute(sql)
    baseline = (migrations / "001_initial.sql").read_text(encoding="utf-8")
    # 100's seeds table is the one 112 changed
    assert delta[delta.index("DO $$"):delta.index("CREATE TABLE IF NOT EXISTS artist_kin_seeds")].strip() in baseline

    def columns() -> list:
        lib.cur.execute("SELECT column_name::text, data_type::text, is_nullable::text FROM information_schema.columns "
                        "WHERE table_name = 'artist_kin_seeds' ORDER BY ordinal_position")
        return lib.cur.fetchall()

    fresh = columns()
    assert [c[0] for c in fresh] == ["artist_id", "asked", "computed_at", "library_mark", "outward_mark",
                                     "links_mark", "sittings_mark"]
    assert all(c[1:] == ("bytea", "YES") for c in fresh[3:])
    # a node 100 left: its seeds' two marks become the four parts', in 001's order
    lib.cur.execute("DROP TABLE artist_kin_seeds")
    lib.cur.execute(delta)
    assert [c[0] for c in columns()] == ["artist_id", "scored_mark", "edges_mark", "asked", "computed_at"]
    lib.cur.execute(parts)
    assert columns() == fresh

    # a scored row has a side, a score and a place; a link has none
    scenes = lib.scenes()
    a, b = scenes["dub"][:2]
    with pytest.raises(psycopg2.errors.CheckViolation):
        lib.cur.execute("INSERT INTO artist_kin (artist_id, kin_artist_id, reason, position) "
                        "VALUES (%s, %s, 'sound', 1)", (a, b))
    with pytest.raises(psycopg2.errors.CheckViolation):
        lib.cur.execute("INSERT INTO artist_kin (artist_id, kin_artist_id, reason, side, score, position) "
                        "VALUES (%s, %s, 'member', 'library', 1, 1)", (a, b))
    with pytest.raises(psycopg2.errors.CheckViolation):
        lib.cur.execute("INSERT INTO artist_kin (artist_id, kin_artist_id, reason, position) "
                        "VALUES (%s, %s, 'member', 1)", (a, a))
