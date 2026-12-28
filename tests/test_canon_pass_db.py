"""The canon's pass in batches (CANON-MEND-1 L2 and M4, 2026-12-24).

A pass took every due artist at once and marked them done together, with the
clock of its end: cut on its way it remembered nothing, cut behind the mark
it left the merges, the names and the settle undone for good, and an album
imported while it ran was older than its artist's mark, so no later pass
looked at it. Now each batch is whole and its mark, the time read before it
read its files, the last thing it writes.

What the pass decides must not depend on where a batch ends, where a cut
falls or how PostgreSQL plans a query: random libraries are decided whole, in
batches of one, two and three artists, under several plans, and cut at any
step. On a real PostgreSQL built from the migrations, files brought in by the
scanner, MusicBrainz's rows made up (mb_fakes.Slice); skipped without a
cluster."""

import os
import random
import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import mb_fakes  # noqa: E402
from mb_fakes import Slice, dump_fed  # noqa: E402

VARIOUS = "89ad4ac3-39f7-470e-963a-56509c546377"
WHOLE = 10_000


@pytest.fixture
def node(scratch_dsn, monkeypatch, tmp_path):
    """The backend's modules are imported in here alone: one of them asks the
    database as it loads, and the runner that splits a long file by test
    collects it with none."""
    import scanner
    from config import settings
    (tmp_path / "music").mkdir()
    monkeypatch.setattr(settings, "music_library_path", str(tmp_path / "music"))
    monkeypatch.setattr(settings, "music_host_path", (tmp_path / "host").as_posix())
    monkeypatch.setattr(scanner, "folder_unreachable", lambda path, wake=True: False)
    yield from dump_fed(scratch_dsn, monkeypatch)


# -- a made-up MusicBrainz and a library of it ----------------------------------

ARTISTS = (("Nova", ("Nova Band",)), ("Marlow", ("Marlowe",)), ("Marlowe", ()), ("Anna Reed", ()),
           ("Kilnworks", ("Kiln Works",)), ("Björn Ek", ("Bjorn Ek",)), ("The Tidewaters", ("Tidewaters",)))
SONGS = ("Ember", "Harbour Light", "Paper Moon", "Long Way Down", "Intro", "Pulses", "Glass", "North Wind",
         "Under Water", "Slow Burn", "Parade", "Mirror", "Static", "Winter Garden", "Red Line", "Second Sun")
RECORDS = ("First Light", "Live", "Harbour", "Red Line", "Signals", "The Long Way", "Second Sun")


class World:
    """MusicBrainz's rows of a seed: every artist's records, one of a pair,
    a compilation of theirs."""

    def __init__(self, cur, seed: int):
        self.rnd = random.Random(seed)
        self.seed, self.n = seed, 0
        cur.execute("TRUNCATE mb_artist, mb_artist_alias, mb_artist_credit, mb_artist_credit_name, mb_recording, "
                    "mb_track, mb_medium, mb_release_group, mb_release CASCADE")
        s = Slice(cur)
        self.by_name = {}
        self.records = []                # (artist credit's name, title, [(title, ms, gid, credited name)])
        for name, aliases in ARTISTS:
            self.by_name[name] = s.artist(self.gid(), name, aliases)
        various = s.artist(VARIOUS, "Various Artists", ("Various",))
        credits = {name: s.credit((aid, name)) for name, aid in self.by_name.items()}
        pair = ("Nova", "Anna Reed")
        credits["Nova & Anna Reed"] = s.credit(*((self.by_name[n], n) for n in pair))
        for name in [n for n, _a in ARTISTS] + ["Nova & Anna Reed"]:
            for title in self.rnd.sample(RECORDS, 1 if "&" in name else 2):
                songs = [(t, 1000 * self.rnd.randint(120, 400) + 300, self.gid(),
                          "Nova & Anna Reed" if name in pair and self.rnd.random() < 0.15 else name)
                         for t in self.rnd.sample(SONGS, self.rnd.randint(3, 6))]
                self._release(s, title, credits, name, songs)
        every = [(t, ms, g, by) for _n, _t, songs in self.records for t, ms, g, by in songs]
        credits["Various Artists"] = s.credit((various, "Various Artists"))
        self._release(s, "Collected", credits, "Various Artists", self.rnd.sample(every, 7))

    def gid(self) -> str:
        self.n += 1
        return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"canon-pass-{self.seed}-{self.n}"))

    def _release(self, s, title, credits, name, songs) -> None:
        s.release(self.gid(), title, s.release_group(self.gid(), title, credits[name]), credits[name],
                  [(t, ms, g, credits[by]) for t, ms, g, by in songs])
        self.records.append((name, title, songs))

    def files(self) -> list:
        """A library of it, as a scan reads the files: whole and part copies
        under the artists' names as people write them, records of other
        titles, discs with no titles, single files, artists MusicBrainz lacks."""
        rnd, out = self.rnd, []
        spelt = {name: [name, name, name.lower(), *aliases] for name, aliases in ARTISTS}
        for name, title, songs in self.records:
            for copy in range(rnd.choice((0, 1, 1, 2))):
                by = rnd.choice(spelt.get(name, [name]))
                how = rnd.choice(("whole", "whole", "part", "untitled", "renamed", "single"))
                tag = {"renamed": rnd.choice(RECORDS)}.get(how, title + rnd.choice(("", "", " (Deluxe Edition)")))
                folder = f"{by}/{tag} {copy}"
                keep = {"part": rnd.sample(range(len(songs)), max(1, len(songs) - 2)),
                        "single": [rnd.randrange(len(songs))]}.get(how, range(len(songs)))
                for n, (t, ms, _g, credited) in enumerate(songs, 1):
                    if n - 1 not in keep:
                        continue
                    out.append(self._file(
                        folder, n, len(songs), f"Track {n}" if how == "untitled" else t,
                        credited if name == "Various Artists" else by, by, None if how == "single" else tag,
                        ms / 1000 + (0 if how == "untitled" else rnd.choice((0, 0, 1.4, -2.1)))))
        for name in ("Zorblax", "Nova Kid"):
            if rnd.random() < 0.5:
                for n, t in enumerate(rnd.sample(SONGS, 3), 1):
                    out.append(self._file(f"{name}/Demo", n, 3, t, name, name, "Demo", 100 + 31 * n))
        return out

    @staticmethod
    def _file(folder, n, of, title, artist, album_artist, album, seconds) -> dict:
        return {"folder": folder, "file_path": f"{folder}/{n:02d}.flac", "title": title, "artist": artist,
                "album_artist": album_artist, "album": album, "year": 2001, "track_number": n, "disc_number": 1,
                "track_total": of, "disc_total": 1, "duration_seconds": round(seconds, 2), "file_format": "FLAC",
                "is_lossless": True, "sample_rate": 44100, "bit_depth": 16}


def bring(files: list) -> None:
    import scanner
    from config import settings
    root = settings.music_library_path
    scanner.import_metadata([(f"{root}/{f['folder']}", {**{k: v for k, v in f.items() if k != "folder"},
                                                        "file_path": f"{root}/{f['file_path']}"}) for f in files],
                            sink=scanner.LOCAL_FILES, stats={})


def empty(cur) -> None:
    cur.execute("TRUNCATE artists, albums, tracks, listening_history, artist_mbids, track_mbids CASCADE")


def due(cur) -> int:
    cur.execute("""SELECT count(*) FROM artists ar WHERE EXISTS (
                     SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                      WHERE ta.artist_id = ar.id AND ta.role = 'primary'
                        AND (ar.last_mb_sync IS NULL OR f.content_at > ar.last_mb_sync))""")
    return cur.fetchone()[0]


def settled(cur, batch: int, monkeypatch, passes: int = 12) -> dict:
    """The import's canon and its residue until nobody is due, then the state."""
    from canon import content
    monkeypatch.setattr(content, "CANON_BATCH", batch)
    for _ in range(passes):
        st = content.canonicalize_pending()
        assert st["errors"] == 0, st
        content.distill_album_residue(dry_run=False)
        if not due(cur):
            return state(cur)
    raise AssertionError(f"{due(cur)} artists due after {passes} passes")


def state(cur) -> dict:
    """What the canon decided, by names and MBIDs alone."""
    out = {}
    cur.execute("""
        SELECT f.file_path, t.title, t.occurrence, f.recording_mbid::text,
               (SELECT string_agg(ta.role::text || ':' || a.name, ', ' ORDER BY ta.role::text, a.name)
                  FROM track_artists ta JOIN artists a ON a.id = ta.artist_id WHERE ta.track_id = t.id),
               al.title, al.loose, al.musicbrainz_id::text, al.mb_match_confidence::text,
               v.edition, v.positional_bound, coalesce(v.positional_asked = 'owed', FALSE),
               (SELECT string_agg(a.name || ':' || coalesce(aa.mbid::text, '-'), ', ' ORDER BY a.name)
                  FROM album_artists aa JOIN artists a ON a.id = aa.artist_id
                 WHERE aa.album_id = al.id AND aa.role = 'primary')
          FROM media_files f JOIN tracks t ON t.id = f.track_id JOIN album_variants v ON v.id = f.album_variant_id
          JOIN albums al ON al.id = v.album_id""")
    out["files"] = {r[0]: r[1:] for r in cur.fetchall()}
    cur.execute("""SELECT am.mbid::text, a.name, am.confidence::text FROM artist_mbids am JOIN artists a ON a.id = am.artist_id
                    WHERE EXISTS (SELECT 1 FROM track_artists ta JOIN media_files f ON f.track_id = ta.track_id
                                   WHERE ta.artist_id = a.id AND ta.role = 'primary')""")
    out["artists"] = {r[0]: r[1:] for r in cur.fetchall()}
    cur.execute("""SELECT tm.recording_mbid::text, t.title, tm.confidence::text, tm.matcher_version
                     FROM track_mbids tm JOIN tracks t ON t.id = tm.track_id""")
    out["bindings"] = {r[0]: r[1:] for r in cur.fetchall()}
    return out


def differences(a: dict, b: dict) -> list:
    return [(kind, k, a[kind].get(k), b[kind].get(k)) for kind in a
            for k in sorted(set(a[kind]) | set(b[kind])) if a[kind].get(k) != b[kind].get(k)]


CASES = range(int(os.environ.get("CANON_PASS_FROM", 0)), int(os.environ.get("CANON_PASS_CASES", 6)))


@pytest.mark.parametrize("seed", CASES)
def test_a_batch_may_end_anywhere(node, monkeypatch, seed):
    with node.cursor() as cur:
        files = World(cur, seed).files()
        got = {}
        for batch in (WHOLE, 1, 2, 3):
            empty(cur)
            bring(files)
            got[batch] = settled(cur, batch, monkeypatch)
        assert got[WHOLE]["files"]
        for batch in (1, 2, 3):
            assert differences(got[WHOLE], got[batch]) == [], batch


# -- a cut ----------------------------------------------------------------------

class PowerCut(BaseException):
    pass


class Power:
    """Counts what is written for good — the commits, and each statement of a
    connection that commits by itself — and cuts behind the n-th."""

    def __init__(self, dsn: str, monkeypatch):
        import psycopg2.extensions
        import psycopg2.pool
        from sqlalchemy import event
        import database
        import db_pool
        power, self.at, self.n = self, None, 0

        class Told(psycopg2.extensions.connection):
            def commit(self):
                super().commit()
                power.tick()

            def cursor(self, *args, cursor_factory=None, **kwargs):
                base = cursor_factory or self.cursor_factory or psycopg2.extensions.cursor

                class Cursor(base):
                    def execute(self, sql, params=None):
                        super().execute(sql, params)
                        if self.connection.autocommit and str(sql).split(None, 1)[0].upper() in (
                                "UPDATE", "INSERT", "DELETE", "WITH"):
                            power.tick()
                return super().cursor(*args, cursor_factory=Cursor, **kwargs)

        def start() -> None:
            self.pool = psycopg2.pool.ThreadedConnectionPool(1, 8, dsn=dsn, options="-c timezone=UTC",
                                                             connection_factory=Told)
            monkeypatch.setattr(db_pool, "_pool", self.pool)
        self.start = start
        start()
        self.engine, self.heard = database.SessionLocal.kw["bind"], lambda _conn: self.tick()
        event.listen(self.engine, "commit", self.heard)

    def tick(self) -> None:
        self.n += 1
        if self.n == self.at:
            raise PowerCut()

    def down(self, cur) -> None:
        """No connection outlives the process: what it had not committed is gone."""
        cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND backend_type = 'client backend' AND pid <> pg_backend_pid()")
        self.engine.dispose()
        self.pool.closeall()
        self.start()

    def off(self) -> None:
        from sqlalchemy import event
        event.remove(self.engine, "commit", self.heard)
        self.pool.closeall()


@pytest.fixture
def power(node, scratch_dsn, monkeypatch):
    p = Power(scratch_dsn, monkeypatch)
    yield p
    p.off()


def _cut_at(cur, power, files, at, batch, monkeypatch) -> bool:
    """The library brought in, its first pass cut behind the `at`-th write.
    False where the pass ended before."""
    from canon import content
    monkeypatch.setattr(content, "CANON_BATCH", batch)
    empty(cur)
    bring(files)
    power.n, power.at = 0, at
    try:
        content.canonicalize_pending()
        content.distill_album_residue(dry_run=False)
    except PowerCut:
        power.at = None
        power.down(cur)
        return True
    power.at = None
    return False


@pytest.mark.parametrize("seed", CASES)
def test_the_querys_plan_decides_nothing(node, power, monkeypatch, seed):
    """The same files on two nodes are read in two orders: statistics alone
    change a plan."""
    with node.cursor() as cur:
        files = World(cur, seed).files()
        cur.execute("SELECT current_database()")
        name, right = cur.fetchone()[0], None
        try:
            for off in ((), ("hashjoin", "mergejoin"), ("hashagg", "seqscan"), ("sort", "nestloop")):
                cur.execute(f'ALTER DATABASE "{name}" RESET ALL')
                for way in off:
                    cur.execute(f'ALTER DATABASE "{name}" SET enable_{way} = off')
                power.down(cur)         # new connections take it
                empty(cur)
                bring(files)
                got = settled(cur, 2, monkeypatch)
                right = right or got
                assert differences(right, got) == [], off
        finally:
            cur.execute(f'ALTER DATABASE "{name}" RESET ALL')


@pytest.mark.parametrize("seed", CASES)
def test_a_cut_at_any_place_loses_nothing(node, power, monkeypatch, seed):
    """The library after a cut is one the uncut comes to by itself. Not always
    the same one: albums of an artist whose titles come out alike trade their
    names, and the row they then share, as he is asked again and again
    (B-307), and a cut asks some of them once more."""
    with node.cursor() as cur:
        files = World(cur, seed).files()
        assert not _cut_at(cur, power, files, None, 2, monkeypatch)
        writes = power.n
        uncut = [settled(cur, 2, monkeypatch)]
        for _ in range(4):
            cur.execute("UPDATE artists SET last_mb_sync = NULL")
            uncut.append(settled(cur, 2, monkeypatch))
        for at in random.Random(seed).sample(range(1, writes + 1), 5):
            assert _cut_at(cur, power, files, at, 2, monkeypatch), (at, writes)
            got = settled(cur, 2, monkeypatch)
            assert min((differences(right, got) for right in uncut), key=len) == [], (at, writes)


# -- the mark ---------------------------------------------------------------------

def record_of(s, by: str, title: str, seed: int = 0, songs: int = 5) -> list:
    """A record of the artist's in MusicBrainz: [(title, seconds)]."""
    from mb_fakes import gid, record
    held = getattr(s, "held", None)
    if held is None:
        held = s.held = {}
    if by not in held:
        held[by] = s.credit((s.artist(gid(by), by), by))
    listed = [(f"{title} {w}", 150 + seed * 20 + 17.0 * i)
              for i, w in enumerate("alpha bravo charlie delta echo foxtrot".split()[:songs])]
    record(s, held[by], title, listed, key=f"{by} {title}")
    return listed


def rip(by: str, album: str, songs: list, first: int = 1) -> None:
    bring([World._file(f"{by}/{album}", n, len(songs) + first - 1, t, by, by, album, sec)
           for n, (t, sec) in enumerate(songs, first)])


def albums(cur) -> dict:
    """{album: (its files, those with a recording, whether it has a group)}"""
    cur.execute("""SELECT al.title, count(*), count(f.recording_mbid), al.musicbrainz_id IS NOT NULL
                     FROM albums al JOIN album_variants v ON v.album_id = al.id
                     JOIN media_files f ON f.album_variant_id = v.id GROUP BY al.id""")
    return {r[0]: r[1:] for r in cur.fetchall()}


def marks(cur) -> dict:
    """{artist who names a file: whether he is due}"""
    cur.execute("""SELECT ar.name, bool_or(ar.last_mb_sync IS NULL OR f.content_at > ar.last_mb_sync)
                     FROM artists ar JOIN track_artists ta ON ta.artist_id = ar.id AND ta.role = 'primary'
                     JOIN owned_files f ON f.track_id = ta.track_id GROUP BY 1""")
    return dict(cur.fetchall())


def _then(monkeypatch, module, name: str, act) -> None:
    """`act` once, after the first call of the function."""
    real = getattr(module, name)

    def once(*args, **kwargs):
        monkeypatch.setattr(module, name, real)
        got = real(*args, **kwargs)
        act()
        return got
    monkeypatch.setattr(module, name, once)


def test_an_album_that_comes_while_the_pass_runs_is_taken_by_the_next(node, monkeypatch):
    """The mark was the time of the pass's end: later than the album, so no
    pass looked at it again."""
    from canon import content
    with node.cursor() as cur:
        s = Slice(cur)
        one, two = record_of(s, "Nova", "First"), record_of(s, "Nova", "Second", 3)
        rip("Nova", "First", one)
        _then(monkeypatch, content, "apply_artist", lambda: rip("Nova", "Second", two))
        content.canonicalize_pending()
        assert marks(cur) == {"Nova": True}
        assert content.canonicalize_pending()["pending"] == 1
        assert albums(cur) == {"First": (5, 5, True), "Second": (5, 5, True)}
        assert marks(cur) == {"Nova": False}


def test_an_import_still_open_when_the_pass_began_is_older_than_no_mark(node, scratch_dsn, monkeypatch):
    """A file carries the time its import's transaction began, and is seen
    when it commits: begun before the pass read its artists and committed
    after, it must still be newer than the mark."""
    import psycopg2
    from canon import content
    with node.cursor() as cur:
        s = Slice(cur)
        one, two = record_of(s, "Nova", "First"), record_of(s, "Nova", "Second", 3)
        rip("Nova", "First", one)
        rip("Nova", "Second", two)
        cur.execute("SELECT string_agg(quote_ident(column_name), ', ' ORDER BY ordinal_position) "
                    "FROM information_schema.columns WHERE table_name = 'media_files' "
                    "AND is_generated = 'NEVER' AND column_name <> 'content_at'")
        columns = cur.fetchone()[0]
        cur.execute("CREATE TABLE late AS SELECT f.* FROM media_files f JOIN album_variants v "
                    "ON v.id = f.album_variant_id WHERE v.raw_title = 'Second'")
        cur.execute("DELETE FROM media_files WHERE id IN (SELECT id FROM late)")
        importer = psycopg2.connect(scratch_dsn)
        with importer.cursor() as ic:           # its transaction, open before the pass
            ic.execute(f"INSERT INTO media_files ({columns}) SELECT {columns} FROM late")
            _then(monkeypatch, content, "apply_artist", importer.commit)
            content.canonicalize_pending()
        cur.execute("DROP TABLE late")
        importer.close()
        assert marks(cur) == {"Nova": True}
        content.canonicalize_pending()
        assert albums(cur)["Second"] == (5, 5, True) and marks(cur) == {"Nova": False}


def test_a_merge_marks_nobody_the_pass_did_not_take(node):
    """Two rows of one MBID, both naming files no pass has looked at: the
    merge leaves both where they are, and marked both."""
    from canon import content
    with node.cursor() as cur:
        s = Slice(cur)
        rip("Nova", "First", record_of(s, "Nova", "First"))
        rip("Marlow", "Second", record_of(s, "Marlow", "Second", 1))
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                    "SELECT %s, id, 'overlap_verified' FROM artists WHERE name = 'Nova'", (mb_fakes.gid("Nova"),))
        cur.execute("UPDATE album_artists SET mbid = %s", (mb_fakes.gid("Nova"),))
        [merged] = content.merge_collisions(dry_run=False)
        assert sorted(merged["artists"]) == ["Marlow", "Nova"]
        assert marks(cur) == {"Nova": True, "Marlow": True}
        content.canonicalize_pending()
        assert albums(cur) == {"First": (5, 5, True), "Second": (5, 5, True)}


def test_a_cut_pass_goes_on_where_it_stood(node, monkeypatch):
    """Six artists, the pass cut at the sixth: it began anew at each start
    and could not end on a computer switched off every evening."""
    from canon import content
    monkeypatch.setattr(content, "CANON_BATCH", 2)
    with node.cursor() as cur:
        s = Slice(cur)
        names = [f"Band {w}" for w in ("Amber", "Birch", "Cedar", "Delta", "Ember", "Fjord")]
        for i, name in enumerate(names):
            rip(name, "First", record_of(s, name, "First", i, 4))
        real, seen = content.apply_artist, []

        def apply(aid, name, *args):
            seen.append(name)
            if len(seen) == 6:
                raise PowerCut()
            return real(aid, name, *args)
        monkeypatch.setattr(content, "apply_artist", apply)
        with pytest.raises(PowerCut):
            content.canonicalize_pending()
        assert [n for n, due_ in marks(cur).items() if due_] == names[4:]
        assert content.canonicalize_pending()["artists"] == 2
        assert seen == names + names[4:] and not due(cur)


def test_a_settle_that_fails_is_made_again(node, monkeypatch):
    """One transaction for the whole pass, after the mark: it failed once,
    and was never made. Now a copy it fails on costs its own artists a pass."""
    from canon import content, occurrence
    with node.cursor() as cur:
        s = Slice(cur)
        for i, name in enumerate(("Nova", "Marlow", "Kilnworks")):
            rip(name, "First", record_of(s, name, "First", i))
        cur.execute("SELECT v.id FROM album_variants v JOIN album_artists aa ON aa.album_id = v.album_id "
                    "JOIN artists a ON a.id = aa.artist_id WHERE a.name = 'Marlow'")
        bad = cur.fetchone()[0]
        real, settled_ = occurrence.settle_copies, []

        def settle(db, copies=None, *args, **kwargs):
            if bad in (copies or ()):
                raise RuntimeError("a deadlock")
            settled_.extend(copies)
            return real(db, copies, *args, **kwargs)
        monkeypatch.setattr(occurrence, "settle_copies", settle)
        assert content.canonicalize_pending()["errors"] == 1
        assert marks(cur) == {"Nova": False, "Marlow": True, "Kilnworks": False} and len(set(settled_)) == 2
        monkeypatch.setattr(occurrence, "settle_copies", real)
        assert content.canonicalize_pending()["pending"] == 1 and not due(cur)


def test_what_wakes_an_artist_while_his_batch_runs_wakes_him(node, monkeypatch):
    from canon import content
    with node.cursor() as cur:
        rip("Nova", "First", record_of(Slice(cur), "Nova", "First"))
        _then(monkeypatch, content, "assign_name_exact",
              lambda: node.cursor().execute("UPDATE artists SET last_mb_sync = NULL"))
        content.canonicalize_pending()
        assert marks(cur) == {"Nova": True}
        content.canonicalize_pending()
        assert marks(cur) == {"Nova": False}


# -- the albums that arrive ---------------------------------------------------------

@pytest.fixture
def arriving(node, monkeypatch):
    """Nova's "First" has four songs of its six here, Marlow's "Second" is
    whole; no pass that takes the albums that arrive was made yet. `more(n)`
    brings its n-th song; `asked` is [(an artist a pass took, whether his
    arriving albums with him)], emptied by `take`, which makes a pass."""
    from types import SimpleNamespace
    from canon import content
    with node.cursor() as cur:
        cur.execute("DELETE FROM user_settings WHERE key = %s", (content.ARRIVING_ASKED_KEY,))
        cur.execute("TRUNCATE mb_slice_fetches")
        s = Slice(cur)
        songs = record_of(s, "Nova", "First", songs=6)
        second = record_of(s, "Marlow", "Second", 3)
    real, asked = content.resolve_artist, []

    def resolve(aid, name, *args, **kwargs):
        asked.append((name, kwargs["take_arriving"]))
        return real(aid, name, *args, **kwargs)
    monkeypatch.setattr(content, "resolve_artist", resolve)

    def more(n: int) -> None:
        title, seconds = songs[n - 1]
        bring([World._file("Nova/First", n, len(songs), title, "Nova", "Nova", "First", seconds)])

    def take(**how) -> list:
        asked.clear()
        st = content.canonicalize_pending(**how)
        assert st["errors"] == 0 and st["pending"] == len(asked), st
        return list(asked)
    for n in (1, 2, 3, 4):
        more(n)
    rip("Marlow", "Second", second)
    return SimpleNamespace(take=take, more=more, asked=asked)


def test_an_album_not_all_here_is_asked_as_it_stands_once(node, arriving):
    """A person's scan takes it, and the next that brought nothing takes
    nobody: each took every artist of such an album (B-670)."""
    assert sorted(arriving.take()) == [("Marlow", True), ("Nova", True)]
    with node.cursor() as cur:
        assert albums(cur) == {"First": (4, 4, True), "Second": (5, 5, True)}
    assert arriving.take() == [] and arriving.take() == []


def _a_file_changed(cur, arriving):
    cur.execute("UPDATE media_files SET content_at = now() WHERE file_path LIKE '%/Nova/First/02.flac'")


def _a_file_went(cur, arriving):
    import scanner
    cur.execute("SELECT id FROM media_files WHERE file_path LIKE '%/Nova/First/02.flac'")
    scanner._prune_files([cur.fetchone()[0]], scanner._prune_stats(), dry_run=False, progress_cb=None, cancel_check=None)


def _another_dump(cur, arriving):
    cur.execute("UPDATE user_settings SET value = '\"20261223-002203\"' WHERE key = 'musicbrainz.db_version'")


def _a_slice(cur, arriving):
    cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids, payload_sha256) VALUES ('someone', 1, 'its rows')")


@pytest.mark.parametrize("what", [lambda cur, arriving: arriving.more(5), _a_file_changed, _a_file_went, _another_dump, _a_slice],
                         ids=["came", "changed", "went", "another dump", "a slice"])
@pytest.mark.parametrize("a_watchers_first", [False, True])
def test_an_album_not_all_here_is_asked_again_when_that_changed(node, arriving, what, a_watchers_first):
    """And once: whichever pass comes first, a watcher's leaves the album to
    the next that takes it as it stands."""
    arriving.take()
    with node.cursor() as cur:
        what(cur, arriving)
        if a_watchers_first:
            assert set(arriving.take(take_arriving=False)) <= {("Nova", False)}
        assert arriving.take() == [("Nova", True)]
        assert arriving.take() == []


def test_a_file_gone_from_an_album_the_pass_made_of_two_has_it_asked_again(node, arriving):
    """Four songs and three were two albums as that pass began, and are one
    of seven behind it: six are fewer."""
    with node.cursor() as cur:
        cur.execute("SELECT f.track_number, t.title, f.duration_seconds::float FROM media_files f JOIN tracks t ON t.id = f.track_id "
                    "WHERE f.file_path LIKE '%/Nova/First/%' ORDER BY 1 LIMIT 3")
        bring([World._file("Nova/First again", n, 6, title, "Nova", "Nova", "First (CD1)", seconds) for n, title, seconds in cur.fetchall()])
        assert len(albums(cur)) == 3
        arriving.take()
        assert len(albums(cur)) == 2
        _a_file_went(cur, arriving)
        assert arriving.take() == [("Nova", True)] and arriving.take() == []


def test_a_song_of_it_by_another_has_everyone_on_it_asked_again(node, arriving):
    """The album is what is asked as it stands: his own files are no newer."""
    arriving.take()
    bring([World._file("Nova/First", 5, 6, "A duet", "Marlow", "Nova", "First", 200)])
    assert sorted(arriving.take()) == [("Marlow", True), ("Nova", True)]
    assert arriving.take() == []


def test_the_last_file_of_an_album_is_taken_by_whichever_pass_is_next(node, arriving):
    arriving.take()
    arriving.more(5)
    arriving.more(6)
    assert arriving.take(take_arriving=False) == [("Nova", False)]
    with node.cursor() as cur:
        assert albums(cur)["First"] == (6, 6, True)
    assert arriving.take() == []


def test_an_album_a_pass_left_is_asked_by_the_next_that_takes_it(node, arriving):
    """A watcher's pass has had its artist, on whatever ground: the files it
    came with, or a wake of his own."""
    assert sorted(arriving.take(take_arriving=False)) == [("Marlow", False), ("Nova", False)]
    with node.cursor() as cur:
        assert not albums(cur)["First"][2]
        assert ("Nova", True) in arriving.take() and albums(cur)["First"] == (4, 4, True)
        cur.execute("UPDATE artists SET last_mb_sync = NULL WHERE name = 'Nova'")
        assert arriving.take(take_arriving=False) == [("Nova", False)]
        assert arriving.take() == [("Nova", True)] and arriving.take() == []


@pytest.mark.parametrize("then", [True, False])
@pytest.mark.parametrize("at", ["Marlow", "Nova"])
def test_a_scan_cut_short_leaves_no_album_waiting(node, arriving, monkeypatch, at, then):
    """The pass that takes the arriving is cut before the artist or behind
    him; a person's pass is next, or a watcher's and then his."""
    from canon import content
    monkeypatch.setattr(content, "CANON_BATCH", 1)
    real = content.apply_artist

    def apply(aid, name, *args):
        if name == at:
            raise PowerCut()
        return real(aid, name, *args)
    monkeypatch.setattr(content, "apply_artist", apply)
    with pytest.raises(PowerCut):
        content.canonicalize_pending()
    monkeypatch.setattr(content, "apply_artist", real)
    if not then:
        arriving.take(take_arriving=False)
    arriving.take()
    with node.cursor() as cur:
        assert albums(cur) == {"First": (4, 4, True), "Second": (5, 5, True)} and not due(cur)
    assert arriving.take() == []


@pytest.mark.parametrize("a_watchers_first", [False, True])
def test_a_file_of_it_that_comes_while_the_pass_runs_has_it_asked_again(node, arriving, monkeypatch, a_watchers_first):
    from canon import content
    _then(monkeypatch, content, "apply_artist", lambda: arriving.more(5))
    arriving.take()
    if a_watchers_first:
        assert arriving.take(take_arriving=False) == [("Nova", False)]
    assert arriving.take() == [("Nova", True)] and arriving.take() == []
    with node.cursor() as cur:
        assert albums(cur)["First"] == (5, 5, True)


def test_a_file_that_goes_behind_a_pass_that_read_it_has_it_asked_again(node, arriving, monkeypatch):
    """The removal is made before the pass takes the artist and committed when
    it has read his files, and he was due before either: no mark tells that
    the album was asked with a song it has no more."""
    import threading
    import scanner
    from canon import content
    made, read = threading.Event(), threading.Event()

    def names(*args, _real=scanner.name_by_discs, **kwargs):       # the removal's last step before its commit
        made.set()
        assert read.wait(60)
        return _real(*args, **kwargs)

    def hold(*args, _real=content._hold, **kwargs):
        if not made.is_set():
            removal.start()
            assert made.wait(60)
        return _real(*args, **kwargs)

    def resolve(aid, name, *args, _real=content.resolve_artist, **kwargs):
        got = _real(aid, name, *args, **kwargs)
        if name == "Nova":
            read.set()
            removal.join()
        return got
    monkeypatch.setattr(scanner, "name_by_discs", names)
    monkeypatch.setattr(content, "_hold", hold)
    monkeypatch.setattr(content, "resolve_artist", resolve)
    with node.cursor() as cur, node.cursor() as other:
        removal = threading.Thread(target=_a_file_went, args=(other, arriving))
        assert ("Nova", True) in arriving.take()
        assert arriving.take() == [("Nova", True)]
        assert albums(cur)["First"] == (3, 3, True)
        assert arriving.take() == []


def test_no_removal_waits_for_who_holds_an_artist(node, arriving, scratch_dsn):
    """A pass that gives an album its group holds artists to its commit and
    may want the files the removal has: each would wait for the other."""
    import threading
    import psycopg2
    arriving.take()
    a_pass = psycopg2.connect(scratch_dsn)
    try:
        a_pass.cursor().execute("UPDATE artists SET last_mb_sync = last_mb_sync")
        removal = threading.Thread(target=lambda: _a_file_went(node.cursor(), arriving))
        removal.start()
        removal.join(20)
        waited = removal.is_alive()
    finally:
        a_pass.close()
    removal.join()
    assert not waited
    assert arriving.take() == [("Nova", True)] and arriving.take() == []


@pytest.mark.parametrize("held, wanted", [("Marlow", "Nova"), ("Nova", "Marlow")])
def test_a_scan_that_waits_for_an_artist_holds_no_other(node, arriving, scratch_dsn, held, wanted):
    """It clears the marks of all who are on such albums, beside passes and
    removals that hold artists in an order of their own."""
    import threading
    import time
    import psycopg2
    from canon import content
    bring([World._file("Nova/First", 5, 6, "A duet", "Marlow", "Nova", "First", 200)])
    arriving.take()
    other = psycopg2.connect(scratch_dsn)
    ended = []
    scan = threading.Thread(target=lambda: ended.append(content._ask_the_arriving()))
    mine = "UPDATE artists SET last_mb_sync = last_mb_sync WHERE name = %s"
    with node.cursor() as cur, other.cursor() as oc:
        _a_file_changed(cur, arriving)
        oc.execute("SET lock_timeout = '5s'")
        oc.execute(mine, (held,))
        scan.start()
        while scan.is_alive():
            cur.execute("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted)")
            if cur.fetchone()[0]:
                break
            time.sleep(0.01)
        try:
            oc.execute(mine, (wanted,))
        finally:
            other.close()
            scan.join()
    assert ended
    assert sorted(arriving.take()) == [("Marlow", True), ("Nova", True)] and arriving.take() == []


def test_a_scan_cut_before_it_wrote_when_it_began_asks_again(node, arriving, monkeypatch):
    from canon import content
    arriving.take()
    real = content.db_execute

    def execute(sql, *args):
        if "INSERT INTO user_settings" in sql:
            raise PowerCut()
        return real(sql, *args)
    with node.cursor() as cur:
        _a_file_went(cur, arriving)
        monkeypatch.setattr(content, "db_execute", execute)
        with pytest.raises(PowerCut):
            content.canonicalize_pending()
        monkeypatch.setattr(content, "db_execute", real)
        assert arriving.take(take_arriving=False) == [("Nova", False)]
        assert arriving.take() == [("Nova", True)] and arriving.take() == []


# -- the layers of a pass ------------------------------------------------------------

def test_a_copys_own_lengths_speak_before_its_neighbours_title(node):
    """Untitled files under a neighbour's name, and exactly the lengths of
    another record: an edition takes its neighbour's group behind the
    positional pass, never in its artist's batch."""
    from canon import content
    with node.cursor() as cur:
        s = Slice(cur)
        rip("Nova", "First Light", record_of(s, "Nova", "First Light"))
        other = record_of(s, "Nova", "Second Sun", 3)
        rip("Nova", "First Light (Deluxe Edition)", [(f"Track {n}", sec) for n, (_, sec) in enumerate(other, 1)])
        content.canonicalize_pending()
        assert albums(cur) == {"First Light": (5, 5, True), "Second Sun": (5, 5, True)}


@pytest.mark.parametrize("where", ("before", "behind"))
def test_an_edition_takes_its_neighbours_group_after_a_cut_too(node, monkeypatch, where):
    """Behind the positional pass, which a cut may keep from it: his mark
    waits for it."""
    from canon import content
    with node.cursor() as cur:
        s = Slice(cur)
        rip("Nova", "First Light", record_of(s, "Nova", "First Light"))
        rip("Nova", "First Light (Deluxe Edition)", [("Untold", 100), ("Unheard", 131), ("Unseen", 177)])
        real = content.apply_editions

        def editions(*args, attach=True, **kwargs):
            if attach and where == "before":
                raise PowerCut()
            st = real(*args, attach=attach, **kwargs)
            if attach:
                raise PowerCut()
            return st
        monkeypatch.setattr(content, "apply_editions", editions)
        with pytest.raises(PowerCut):
            content.canonicalize_pending()
        monkeypatch.setattr(content, "apply_editions", real)
        cur.execute("SELECT count(*) FROM album_variants WHERE positional_asked = 'owed'")
        assert cur.fetchone()[0] == (where == "behind") and due(cur) == 1
        content.canonicalize_pending()
        cur.execute("SELECT count(*) FROM album_variants WHERE positional_asked = 'owed'")
        assert cur.fetchone()[0] == 0 and not due(cur)
        assert [group for *_, group in albums(cur).values()] == [True, True]


def test_an_edition_refused_is_asked_again_with_its_artist_alone(node, monkeypatch):
    """"Harbour" stands beside the live album in its key and is none of it."""
    from canon import content
    with node.cursor() as cur:
        s = Slice(cur)
        rip("Nova", "Harbour (Live at the Mill)", record_of(s, "Nova", "Harbour (Live at the Mill)"))
        rip("Nova", "Harbour", [("Untold", 100), ("Unheard", 131), ("Unseen", 177)])
        rip("Marlow", "Second", record_of(s, "Marlow", "Second", 1))
        real, asked = content._attach_to_group, []
        monkeypatch.setattr(content, "_attach_to_group",
                            lambda db, album, *args: (asked.append(album), real(db, album, *args))[1])
        content.canonicalize_pending()
        assert albums(cur)["Harbour"] == (3, 0, False) and not due(cur)
        cur.execute("SELECT id::text FROM albums WHERE title = 'Harbour'")
        bare = cur.fetchone()[0]
        assert bare in asked
        asked.clear()
        cur.execute("UPDATE artists SET last_mb_sync = NULL WHERE name = 'Marlow'")
        content.canonicalize_pending()
        assert not asked and not due(cur)


def test_two_who_share_an_album_do_not_wake_each_other(node, monkeypatch):
    """Each has an album beside an edition of his own that is none of it, and
    a pass over the one asks the other's too: he is held for it, due if it is
    cut or fails, keeps a wake that comes meanwhile, and has the mark he had."""
    from canon import content, positional
    with node.cursor() as cur:
        s = Slice(cur)
        for i, (by, title) in enumerate((("Nova", "Harbour"), ("Marlow", "Skylark"))):
            live = f"{title} (Live at the Mill)"
            rip(by, live, record_of(s, by, live, i))
            rip(by, title, [("Untold", 100 + i), ("Unheard", 131 + i), ("Unseen", 177 + i)])
        rip("Nova", "Joint", [("Alone", 90), ("Together", 95)])
        content.canonicalize_pending()
        cur.execute("INSERT INTO album_artists (album_id, artist_id, role) SELECT al.id, ar.id, 'primary' "
                    "FROM albums al, artists ar WHERE al.title = 'Joint' AND ar.name = 'Marlow'")
        # and one of its songs is his too: an owned album's artists are its files' (occurrence._artists_of_files)
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) SELECT f.track_id, ar.id, 'primary' "
                    "FROM media_files f, artists ar WHERE f.file_path LIKE '%/Joint/02.flac' AND ar.name = 'Marlow'")
        cur.execute("SELECT id::text FROM albums WHERE title = 'Skylark'")
        his = cur.fetchone()[0]
        real, run, asked, meanwhile = content._attach_to_group, positional.run, [], []

        def split(db, album, *args):
            asked.append(album)
            if album == his and "fails" in meanwhile:
                raise RuntimeError("deadlock detected")
            return real(db, album, *args)

        def positions(**kwargs):
            if "cut" in meanwhile:
                raise PowerCut()
            if "woken" in meanwhile:
                cur.execute("UPDATE artists SET last_mb_sync = NULL WHERE name = 'Marlow'")
            return run(**kwargs)
        monkeypatch.setattr(content, "_attach_to_group", split)
        monkeypatch.setattr(positional, "run", positions)

        def his_mark():
            cur.execute("SELECT last_mb_sync FROM artists WHERE name = 'Marlow'")
            return cur.fetchone()[0]
        mark = his_mark()
        for what, nova, marlows in ((None, False, False), ("cut", True, True), ("fails", False, True),
                                    ("woken", False, True)):
            meanwhile[:] = [what]
            asked.clear()
            cur.execute("UPDATE artists SET last_mb_sync = CASE WHEN name = 'Marlow' THEN %s END", (mark,))
            try:
                content.canonicalize_pending()
            except PowerCut:
                pass
            assert (his in asked, marks(cur)) == (what != "cut", {"Nova": nova, "Marlow": marlows}), what
            assert what or his_mark() == mark
            meanwhile.clear()
            content.canonicalize_pending()
            assert not due(cur)


def test_no_neighbour_speaks_where_the_positional_pass_could_not(node, monkeypatch):
    """It is one transaction over every copy; a deadlock ends it, and the
    group a neighbour's title gave kept the copy from it ever after."""
    from canon import content, positional
    with node.cursor() as cur:
        s = Slice(cur)
        rip("Nova", "First Light", record_of(s, "Nova", "First Light"))
        other = record_of(s, "Nova", "Second Sun", 3)
        rip("Nova", "First Light (Deluxe Edition)", [(f"Track {n}", sec) for n, (_, sec) in enumerate(other, 1)])
        real = positional.run

        def deadlock(**kwargs):
            raise RuntimeError("deadlock detected")
        monkeypatch.setattr(positional, "run", deadlock)
        assert content.canonicalize_pending()["errors"] == 1 and marks(cur) == {"Nova": True}
        monkeypatch.setattr(positional, "run", real)
        content.canonicalize_pending()
        assert albums(cur) == {"First Light": (5, 5, True), "Second Sun": (5, 5, True)}


def test_a_debt_outlives_a_positional_pass_that_fails(node, monkeypatch):
    """A cut left the copy bound and its artist marked: with the debt paid
    and nothing asked, his other edition had no group till his next news."""
    from canon import content, positional
    with node.cursor() as cur:
        s = Slice(cur)
        rip("Nova", "First Light", record_of(s, "Nova", "First Light"))
        rip("Nova", "First Light (Deluxe Edition)", [("Untold", 100), ("Unheard", 131), ("Unseen", 177)])
        real = content._attach_to_group
        monkeypatch.setattr(content, "_attach_to_group", lambda db, album, *args: None)
        content.canonicalize_pending()
        monkeypatch.setattr(content, "_attach_to_group", real)
        cur.execute("UPDATE album_variants SET positional_asked = 'owed' WHERE raw_title = 'First Light'")
        assert marks(cur) == {"Nova": False} and albums(cur)["First Light (Deluxe Edition)"][2] is False
        run = positional.run

        def deadlock(**kwargs):
            raise RuntimeError("deadlock detected")
        monkeypatch.setattr(positional, "run", deadlock)
        assert content.canonicalize_pending()["errors"] == 1
        monkeypatch.setattr(positional, "run", run)
        content.canonicalize_pending()
        assert [group for *_, group in albums(cur).values()] == [True, True] and not due(cur)
        assert positional.owed() == ([], [])


def test_an_album_whose_editions_fail_costs_its_artist_another_pass(node, monkeypatch):
    from canon import card_names, content
    with node.cursor() as cur:
        s = Slice(cur)
        rip("Nova", "First Light", record_of(s, "Nova", "First Light"))
        rip("Marlow", "Second", record_of(s, "Marlow", "Second", 1))
        cur.execute("SELECT id::text FROM artists WHERE name = 'Marlow'")
        lost, real = cur.fetchone()[0], card_names._Reading.answer

        def answer(reading, artist):
            if artist == lost:
                raise RuntimeError("deadlock detected")
            return real(reading, artist)
        monkeypatch.setattr(card_names._Reading, "answer", answer)
        content.canonicalize_pending()
        assert marks(cur) == {"Nova": False, "Marlow": True}
        monkeypatch.setattr(card_names._Reading, "answer", real)
        content.canonicalize_pending()
        assert not due(cur)


def test_a_slice_that_comes_between_the_layers_is_not_marked_away(node, monkeypatch):
    """It may say that the name is two artists', which the track layer does not ask."""
    from canon import content
    with node.cursor() as cur:
        bring([World._file("Various/Sampler", 1, 1, "Untold", "Nova", "Kilnworks", "Sampler", 100)])
        cur.execute("UPDATE artists SET last_mb_sync = NULL")
        cur.execute("SELECT id::text AS id FROM artists WHERE name = 'Nova'")
        nova, p = {"id": cur.fetchone()[0], "name": "Nova"}, content._Pass({}, None, True)
        monkeypatch.setattr(content.confirm, "required", lambda: True)
        assert content._hold(p, [nova], track_layer=True) == [nova] and not p.since and marks(cur)["Nova"]
        monkeypatch.setattr(content.confirm, "required", lambda: False)
        assert content._hold(p, [nova], track_layer=True) == [nova] and nova["id"] in p.since


@pytest.mark.parametrize("comes", ("an album", "a wake"))
def test_what_comes_between_an_artists_two_layers_is_not_marked_away(node, monkeypatch, comes):
    """An artist known by one song on a sampler is the track layer's, behind
    every group of the pass: the mark it wrote was read then, and an album of
    his brought meanwhile, or a wake, was older."""
    from canon import content
    with node.cursor() as cur:
        s = Slice(cur)
        one, two = record_of(s, "Nova", "First"), record_of(s, "Nova", "Second", 3)
        bring([World._file("Various/Sampler", 1, 1, one[0][0], "Nova", "Kilnworks", "Sampler", one[0][1])])
        if comes == "a wake":       # an album MusicBrainz has no word on: no plan names it
            rip("Nova", "Demo", [("Untold", 100), ("Unheard", 131), ("Unseen", 177)])
            real = content.resolve_artist
            monkeypatch.setattr(content, "resolve_artist", lambda *a, **k: {**real(*a, **k), "albums": []})

        def act():
            if comes == "a wake":
                node.cursor().execute("UPDATE artists SET last_mb_sync = NULL WHERE name = 'Nova'")
            else:
                rip("Nova", "Second", [(t, sec + 6) for t, sec in two])
        _then(monkeypatch, content, "_positional_layer", act)
        content.canonicalize_pending()
        assert marks(cur)["Nova"] is True
        if comes == "an album":
            content.canonicalize_pending()
            assert albums(cur)["Second"] == (5, 5, True) and marks(cur) == {"Nova": False}


def test_a_group_set_in_the_pass_costs_the_track_layer_no_second(node):
    """The group wakes the sampler's other artists, whom this pass has yet to take."""
    from canon import content
    with node.cursor() as cur:
        s = Slice(cur)
        one = record_of(s, "Nova", "First")
        kiln = record_of(s, "Kilnworks", "Sampler", 2, 4)
        bring([World._file("Various/Sampler", n, 5, t, by, "Kilnworks", "Sampler", sec)
               for n, (t, sec, by) in enumerate([*((t, sec, "Kilnworks") for t, sec in kiln),
                                                 (*one[0], "Nova")], 1)])
        # a file and a mark are told apart by the wall clock, which a machine sets back
        # by a second now and then: the files are an hour old, and only a wake is due
        cur.execute("UPDATE media_files SET content_at = content_at - interval '1 hour'")
        content.canonicalize_pending()
        assert albums(cur)["Sampler"][2] is True
        assert marks(cur) == {"Nova": False, "Kilnworks": False}


def test_one_artist_whose_names_fail_holds_up_nobody_else(node, monkeypatch):
    from canon import content
    with node.cursor() as cur:
        s = Slice(cur)
        for i, name in enumerate(("Nova", "Marlow", "Kilnworks", "Tarn")):
            rip(name, "First", record_of(s, name, "First", i))
        cur.execute("SELECT id::text FROM artists WHERE name = 'Kilnworks'")
        bad, real = cur.fetchone()[0], content.rename_to_canonical

        def rename(*args, artist_ids=None, **kwargs):
            if bad in artist_ids:
                raise RuntimeError("a name no row can take")
            return real(*args, artist_ids=artist_ids, **kwargs)
        monkeypatch.setattr(content, "rename_to_canonical", rename)
        for _ in range(3):      # a background pass takes so many a time
            assert content.canonicalize_pending(limit=2)["errors"] == 1
        assert marks(cur) == {"Nova": False, "Marlow": False, "Kilnworks": True, "Tarn": False}
        assert all(group for *_, group in albums(cur).values())


@pytest.mark.parametrize("known_first", (False, True), ids=("his-files-first", "his-name-first"))
def test_an_mbid_a_name_gave_is_proven_by_the_music_that_comes_later(node, known_first):
    """"Nova" has MusicBrainz's very name and music MusicBrainz lacks; the
    files of "The Nova" are his recordings. Whichever came first, the MBID
    ends as the content's word: until it was asked in one pass, one the name
    had given stayed the name's."""
    from canon import content
    with node.cursor() as cur:
        s = Slice(cur)
        s.held = {"Nova": s.credit((s.artist(mb_fakes.gid("Nova"), "Nova", ("The Nova",)), "Nova"))}
        songs = record_of(s, "Nova", "First")
        unknown = [("Untold", 100), ("Unheard", 131), ("Unseen", 177)]
        for by, title, listed in ((("Nova", "Demo", unknown), ("The Nova", "First", songs)) if known_first
                                  else (("The Nova", "First", songs), ("Nova", "Demo", unknown))):
            rip(by, title, listed)
            for _ in range(3):
                content.canonicalize_pending()
        assert not due(cur)
        cur.execute("SELECT a.name, am.confidence::text FROM artist_mbids am JOIN artists a ON a.id = am.artist_id")
        assert cur.fetchall() == [("Nova", "overlap_verified")]


@pytest.mark.parametrize("source, target, right", [
    (None, "2026-01-02", None), ("2026-01-02", None, None), ("2026-01-02", "2026-01-01", "2026-01-01")])
def test_a_merge_of_two_rows_that_name_files_is_due_where_one_was(node, source, target, right):
    """The identity rule's own merge (rekey) keeps the older of the marks."""
    import database
    from canon.identity import recanonicalize_artist
    from uuid_utils import artist_uuid
    with node.cursor() as cur:
        for name, mark in (("Novah", source), ("Nova", target)):
            rip(name, f"By {name}", [("One", 100), ("Two", 131)])
            cur.execute("UPDATE artists SET last_mb_sync = %s WHERE name = %s", (mark, name))
        with database.SessionLocal() as db:
            recanonicalize_artist(db, str(artist_uuid("Novah")), "Nova", rekey=True)
            db.commit()
        cur.execute("SELECT name, to_char(last_mb_sync, 'YYYY-MM-DD') FROM artists")
        assert cur.fetchall() == [("Nova", right)]


def test_an_album_has_its_groups_genres_with_its_group(node, monkeypatch):
    """CANON-LOWS-1 (B-641, S6): MusicBrainz's genres came with a dump's load
    and with a minted album alone, so an album recognised the day after had
    none until the next load. Behind every step that writes groups each owned
    album has its own group's genres and no other's, whichever tier gave it."""
    from canon import content
    from normalize_genres import normalize_genre_name
    genres = ("Ambient", "Blues", "Country", "Disco", "Dub", "Folk", "Funk", "Gospel", "House", "Jazz", "Metal",
              "Opera", "Punk", "Reggae", "Rock", "Ska", "Soul", "Techno", "Trance", "Waltz")

    def wrong(cur) -> list:
        cur.execute("""
            SELECT al.title, g.name, ARRAY(SELECT x.name FROM album_genres ag JOIN genres x ON x.id = ag.genre_id
                                            WHERE ag.album_id = al.id AND ag.source = 'mb')
              FROM albums al LEFT JOIN mb_release_group rg ON rg.gid = al.musicbrainz_id
              LEFT JOIN mb_release_group_tag rgt ON rgt.release_group = rg.id LEFT JOIN mb_genre g ON g.id = rgt.tag
             WHERE EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = al.id)""")
        return [r for r in cur.fetchall() if r[2] != ([normalize_genre_name(r[1])] if r[1] else [])]

    tiers = {"overlap_verified": 0, "positional": 0, "residue": 0}
    with node.cursor() as cur:
        for seed in range(4):
            files = World(cur, seed).files()
            empty(cur)
            cur.execute("TRUNCATE mb_genre, mb_tag, mb_release_group_tag, genres CASCADE")
            cur.execute("""INSERT INTO mb_genre (id, name) SELECT n, lower(name)
                             FROM unnest(%s::text[]) WITH ORDINALITY AS g(name, n)""", (list(genres),))
            cur.execute("INSERT INTO mb_tag (id, name) SELECT id, name FROM mb_genre")
            cur.execute("""INSERT INTO mb_release_group_tag (release_group, tag, count)
                           SELECT id, row_number() OVER (ORDER BY id), 3 FROM mb_release_group""")
            bring(files)
            for _ in range(4):
                assert content.canonicalize_pending()["errors"] == 0
                assert wrong(cur) == [], ("canon", seed)
                tiers["residue"] += content.distill_album_residue(dry_run=False)["bound"]
                assert wrong(cur) == [], ("residue", seed)
            cur.execute("SELECT mb_match_confidence::text, count(*) FROM albums "
                        "WHERE mb_match_confidence IS NOT NULL GROUP BY 1")
            for tier, n in cur.fetchall():
                tiers[tier] += n
    assert all(tiers.values()), tiers


def test_the_genres_of_a_group_an_album_no_longer_holds_go(node):
    """What the targeted form leaves is what a reload would; an album another
    author gave keeps his genres, and one whose group is not here its own."""
    from canon.genres import materialize_album_genres, refresh_album_mb_genres
    from uuid_utils import genre_uuid
    with node.cursor() as cur:
        empty(cur)
        cur.execute("TRUNCATE mb_genre, mb_tag, mb_release_group, mb_release_group_tag, genres CASCADE")
        cur.execute("INSERT INTO mb_genre (id, name) VALUES (1, 'jazz'), (2, 'rock')")
        cur.execute("INSERT INTO mb_tag (id, name) VALUES (1, 'jazz'), (2, 'rock')")
        s = Slice(cur)
        credit = s.credit((s.artist(mb_fakes.gid("Nova"), "Nova"), "Nova"))
        rock, bare = (s.release_group(mb_fakes.gid(t), t, credit) for t in ("Rock", "Bare"))
        cur.execute("INSERT INTO mb_release_group_tag (release_group, tag, count) VALUES (%s, 2, 4), (%s, 1, 0)",
                    (rock, bare))
        cur.execute("INSERT INTO genres (id, name) VALUES (%s, 'Jazz')", (str(genre_uuid("Jazz")),))
        albums = {}
        for name, group, conf, imported in (("moved", "Rock", None, False), ("to a bare one", "Bare", None, False),
                                            ("another author's", "Rock", None, True), ("not here", "Away", None, False),
                                            ("judged", "Rock", "ai", False)):
            albums[name] = str(uuid.uuid4())
            cur.execute("INSERT INTO albums (id, title, musicbrainz_id, mb_match_confidence, imported) "
                        "VALUES (%s, %s, %s, %s, %s)", (albums[name], name, mb_fakes.gid(group), conf, imported))
            if name != "judged":
                cur.execute("INSERT INTO album_genres (album_id, genre_id, source, count) VALUES "
                            "(%s, %s, 'mb', 9), (%s, %s, 'filetag', 1)",
                            (albums[name], str(genre_uuid("Jazz")), albums[name], str(genre_uuid("Jazz"))))

        def held(source):
            cur.execute("SELECT al.title, x.name, ag.count FROM album_genres ag JOIN albums al ON al.id = ag.album_id "
                        "JOIN genres x ON x.id = ag.genre_id WHERE ag.source = %s ORDER BY 1, 2", (source,))
            return cur.fetchall()
        tagged = held("filetag")
        assert materialize_album_genres(albums.values()) == 2
        assert held("mb") == [("another author's", "Jazz", 9), ("another author's", "Rock", 4),
                              ("moved", "Rock", 4), ("not here", "Jazz", 9)]
        assert materialize_album_genres(albums.values()) == 0
        assert held("filetag") == tagged
        cur.execute("DELETE FROM albums WHERE title IN ('another author''s', 'not here')")
        left = held("mb")
        refresh_album_mb_genres()
        assert held("mb") == left
