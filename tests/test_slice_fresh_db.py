"""An answered name is closed for the dump it was answered from, not for good
(B-638): what MusicBrainz learnt of an artist after his slice was cut comes to
a node without the dump once an event of the node's own says it is there —
MusicBrainz's list of his groups, or a copy no group names — and a source
serves a later dump. Two nodes, each on a database of its own built from the
migrations: one holds the dump and builds slices, the other asks through its
own cycle (desktop/p2p/mb_slice_cycle.py), MusicBrainz faked. Skipped without a
cluster.

Checked: the album is recognised and the shelf shows it; a name is asked once
a list, whatever number of dumps comes, and by nobody who never heard the
artist; a request carries one need, goes to a replica that says it holds it
before the dump node, and to none that does not; what an older peer, or one
that says what is not so, answers changes nothing here; and an answer that
lacks what the held one says does not take its place, unless MusicBrainz says
the same."""

import asyncio
import functools
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

import mb_fakes  # noqa: E402
from desktop import mb_slice_client  # noqa: E402
from desktop.mb_slice_client import MBSliceClient  # noqa: E402
from desktop.p2p import mb_slice_cycle, mb_slice_queries as q, slice_rebuild  # noqa: E402
from desktop.p2p.sync_walk import DeadAddresses  # noqa: E402
from mb_fakes import FakeMusicBrainz, Library, Slice, credit, drain, gid  # noqa: E402
from tests import slice_certs  # noqa: E402
from tests.slice_certs import certificate, pub, trust  # noqa: E402

A = gid("sade")
SONGS = {title: [(f"{title} {w}", 200 + i * 9 + len(title)) for i, w in enumerate(words)]
         for title, words in {"First Album": ["amber", "birch", "cedar", "dune", "ember"],
                              "Second Album": ["fern", "gorse", "hazel", "iris", "juniper"],
                              "Third Album": ["kelp", "larch", "maple", "nettle", "olive"],
                              "Fourth Album": ["pine", "quince", "rowan", "sedge", "thyme"]}.items()}


@functools.cache
def dump_version(days_ago: int) -> str:
    """One dump a day: asked twice, a second apart, it is the same one."""
    return slice_certs.dump_version(days_ago)


@pytest.fixture(scope="module")
def dump_dsn(scratch_dsn):
    """The dump node's own database (the module's is the asking node's)."""
    from desktop import db_init
    from tests.conftest import PG, _recreate
    name = "sautium_test_slice_fresh_dump"
    assert _recreate(name, create=True)
    conn = psycopg2.connect(dbname=name, **PG)
    db_init.apply_migrations(conn)
    conn.commit()
    conn.close()
    yield f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{name}"
    _recreate(name, create=False)


class Source:
    """A node that answers slice requests from the rows of `conn`: a dump
    node of `version`, its own signed builds alone."""

    def __init__(self, conn, version: str):
        self.conn, self.version, self.key = conn, version, Ed25519PrivateKey.generate()
        self.peer_pubkey, self.base_url, self.session_deadline = pub(self.key), "https://198.51.100.30:21000", None
        self.asked: list = []

    @property
    def says(self) -> dict:
        return {"mb_dump": self.version}

    def mb_slice(self, names, min_version=None):
        self.asked.append((sorted(names), min_version))
        return json.loads(json.dumps(q.serve_slices(
            self.conn, names, self.key.sign, self.peer_pubkey, "", (certificate(self.peer_pubkey), None),
            self.peer_pubkey, **({"min_version": min_version} if min_version else {}))))


class Net:
    """The asking node, MusicBrainz and the dump node, days apart."""

    def __init__(self, conn, dsn, fake, dump):
        self.conn, self.dsn, self.fake, self.dump, self.sources = conn, dsn, fake, dump, [dump]
        self.published: list = []
        self.searched = False                   # the next runs' sources are of a new search
        with dump.conn.cursor() as cur:
            s = Slice(cur)
            self.credit = s.credit((s.artist(A, "Sade"), "Sade"))
        fake.artist(A, "Sade")

        async def find():
            return [(s, s.peer_pubkey, s.says) for s in self.sources], self.searched

        async def publish(**state):
            self.published.append(state)
        self.cycle = mb_slice_cycle.MbSliceCycle(
            dsn, connect=None, dead=DeadAddresses(), after_import=lambda: None,
            has_identity=lambda: True, sharing_enabled=lambda: True)
        self.cycle._sources, self.cycle._publish = SimpleNamespace(find=find, drop=lambda node: None), publish

    def sql(self, text, *params):
        with self.conn.cursor() as cur:
            cur.execute(text, params or None)
            return cur.fetchall() if cur.description else None

    def releases(self, *titles, dump: bool = True):
        """MusicBrainz knows these albums, and the dump node's next dump."""
        cr = credit(("Sade", A))
        for title in titles:
            group = self.fake.release_group(gid(f"group {title}"), title, cr, first_release_date="1984")
            self.fake.release(gid(f"release {title}"), title, group, cr,
                              [{"title": t, "length": s * 1000, "recording": gid(f"{title}/{t}")}
                               for t, s in SONGS[title]])
            if dump:
                with self.dump.conn.cursor() as cur:
                    mb_fakes.record(Slice(cur), self.credit, title, SONGS[title])

    def copy(self, title):
        with self.conn.cursor() as cur:
            Library(cur, "Sade").album(title, SONGS[title])

    def days(self, n):
        """`n` days pass at the asking node."""
        for table, column in (("mbws_answers", "answered_at"), ("mbws_artist_release_groups", "browsed_at"),
                              ("media_files", "content_at"), ("mb_slice_fetches", "fetched_at")):
            self.sql(f"UPDATE {table} SET {column} = {column} - make_interval(days => {int(n)})")

    def a_month(self):
        """A month passes, for the dumps answered from too."""
        self.days(31)
        for table in ("mb_slice_fetches", "slice_index", "mb_slice_blobs"):
            self.sql(f"UPDATE {table} SET dump_version = "
                     "to_char(to_date(left(dump_version, 8), 'YYYYMMDD') - 31, 'YYYYMMDD') || right(dump_version, 7)")

    def ask(self):
        """One run of the asking node's slice cycle."""
        return asyncio.run(self.cycle.run())

    def canon(self):
        from canon import content
        from discography import sync_artist_discography
        from uuid_utils import artist_uuid
        for _ in range(3):
            content.canonicalize_pending()
            content.distill_album_residue(dry_run=False)
            drain()
        for _ in range(3):
            sync_artist_discography(str(artist_uuid("Sade")), "Sade")
            drain()

    def albums(self) -> dict:
        """{title: (has a copy, its group's MBID)}"""
        return {t: (own, g) for t, own, g in self.sql(
            """SELECT al.title, EXISTS (SELECT 1 FROM album_variants v WHERE v.album_id = al.id),
                      al.musicbrainz_id::text FROM albums al""")}

    def outdated(self) -> dict:
        return q.outdated_names(self.conn, self.dump.version, 100)

    def held(self) -> tuple:
        """(the ledger's dump and author, the kept blob's hash) of his name."""
        return self.sql("""SELECT f.dump_version, btrim(f.source_pubkey), btrim(b.payload_sha256)
                             FROM mb_slice_fetches f LEFT JOIN mb_slice_blobs b USING (name_key)
                            WHERE f.name_key = 'sade'""")[0]


@pytest.fixture
def net(scratch_dsn, dump_dsn, monkeypatch):
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    fake = FakeMusicBrainz().install(monkeypatch)
    trust(monkeypatch)
    holder = psycopg2.connect(dump_dsn)
    holder.autocommit = True
    with holder.cursor() as cur:
        cur.execute("TRUNCATE mb_slice_blobs, " + ", ".join(q.SLICE_TABLES))
    with conn.cursor() as cur:
        cur.execute("TRUNCATE mb_slice_fetches, mb_slice_blobs, slice_index, slice_clashes, slice_penalties, "
                    "p2p_identities, listening_history, " + ", ".join(q.SLICE_TABLES) + " CASCADE")
        cur.execute("DELETE FROM user_settings WHERE key LIKE 'mb_slice.%' OR key = 'mb.search_sources'")
    dump = Source(holder, dump_version(60))
    monkeypatch.setattr(q, "local_dump_available", lambda c: dump.version)
    monkeypatch.setattr(q, "dump_version_file", lambda: dump.version)
    monkeypatch.setattr(q, "_builds", q.BuildBudget(q.BUILD_CONCURRENCY, 10_000))
    monkeypatch.setattr(mb_slice_cycle, "published_newest", lambda dsn, family: None)
    monkeypatch.setattr(mb_slice_cycle, "PACKET_GAP", 0)
    yield Net(conn, scratch_dsn, fake, dump)
    holder.close()
    conn.close()
    pool.closeall()
    engine.dispose()


def _settled(net) -> None:
    """Two months ago: he is owned, his slice came, his shelf was derived."""
    net.releases("First Album", "Second Album")
    net.copy("First Album")
    net.ask()
    net.canon()
    assert net.albums() == {"First Album": (True, gid("group First Album")),
                            "Second Album": (False, gid("group Second Album"))}
    net.days(58)


def test_an_album_made_after_his_slice_is_recognised_and_shown(net):
    _settled(net)
    net.releases("Third Album", "Fourth Album")
    net.copy("Third Album")                     # bought, and his list was read two months ago
    net.days(10)
    net.ask()                                   # no source serves a dump later than his answer
    asked = len(net.dump.asked)
    net.dump.version = dump_version(3)
    net.ask()
    net.canon()
    assert net.dump.asked[asked:] == [(["sade"], net.dump.version)]
    assert net.albums() == {t: (t in ("First Album", "Third Album"), gid(f"group {t}")) for t in SONGS}


def test_a_name_is_asked_once_a_list_whatever_number_of_dumps_comes(net):
    """MusicBrainz's list, read again a month later, names a new album: a dump
    cut after the list is asked for once, and no dump after that one, until a
    list names what is not here."""
    _settled(net)
    net.releases("Third Album")
    net.canon()                                 # the list, two months old, is read anew
    assert "Third Album" not in net.albums()
    assert net.outdated() == {}                 # the newest dump is older than the list
    net.days(12)
    asked = len(net.dump.asked)
    dumps = [dump_version(days_ago) for days_ago in (14, 10, 6, 2)]     # twice a week
    for net.dump.version in dumps:
        net.ask()
    assert net.dump.asked[asked:] == [(["sade"], dumps[1])]
    assert net.held()[0] == dumps[1]
    net.canon()
    assert net.albums()["Third Album"] == (False, gid("group Third Album"))


def test_an_album_no_dump_has_is_asked_for_once_a_list(net):
    """MusicBrainz lists what the dump does not bring: the name is closed for
    the dump that did not, and asked again after the next list alone."""
    _settled(net)
    net.releases("Third Album", dump=False)
    net.canon()
    net.days(12)
    asked = len(net.dump.asked)
    for days_ago in (10, 6, 2):
        net.dump.version = dump_version(days_ago)
        net.ask()
    assert len(net.dump.asked) == asked + 1


def test_an_artist_nobody_here_heard_or_owns_stays_closed(net):
    _settled(net)
    net.releases("Third Album")
    net.canon()
    net.days(12)
    net.dump.version = dump_version(2)
    assert set(net.outdated()) == {"sade"}
    tracks = [r[0] for r in net.sql("SELECT track_id::text FROM media_files LIMIT 1")]
    net.sql("DELETE FROM media_files")
    assert net.outdated() == {}
    # an imported history's listen is told to no other node (LOCAL_ONLY_SQL)
    heard = ("INSERT INTO listening_history (track_id, started_at, completed, skipped, source) "
             "VALUES (%s::uuid, now(), TRUE, FALSE, %s)")
    net.sql(heard, tracks[0], "lastfm")
    assert net.outdated() == {}
    net.sql(heard, tracks[0], "sautium")
    assert set(net.outdated()) == {"sade"}


def test_a_copy_of_an_artist_without_an_mbid_asks_when_it_comes_and_then_once_a_month(net):
    _settled(net)
    net.sql("DELETE FROM artist_mbids")
    net.sql("UPDATE albums SET musicbrainz_id = NULL, mb_match_confidence = NULL")
    net.dump.version = dump_version(2)
    assert set(net.outdated()) == {"sade"}      # answered two months ago
    net.sql("UPDATE mb_slice_fetches SET fetched_at = now(), dump_version = %s", dump_version(6))
    assert net.outdated() == {}
    net.sql("UPDATE media_files SET content_at = now() - interval '4 days'")
    assert set(net.outdated()) == {"sade"}


# --------------------------------------------------------------------------
# Whom it asks
# --------------------------------------------------------------------------

class Says(Source):
    """A source that says what it says, and answers as told."""

    def __init__(self, net, says: dict, answer=None):
        super().__init__(net.dump.conn, net.dump.version)
        self._says, self._answer = says, answer

    @property
    def says(self) -> dict:
        return self._says

    def mb_slice(self, names, min_version=None):
        if self._answer is None:
            return super().mb_slice(names, min_version)
        self.asked.append((sorted(names), min_version))
        return self._answer(names)


def _outrun(net) -> None:
    """His list names an album his held answer has not; a later dump does."""
    _settled(net)
    net.releases("Third Album")
    net.canon()
    net.days(12)
    net.dump.version = dump_version(2)
    net.dump.asked.clear()


def test_a_replica_that_holds_a_later_dump_is_asked_before_the_dump_node_and_no_other(net):
    _outrun(net)
    nothing = {"v": q.PROTOCOL_VERSION, "slices": {}}
    behind = Says(net, {"mb_slices": 9, "mb_slices_version": dump_version(20)}, None)
    older_release = Says(net, {"mb_slices": 9}, None)
    ahead = Says(net, {"mb_slices": 9, "mb_slices_version": (later := dump_version(5))},
                 lambda names: {**nothing, "missing": names})
    net.sources = [net.dump, behind, older_release, ahead]
    net.ask()
    assert (behind.asked, older_release.asked) == ([], [])
    assert ahead.asked == net.dump.asked == [(["sade"], later)]


@pytest.mark.parametrize("version", ["29991231-000000", 20261225, {"a": 1}, "", ["x"], "soon"])
def test_what_a_source_says_that_is_no_published_version_is_not_believed(net, version):
    _outrun(net)
    net.sources = [Says(net, {"mb_dump": version, "mb_slices": 1}, None)]
    net.ask()
    assert net.sources[0].asked == []


def test_no_request_mixes_two_needs_nor_an_outdated_name_with_the_pending():
    needs = {"b": "20261201-000000", "c": "20261205-000000", "d": "20261201-000000"}
    assert mb_slice_cycle._requests(["a", "b", "c", "d", "e"], needs) == [
        (None, ["a", "e"]), ("20261201-000000", ["b", "d"]), ("20261205-000000", ["c"])]
    many = [f"n{i}" for i in range(60)]
    assert [len(b) for _need, b in mb_slice_cycle._requests(many, {})] == [25, 25, 10]


def test_an_outdated_name_no_source_answers_is_not_said_to_wait_for_its_albums(net):
    _outrun(net)
    net.sources = [Says(net, {"mb_dump": dump_version(2)},
                        lambda names: {"v": q.PROTOCOL_VERSION, "slices": {}, "missing": names})]
    net.ask()
    assert (net.published[-1]["pending"], net.published[-1]["unserved"]) == (0, 0)
    assert set(net.outdated()) == {"sade"}      # and is asked for again


# --------------------------------------------------------------------------
# What an answer may not do
# --------------------------------------------------------------------------

def test_an_older_peer_s_same_answer_again_is_no_answer(net):
    """A release that does not know `min_version` serves what it keeps."""
    _outrun(net)
    held = net.held()
    old = Says(net, {"mb_dump": dump_version(2)})
    old.mb_slice = lambda names, min_version=None: Source.mb_slice(old, names)
    net.dump.version = dump_version(20)         # what it really builds from
    net.sources = [old]
    net.ask()
    assert net.held() == held
    assert "third album" not in [r[0] for r in net.sql("SELECT lower(name) FROM mb_release_group")]


class Rewritten(Says):
    """A later dump's source whose rows are the dump node's with `change`."""

    def __init__(self, net, *change):
        super().__init__(net, {"mb_dump": dump_version(2)})
        self._change = change

    def mb_slice(self, names, min_version=None):
        with self.conn.cursor() as cur:
            cur.execute("BEGIN")
            cur.execute("DELETE FROM mb_slice_blobs")
            for change in self._change:
                change(cur) if callable(change) else cur.execute(change)
            try:
                return super().mb_slice(names, min_version)
            finally:
                cur.execute("ROLLBACK")


_SOMEONE = "UPDATE mb_artist SET name = 'Someone Else', sort_name = 'Someone Else'"


def _without(net, *titles):
    """The dump node's rows, some of his groups left out."""
    with net.dump.conn.cursor() as cur:
        cur.execute("DELETE FROM mb_release_group WHERE gid = ANY(%s::uuid[])", ([gid(f"group {t}") for t in titles],))


def test_an_answer_that_matches_nobody_replaces_nothing_and_the_next_source_is_asked(net, caplog):
    _outrun(net)
    held, honest = net.held(), net.dump
    with net.dump.conn.cursor() as cur:
        cur.execute(_SOMEONE)
    net.ask()
    assert net.held()[1:] == held[1:] and net.held()[0] == honest.version
    assert "matches nobody" in caplog.text
    assert net.outdated() == {}                 # closed for that dump
    # the same run goes on to a source that has him
    net.sql("UPDATE mb_slice_fetches SET dump_version = %s", held[0])
    liar = Says(net, {"mb_slices": 1, "mb_slices_version": dump_version(2)}, None)

    def honest_again(names, min_version=None):
        with honest.conn.cursor() as cur:
            cur.execute("UPDATE mb_artist SET name = 'Sade', sort_name = 'Sade'")
            cur.execute("TRUNCATE mb_slice_blobs")
        return Source.mb_slice(honest, names, min_version)
    honest.mb_slice = honest_again
    net.sources = [honest, liar]
    net.ask()
    assert len(liar.asked) == 1
    assert net.held()[1] == honest.peer_pubkey and net.held()[2] != held[2]


def test_an_answer_without_a_group_an_album_here_is_bound_to_replaces_nothing(net, caplog):
    _outrun(net)
    held = net.held()
    _without(net, "First Album")
    net.sql("UPDATE mbws_answers SET answered_at = now() - interval '90 days'")
    net.ask()
    assert net.held() == held                   # not closed: MusicBrainz is asked first
    assert "lacks 1 of the 3 artists and groups held: MusicBrainz is asked" in caplog.text
    assert net.sql("SELECT count(*) FROM mb_release_group WHERE gid = %s", gid("group Third Album")) == [(0,)]
    # what would tell a merge is asked at once: his list, not each group
    assert net.sql("SELECT kind::text, mbid::text FROM mbws_queue WHERE kind IN "
                   "('artist_release_groups', 'release_group')") == [("artist_release_groups", A)]
    drain()                                     # his list has it: the next dump's hole is one
    net.days(3)
    net.dump.version = dump_version(1)
    net.ask()
    assert net.held() == (net.dump.version, *held[1:]) and net.outdated() == {}


def test_an_answer_without_a_group_musicbrainz_merged_takes_the_held_one_s_place(net):
    """Its own answers tell a merge from a hole: his list, read since, names
    the group no more — or the group's MBID leads elsewhere."""
    _settled(net)
    net.releases("Third Album")
    net.fake.credited[A].remove(gid("group Second Album"))
    net.fake.merge("release_group", gid("group Second Album"), gid("group First Album"))
    held = net.held()
    # his shelf does not follow before the list is read; the binding is still here
    net.sql("UPDATE mbws_answers SET answered_at = now() - interval '40 days' "
            "WHERE kind = 'artist_release_groups'")
    import mb_answers
    mb_answers.enqueue([("artist_release_groups", A)], mb_answers.PRIORITY_OWNED)
    drain()
    assert net.albums()["Second Album"] == (False, gid("group Second Album"))
    net.days(12)
    net.dump.version = dump_version(2)
    _without(net, "Second Album")
    net.ask()
    assert net.held()[2] != held[2] and net.held()[0] == net.dump.version


@pytest.mark.parametrize("groups, gone, kept", [(4, 1, False), (4, 2, True), (60, 3, False), (60, 4, True)])
def test_a_small_part_of_the_groups_may_go_and_no_more(net, groups, gone, kept, caplog):
    """Groups nothing here is bound to (his singles): one of a few, or one in
    twenty."""
    with net.dump.conn.cursor() as cur:
        s = Slice(cur)
        for n in range(groups - 2):
            mb_fakes.record(s, net.credit, f"Single {n}", [(f"single {n}", 180)], primary="Single")
            net.fake.release_group(gid(f"group Single {n}"), f"Single {n}", credit(("Sade", A)), primary="Single")
    _outrun(net)
    held = net.held()
    _without(net, *(f"Single {n}" for n in range(gone)))
    net.ask()
    assert (net.held()[2] == held[2]) is kept, caplog.text


def test_an_answer_that_leaves_out_what_musicbrainz_lists_goes_on_to_the_next_source(net):
    _outrun(net)
    third = gid("group Third Album")
    partial = Rewritten(net, f"DELETE FROM mb_release_group WHERE gid = '{third}'")
    # the replicas first, then the dump nodes in the order found
    net.sources = [partial, net.dump]
    net.ask()
    assert (len(partial.asked), len(net.dump.asked)) == (1, 1)
    assert net.sql("SELECT count(*) FROM mb_release_group WHERE gid = %s", third) == [(1,)]


def _known(net, kind, *mbids) -> None:
    """MusicBrainz was asked about these today."""
    import mb_answers
    mb_answers.enqueue([(kind, m) for m in mbids], mb_answers.PRIORITY_OWNED)
    drain()


_TRACKS = "SELECT count(*) FROM mb_release_group g JOIN mb_release r ON r.release_group = g.id " \
          "JOIN mb_medium m ON m.release = r.id JOIN mb_track t ON t.medium = m.id WHERE g.gid = %s"


def test_a_new_album_named_without_its_tracks_is_asked_of_the_next_source_and_again_next_month(net):
    _outrun(net)
    third = gid("group Third Album")
    bare = Rewritten(net, f"DELETE FROM mb_track WHERE medium IN (SELECT m.id FROM mb_medium m JOIN mb_release r "
                          f"ON r.id = m.release JOIN mb_release_group g ON g.id = r.release_group WHERE g.gid = '{third}')")
    net.sources = [bare]
    net.ask()
    assert net.sql("SELECT count(*) FROM mb_release_group WHERE gid = %s", third) == [(1,)]
    net.a_month()
    net.canon()                                 # his list is read anew
    net.days(5)
    net.sources = [bare, net.dump]
    net.ask()
    assert net.sql(_TRACKS, third) == [(5,)]
    assert len(bare.asked) == 2


@pytest.mark.parametrize("change, why", [
    (["DELETE FROM mb_track", "DELETE FROM mb_medium", "DELETE FROM mb_release", "DELETE FROM mb_recording"],
     "lacks 2 of the 3 artists and groups held"),
    (["DELETE FROM mb_track WHERE position > 2"], "lacks 6 of the 10 recordings held"),
    # as many tracks, and none of them his
    (["UPDATE mb_recording SET id = id + 700000, gid = gen_random_uuid()",
      "UPDATE mb_track SET id = id + 700000, gid = gen_random_uuid(), recording = recording + 700000"],
     "lacks 10 of the 10 recordings held")])
def test_an_answer_that_leaves_out_the_tracks_held_replaces_nothing(net, change, why, caplog):
    _outrun(net)
    _known(net, "release", gid("release First Album"), gid("release Second Album"))
    held = net.held()
    net.sources = [thin := Rewritten(net, *change), net.dump]
    net.ask()
    assert why in caplog.text
    assert (len(thin.asked), len(net.dump.asked)) == (1, 1)     # and the next source is asked
    assert net.held()[1:] == (net.dump.peer_pubkey, net.held()[2]) and net.held()[2] != held[2]


@pytest.mark.parametrize("version", ["20251399-000000", "20260230-000000", "20260201-250000"])
def test_an_answer_of_a_day_no_calendar_has_is_none_and_stops_no_run(net, version):
    net.releases("First Album")
    net.copy("First Album")
    honest = net.dump.version
    net.dump.version = version
    net.sources = [Says(net, {"mb_dump": dump_version(60)})]
    net.ask()
    assert net.sql("SELECT count(*) FROM mb_slice_fetches") == [(0,)]
    # nor does one an earlier release took
    net.sql("INSERT INTO mb_slice_fetches (name_key, dump_version, matched_ids) VALUES ('sade', %s, 1)", version)
    net.days(40)
    net.dump.version, net.sources = honest, [net.dump]
    net.outdated()
    net.sql("DELETE FROM mb_slice_fetches")
    net.ask()
    assert net.held()[0] == honest


def test_a_name_whose_answer_fails_is_asked_of_the_next_source_whatever_the_others_got(net):
    """One name's answer verifies, another's does not: that one is missing."""
    net.releases("First Album")
    net.copy("First Album")
    with net.conn.cursor() as cur:
        Library(cur, "Other").album("Alone", [("one", 200)])
    with net.dump.conn.cursor() as cur:
        s = Slice(cur)
        mb_fakes.record(s, s.credit((s.artist(gid("other"), "Other"), "Other")), "Alone", [("one", 200)])
    broken = Says(net, {"mb_dump": net.dump.version})

    def one_unsigned(names, min_version=None):
        answer = Source.mb_slice(broken, names, min_version)
        answer["slices"]["sade"]["sig"] = "00" * 64
        return answer
    broken.mb_slice = one_unsigned
    net.sources = [broken, net.dump]
    net.ask()
    assert net.dump.asked == [(["sade"], None)]
    assert net.sql("SELECT name_key, btrim(source_pubkey) FROM mb_slice_fetches ORDER BY 1") == [
        ("other", broken.peer_pubkey), ("sade", net.dump.peer_pubkey)]


def test_a_refused_answer_moves_nothing_the_next_one_is_judged_by(net):
    """MusicBrainz merged six of his singles, and his list, read since the
    held answer, says so: the honest answer without them takes its place,
    whoever answered nobody before it."""
    with net.dump.conn.cursor() as cur:
        s = Slice(cur)
        for n in range(6):
            mb_fakes.record(s, net.credit, f"Single {n}", [(f"single {n}", 180)], primary="Single")
    _outrun(net)
    held = net.held()
    _without(net, *(f"Single {n}" for n in range(6)))
    net.sources = [Rewritten(net, _SOMEONE), net.dump]
    net.ask()
    assert [len(s.asked) for s in net.sources] == [1, 1]
    assert net.held()[2] != held[2]


def test_an_answer_older_than_the_held_one_never_takes_its_place(net):
    """A person's click names no dump: a node behind the last one answers it."""
    _outrun(net)
    net.ask()
    held = net.held()
    net.dump.version = dump_version(70)
    client = MBSliceClient(Rewritten(net), db_dsn=net.dsn, for_person=True)
    assert client.run(["sade"])["missing"] == ["sade"]
    client.close()
    assert net.held() == held


def test_a_person_s_click_does_not_wait_a_dump_s_load_out(net):
    _settled(net)
    loader = psycopg2.connect(net.dsn)
    loader.autocommit = True
    loader.cursor().execute("SELECT pg_advisory_lock(%s)", (q.MB_LOAD_LOCK_KEY,))
    answers: list = []

    def click():
        client = MBSliceClient(net.dump, db_dsn=net.dsn, for_person=True)
        answers.append(client.run(["sade"]))
        client.close()
    thread = threading.Thread(target=click, daemon=True)
    thread.start()
    thread.join(20)
    try:
        assert "error" in answers[0]
    finally:
        loader.close()
        thread.join()


# A row of the answer under an MBID the held one has not: one of the two is
# false, and MusicBrainz says which.
_FALSE_TRACK = gid("no recording of MusicBrainz's")


def _renamed(old, new) -> str:
    return f"UPDATE mb_recording SET gid = '{new}' WHERE gid = '{old}'"


def test_an_answer_that_clashes_with_the_rows_held_takes_no_place_until_musicbrainz_answers(net):
    _outrun(net)
    held = net.held()
    amber = gid("First Album/First Album amber")
    clashing = Rewritten(net, _renamed(amber, _FALSE_TRACK))
    net.sources = [clashing]
    net.sql("DELETE FROM mbws_answers WHERE kind = 'recording'")
    net.ask()
    assert net.held() == held                   # not closed: his question is with MusicBrainz
    assert net.sql("SELECT void FROM mb_slice_fetches") == [(False,)]
    drain()
    net.ask()                                   # it knows the held one, not the other
    assert net.held() == (clashing.version, *held[1:])
    assert (len(clashing.asked), net.outdated()) == (2, {})
    # nor does what comes after a clash find the name without its answer
    net.sql("UPDATE mb_slice_fetches SET dump_version = %s", held[0])
    net.sources = [Rewritten(net, _SOMEONE)]
    net.ask()
    assert net.held()[1:] == held[1:]


def test_an_answer_musicbrainz_says_is_right_in_a_clash_takes_the_held_one_s_place(net):
    net.releases("First Album", "Second Album")
    net.copy("First Album")
    amber = gid("First Album/First Album amber")
    net.sources = [Rewritten(net, _renamed(amber, _FALSE_TRACK))]
    net.sources[0]._says = net.dump.says
    net.ask()
    net.canon()
    net.days(58)
    net.releases("Third Album")
    net.canon()
    net.days(12)
    net.dump.version, net.sources = dump_version(2), [net.dump]
    false = net.held()
    net.sql("DELETE FROM mbws_answers WHERE kind = 'recording'")
    net.ask()
    assert net.held() == false
    drain()
    net.ask()
    assert net.held()[1] == net.dump.peer_pubkey
    assert net.sql("SELECT count(*) FROM user_settings WHERE key = %s", slice_rebuild.PENDING_KEY) == [(1,)]
    slice_rebuild.rebuild(net.conn)
    assert net.sql("SELECT gid::text FROM mb_recording WHERE gid IN (%s, %s)", amber, _FALSE_TRACK) == [(amber,)]
    assert net.sql(_TRACKS, gid("group Third Album")) == [(5,)]


def test_a_false_first_answer_gives_way_once_musicbrainz_is_asked(net):
    """An artist without an MBID, his first answer invented: the honest one
    lacks its artist and groups, and MusicBrainz knows neither."""
    net.releases("First Album")
    net.copy("First Album")
    invented = Rewritten(net,
        f"UPDATE mb_artist SET gid = '{gid('nobody')}', id = 900001",
        "UPDATE mb_artist_credit_name SET artist = 900001",
        "UPDATE mb_release_group SET gid = gen_random_uuid(), id = id + 900000",
        "UPDATE mb_release SET gid = gen_random_uuid(), id = id + 900000, release_group = release_group + 900000",
        "INSERT INTO mb_release_group (id, gid, name, artist_credit, type) SELECT 910000 + n, gen_random_uuid(), "
        "'f' || n, (SELECT id FROM mb_artist_credit LIMIT 1), 1 FROM generate_series(1, 4) n",
        "DELETE FROM mb_track", "DELETE FROM mb_medium", "DELETE FROM mb_recording")
    invented._says = net.dump.says
    net.sources = [invented]
    net.ask()
    net.canon()
    _a_month_on(net)
    assert net.held()[1] == net.dump.peer_pubkey
    # what the false one left in the tables goes with the next rebuild
    slice_rebuild.rebuild(net.conn)
    net.canon()
    assert net.albums()["First Album"] == (True, gid("group First Album"))


def _a_month_on(net) -> None:
    """His list is read anew, the dump node has a later dump, and the cycle
    runs twice, MusicBrainz's answers between."""
    net.a_month()
    net.canon()
    net.days(5)
    net.dump.version, net.sources = dump_version(1), [net.dump]
    net.ask()
    drain()
    net.ask()


def test_the_merge_of_the_group_with_most_of_the_tracks_keeps_no_answer_out(net):
    net.releases("First Album")
    net.copy("First Album")
    net.ask()
    net.canon()
    net.days(58)
    first, target = gid("group First Album"), gid("group First Album, the older entry")
    group = net.fake.release_group(target, "First Album", credit(("Sade", A)), first_release_date="1984")
    net.fake.merge("release_group", first, target)
    net.fake.credited[A].remove(first)
    net.fake.entities["release"][gid("release First Album")]["release-group"] = group
    with net.dump.conn.cursor() as cur:
        cur.execute("UPDATE mb_release_group SET gid = %s, id = id + 700000", (target,))
        cur.execute("UPDATE mb_release SET release_group = release_group + 700000")
    net.releases("Third Album")
    _a_month_on(net)
    assert net.held()[1] == net.dump.peer_pubkey and net.held()[0] == net.dump.version
    assert net.sql(_TRACKS, gid("group Third Album")) == [(5,)]


_OTHER = gid("the other")


def _namesake(cur, name="Sade") -> None:
    s = Slice(cur)
    c = s.credit((s.artist(_OTHER, name), name))
    for n in range(3):
        mb_fakes.record(s, c, f"His {n}", [(f"his {n} {i}", 100 + i) for i in range(3)])


@pytest.mark.parametrize("honest, here", [(True, False), (False, False), (False, True)])
def test_another_artist_who_does_not_bear_the_name_keeps_no_answer_out(net, honest, here):
    """MusicBrainz renamed a namesake since the held answer — or his first
    answer gave him another real artist under his name, one this library may
    hold under his own."""
    for n in range(3):
        cr = credit(("Another Artist", _OTHER))
        net.fake.release_group(gid(f"group His {n}"), f"His {n}", cr)
    net.releases("First Album", "Second Album")
    net.copy("First Album")
    first = Rewritten(net)
    first._says = net.dump.says

    def answer(names, min_version=None):
        with net.dump.conn.cursor() as cur:
            cur.execute("BEGIN")
            _namesake(cur)
            try:
                return Source.mb_slice(first, names, min_version)
            finally:
                cur.execute("ROLLBACK")
    first.mb_slice = answer
    net.sources = [first]
    net.fake.artist(_OTHER, "Sade" if honest else "Another Artist")
    net.ask()
    net.canon()
    net.fake.artist(_OTHER, "Another Artist")
    if here:
        net.sql("INSERT INTO artists (id, name) VALUES (%s, 'Another Artist')", _OTHER)
        net.sql("INSERT INTO artist_mbids (mbid, artist_id, confidence, name) "
                "VALUES (%s, %s, 'user', 'Another Artist')", _OTHER, _OTHER)
    net.days(58)
    held = net.held()
    net.releases("Third Album")
    _a_month_on(net)
    assert net.held()[2] != held[2] and net.held()[1] == net.dump.peer_pubkey


def test_an_answer_of_four_false_rows_keeps_no_other_out(net):
    """More clashes than are asked about: the first few tell of the rest."""
    net.releases("First Album", "Second Album")
    net.copy("First Album")
    net.sources = [Rewritten(net, "UPDATE mb_recording SET gid = gen_random_uuid() "
                                  "WHERE id IN (SELECT id FROM mb_recording ORDER BY id LIMIT 4)")]
    net.sources[0]._says = net.dump.says
    net.ask()
    net.canon()
    net.days(58)
    net.releases("Third Album")
    net.sql("DELETE FROM slice_clash_wins")
    _a_month_on(net)
    assert net.held()[1] == net.dump.peer_pubkey
    slice_rebuild.rebuild(net.conn)
    assert [net.sql(_TRACKS, gid(f"group {t}")) for t in ("First Album", "Third Album")] == [[(5,)], [(5,)]]


@pytest.mark.parametrize("spent, replicas", [(0, 4), (3, 1)])
def test_an_author_s_wins_of_a_day_never_cost_a_name_its_answer(net, spent, replicas):
    """Several replicas pass on the one right answer in one run, or its author
    has no win left today: the held one keeps its place or gives it up once."""
    net.releases("First Album", "Second Album")
    net.copy("First Album")
    amber = gid("First Album/First Album amber")
    net.sources = [Rewritten(net, _renamed(amber, _FALSE_TRACK))]
    net.sources[0]._says = net.dump.says
    net.ask()
    net.canon()
    net.days(58)
    net.releases("Third Album")
    net.canon()
    net.days(12)
    false = net.held()
    net.sql("DELETE FROM slice_clash_wins")
    if spent:
        net.sql("INSERT INTO slice_clash_wins VALUES (current_date, %s, %s)", net.dump.peer_pubkey, spent)
    net.dump.version = dump_version(2)
    net.sources = [SimpleNamespace(peer_pubkey=f"{n:02x}" * 32, base_url=f"https://198.51.100.{50 + n}:21000",
                                   session_deadline=None, mb_slice=net.dump.mb_slice,
                                   says={"mb_slices": 5, "mb_slices_version": net.dump.version})
                   for n in range(1, replicas + 1)]
    for _ in range(3):
        net.ask()
        drain()
    if spent:
        assert net.held() == false
        assert net.sql("SELECT void, matched_ids FROM mb_slice_fetches") == [(False, 1)]
        assert set(net.outdated()) == {"sade"}  # tomorrow's
        return
    assert net.held()[1] == net.dump.peer_pubkey
    assert net.sql("SELECT wins FROM slice_clash_wins") == [(1,)]
    net.sql("UPDATE artists SET last_album_sync = now()")
    slice_rebuild.rebuild(net.conn)
    assert net.sql(_TRACKS, gid("group Third Album")) == [(5,)]
    assert net.sql("SELECT last_album_sync FROM artists WHERE name = 'Sade'") == [(None,)]
    net.canon()
    assert net.albums()["Third Album"] == (False, gid("group Third Album"))


def _on_other_recordings(cur) -> None:
    """The tracks of his albums on real recordings of somebody else."""
    s = Slice(cur)
    c = s.credit((s.artist(_OTHER, "Another Artist"), "Another Artist"))
    cur.execute("SELECT id, name, length FROM mb_recording ORDER BY id")
    for n, (rid, name, length) in enumerate(cur.fetchall()):
        cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) VALUES (%s, %s, %s, %s, %s)",
                    (870000 + n, gid(f"foreign {n}"), name, c, length))
        cur.execute("UPDATE mb_track SET recording = %s WHERE recording = %s", (870000 + n, rid))
        cur.execute("DELETE FROM mb_recording WHERE id = %s", (rid,))


def _another_s_release(cur) -> None:
    """In the group of his second album a real release of somebody else."""
    cur.execute("SELECT id, release_group, artist_credit FROM mb_release WHERE gid = %s", (gid("release Second Album"),))
    release, group, c = cur.fetchone()
    cur.execute("DELETE FROM mb_track WHERE medium IN (SELECT id FROM mb_medium WHERE release = %s) RETURNING recording",
                (release,))
    cur.execute("DELETE FROM mb_recording WHERE id = ANY(%s)", ([r[0] for r in cur.fetchall()],))
    cur.execute("DELETE FROM mb_medium WHERE release = %s", (release,))
    cur.execute("DELETE FROM mb_release WHERE id = %s", (release,))
    Slice(cur).release(gid("release alien"), "Second Album", group, c,
                       [(f"foreign {n}", 200000, gid(f"foreign {n}")) for n in range(10)])


def _another_s_release_under_his_name(cur) -> None:
    """The same, that somebody named as he is."""
    _another_s_release(cur)
    other = Slice(cur).artist(_OTHER, "Sade")
    cur.execute("INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name) "
                "SELECT artist_credit, 5, %s, 'Sade' FROM mb_release WHERE gid = %s", (other, gid("release alien")))


@pytest.mark.parametrize("honest, false", [(True, None), (False, _on_other_recordings), (False, _another_s_release),
                                           (False, _another_s_release_under_his_name)])
def test_recordings_the_tracks_are_not_on_any_more_keep_no_answer_out(net, honest, false):
    """MusicBrainz knows them, and that says nothing of these albums: its
    editors put the tracks on other recordings of his — or his first answer
    had put them on somebody else's, or had somebody else's release for his."""
    net.releases("First Album", "Second Album")
    net.copy("First Album")
    net.fake.artist(_OTHER, "Another Artist")
    for n in range(10):
        net.fake.recording(gid(f"foreign {n}"), f"foreign {n}", 200000, credit(("Another Artist", _OTHER)))
    alien = credit(("Another Artist", _OTHER))
    net.fake.release(gid("release alien"), "Alien", net.fake.release_group(gid("group alien"), "Alien", alien), alien,
                     [{"title": f"foreign {n}", "length": 200000, "recording": gid(f"foreign {n}")} for n in range(10)])
    first = Rewritten(net, *([] if honest else [false]))
    first._says = net.dump.says
    net.sources = [first]
    net.ask()
    net.canon()
    net.days(58)
    held = net.held()
    if honest:
        for title in ("First Album", "Second Album"):
            net.fake.release(gid(f"release {title}"), title, gid(f"group {title}"), credit(("Sade", A)),
                             [{"title": t, "length": s * 1000, "recording": gid(f"again {title}/{t}")}
                              for t, s in SONGS[title]])
        with net.dump.conn.cursor() as cur:
            for title in ("First Album", "Second Album"):
                for t, _s in SONGS[title]:
                    cur.execute("UPDATE mb_recording SET id = id + 700000, gid = %s WHERE gid = %s RETURNING id",
                                (gid(f"again {title}/{t}"), gid(f"{title}/{t}")))
                    new = cur.fetchone()[0]
                    cur.execute("UPDATE mb_track SET recording = %s WHERE recording = %s", (new, new - 700000))
    net.releases("Third Album")
    _a_month_on(net)
    assert net.held()[1] == net.dump.peer_pubkey and net.held()[2] != held[2]
    assert net.sql(_TRACKS, gid("group Third Album")) == [(5,)]


@pytest.mark.parametrize("known", [False, True])
def test_recordings_left_out_of_a_group_musicbrainz_merged_since_are_missed_too(net, known):
    """Its release is another group's now, and still his — also where his list
    was read before the merge and names the old one."""
    net.releases("First Album")
    net.copy("First Album")
    net.ask()
    net.canon()
    net.days(58)
    net.releases("Third Album")
    if known:
        net.canon()
    group, into = gid("group First Album"), gid("an older entry")
    net.fake.release_group(into, "First Album", credit(("Sade", A)), first_release_date="1984")
    net.fake.merge("release_group", group, into)
    net.fake.credited[A].remove(group)
    net.fake.entities["release"][gid("release First Album")]["release-group"] = net.fake.entities["release_group"][into]
    if not known:
        net.canon()
    net.days(12)
    net.sql("DELETE FROM mbws_answers WHERE kind = 'release'")
    held = net.held()
    net.dump.version = dump_version(2)
    liar = Rewritten(net, _on_other_recordings, "DELETE FROM mb_track t USING mb_medium m, mb_release r "
                     "WHERE m.id = t.medium AND r.id = m.release AND r.name = 'Third Album'")
    net.sources = [liar]
    for _ in range(3):
        net.ask()
        drain()
    assert liar.asked and net.held()[1:] == held[1:]
    assert net.outdated() == {}                 # nothing waits: MusicBrainz still has them


def test_two_authors_who_name_an_album_without_its_tracks_do_not_keep_it_from_a_third(net):
    _outrun(net)
    third = gid("group Third Album")
    bare = f"DELETE FROM mb_track WHERE medium IN (SELECT m.id FROM mb_medium m JOIN mb_release r " \
           f"ON r.id = m.release JOIN mb_release_group g ON g.id = r.release_group WHERE g.gid = '{third}')"
    net.sources = [Rewritten(net, bare), Rewritten(net, bare), net.dump]
    net.ask()
    assert len(net.dump.asked) == 1
    assert net.sql(_TRACKS, third) == [(5,)]


def test_an_answer_right_in_some_clashes_takes_no_place_with_a_false_row_among_them(net):
    """Rows MusicBrainz knows nothing of are held here (whoever brought them),
    and beside them another artist's true one: that an answer is right three
    times does not give it the fourth."""
    _outrun(net)
    with net.conn.cursor() as cur:
        Library(cur, "Other").album("Alone", [("one", 200)])
    with net.dump.conn.cursor() as cur:
        s = Slice(cur)
        mb_fakes.record(s, s.credit((s.artist(_OTHER, "Other"), "Other")), "Alone", [("one", 200)])
        cur.execute("SELECT id FROM mb_recording WHERE gid = %s", (gid("Alone/one"),))
        his = cur.fetchone()[0]
    net.fake.recording(gid("Alone/one"), "one", 200000, credit(("Other", _OTHER)))
    net.sources = [Says(net, {"mb_dump": dump_version(2)})]
    net.sql("UPDATE artists SET name = 'not asked' WHERE name = 'Sade'")
    net.ask()
    net.sql("UPDATE artists SET name = 'Sade' WHERE name = 'not asked'")
    assert net.sql("SELECT matched_ids FROM mb_slice_fetches WHERE name_key = 'other'") == [(1,)]
    for n in range(3):
        net.sql("INSERT INTO mb_recording (id, gid, name, artist_credit, length) "
                "VALUES (%s, gen_random_uuid(), 'x', 1, 1000)", 880001 + n)
        net.fake.recording(gid(f"real {n}"), f"real {n}", 100000, credit(("Sade", A)))
    held = net.held()

    def four(cur):
        cur.execute("SELECT m.id, (SELECT artist_credit FROM mb_track t WHERE t.medium = m.id LIMIT 1) FROM mb_medium m "
                    "WHERE m.release = (SELECT id FROM mb_release WHERE gid = %s)", (gid("release First Album"),))
        medium, c = cur.fetchone()
        for n in range(3):
            cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) VALUES (%s, %s, 'r', %s, 100000)",
                        (880001 + n, gid(f"real {n}"), c))
        cur.execute("UPDATE mb_recording SET gid = 'ffffffff-ffff-4fff-8fff-ffffffffffff' WHERE id = %s", (his,))
        for n, recording in enumerate([880001, 880002, 880003, his]):
            cur.execute("INSERT INTO mb_track (id, gid, recording, medium, position, number, name, artist_credit, length) "
                        "VALUES (%s, gen_random_uuid(), %s, %s, %s, 'x', 'x', %s, 100000)",
                        (890001 + n, recording, medium, 50 + n, c))
    net.sources = [Rewritten(net, four)]
    net.sql("DELETE FROM slice_clash_wins")
    for _ in range(4):
        net.ask()
        drain()
    assert net.held()[1:] == held[1:]
    assert net.sql("SELECT count(*) FROM user_settings WHERE key = %s", slice_rebuild.PENDING_KEY) == [(0,)]


def test_what_an_answer_won_is_its_own_before_the_rebuild_lands_it(net):
    """Between a won clash and the rebuild its new albums are not among the
    rows here: an answer without them lacks them all the same."""
    net.releases("First Album", "Second Album")
    net.copy("First Album")
    amber = gid("First Album/First Album amber")
    net.sources = [Rewritten(net, _renamed(amber, _FALSE_TRACK))]
    net.sources[0]._says = net.dump.says
    net.ask()
    net.canon()
    net.days(58)
    net.releases("Third Album", "Fourth Album")
    net.canon()
    net.days(12)
    net.sql("DELETE FROM slice_clash_wins")
    _known(net, "recording", amber, _FALSE_TRACK)
    net.dump.version = dump_version(2)
    without = Rewritten(net, "DELETE FROM mb_release_group WHERE name IN ('Third Album', 'Fourth Album')",
                        f"DELETE FROM mb_track WHERE recording = (SELECT id FROM mb_recording WHERE gid = '{amber}')")
    net.sources = [net.dump, without]
    net.ask()
    assert net.held()[1] == net.dump.peer_pubkey
    assert without.asked == []                  # what is listed is in the answer that won
    net.sql("UPDATE mb_slice_fetches SET dump_version = %s", dump_version(30))
    net.sql("UPDATE slice_index SET dump_version = %s", dump_version(30))
    net.sources = [without]
    net.ask()
    assert len(without.asked) == 1
    assert net.held()[1] == net.dump.peer_pubkey
    slice_rebuild.rebuild(net.conn)
    assert [net.sql(_TRACKS, gid(f"group {t}")) for t in SONGS] == [[(5,)]] * 4


def _list_older_than_the_held_dump(net) -> None:
    """His list was read 25 days ago, the held dump was cut 20 days ago, and a
    copy no group names came since."""
    net.sql("UPDATE mbws_answers SET answered_at = now() - interval '25 days'")
    net.sql("UPDATE mbws_artist_release_groups SET browsed_at = now() - interval '25 days'")
    for table in ("mb_slice_fetches", "slice_index", "mb_slice_blobs"):
        net.sql(f"UPDATE {table} SET dump_version = %s", dump_version(20))
    net.sql("UPDATE media_files SET content_at = now() - interval '3 days'")
    net.dump.version = dump_version(1)


def test_a_group_newer_than_a_list_too_young_to_be_read_again_is_asked_about_itself(net):
    _outrun(net)
    third = gid("group Third Album")
    net.ask()
    net.sql("DELETE FROM mbws_artist_release_groups WHERE release_group = %s", third)
    net.sql("DELETE FROM mbws_answers WHERE kind = 'release_group' AND mbid = %s", third)
    net.releases("Fourth Album")
    net.copy("Fourth Album")
    _list_older_than_the_held_dump(net)
    net.fake.merge("release_group", third, gid("group First Album"))
    _without(net, "Second Album", "Third Album")            # one of three may go, two may not
    held = net.held()
    net.fake.merge("release_group", gid("group Second Album"), gid("group First Album"))
    net.sql("DELETE FROM mbws_answers WHERE kind = 'release_group' AND mbid = %s", gid("group Second Album"))
    net.sql("DELETE FROM mbws_artist_release_groups WHERE release_group = %s", gid("group Second Album"))
    net.ask()
    assert net.held() == held
    assert sorted(net.sql("SELECT kind::text, mbid::text FROM mbws_queue")) == sorted(
        ("release_group", gid(f"group {t}")) for t in ("Second Album", "Third Album"))
    drain()
    net.ask()
    assert net.held()[2] != held[2]


def test_a_merge_a_young_list_does_not_know_of_yet_keeps_an_answer_out_for_that_list_alone(net):
    _settled(net)
    net.releases("Third Album")
    net.copy("Third Album")
    _list_older_than_the_held_dump(net)
    net.fake.credited[A].remove(gid("group Second Album"))
    net.fake.merge("release_group", gid("group Second Album"), gid("group First Album"))
    _without(net, "Second Album")
    held = net.held()
    net.ask()
    assert net.held() == (net.dump.version, *held[1:]) and net.outdated() == {}
    _a_month_on(net)
    assert net.held()[2] != held[2]
    assert net.sql(_TRACKS, gid("group Third Album")) == [(5,)]


def test_a_list_stored_while_his_answer_lands_costs_the_answer_nothing(net, monkeypatch):
    from desktop import mb_slice_client
    _outrun(net)
    fifth, held = gid("group Fifth Album"), net.held()
    real = mb_slice_client.MBSliceClient._import_one

    def meanwhile(self, *a, **k):
        out = real(self, *a, **k)
        net.sql("INSERT INTO mbws_release_groups (mbid, title, primary_type) VALUES (%s, 'Fifth Album', 'Album') "
                "ON CONFLICT DO NOTHING", fifth)
        net.sql("INSERT INTO mbws_artist_release_groups (artist, release_group, browsed_at) "
                "VALUES (%s, %s, now() - interval '9 days')", A, fifth)
        return out
    monkeypatch.setattr(mb_slice_client.MBSliceClient, "_import_one", meanwhile)
    net.ask()
    assert net.held()[2] != held[2]


def test_an_author_s_new_answer_every_time_does_not_ask_musicbrainz_for_ever(net):
    """Other rows that clash each time he is asked, of a dump of another day
    each: MusicBrainz is asked about the first few alone."""
    _outrun(net)
    held = net.held()
    net.sql("DELETE FROM mbws_queue")
    net.sql("DELETE FROM mbws_answers WHERE kind = 'recording'")
    turn = iter(SONGS["First Album"])

    def another(cur):
        cur.execute("UPDATE mb_recording SET gid = gen_random_uuid() WHERE gid = %s",
                    (gid(f"First Album/{next(turn)[0]}"),))
    net.sources = [liar := Rewritten(net, another)]
    asked = []
    for days_ago in (6, 5, 4, 3, 2):
        liar.version = dump_version(days_ago)
        net.ask()
        asked.append(net.sql("SELECT count(*) FROM mbws_queue WHERE author = %s", liar.peer_pubkey)[0][0])
        net.sql("DELETE FROM mbws_queue")       # MusicBrainz has not come to it
    assert asked == [2, 2, 2, 0, 0]
    assert len(liar.asked) == 4 and net.outdated() == {}
    assert net.held()[1:] == held[1:]


@pytest.mark.parametrize("liar_first", [True, False])
def test_an_answer_refused_closes_no_name_another_s_waits_for(net, liar_first):
    """One source's answer lacks what stands, another's is right against a
    false row held here: the name stays open until MusicBrainz has said so."""
    net.releases("First Album", "Second Album")
    net.copy("First Album")
    amber = gid("First Album/First Album amber")
    net.sources = [Rewritten(net, _renamed(amber, _FALSE_TRACK))]
    net.sources[0]._says = net.dump.says
    net.ask()
    net.canon()
    net.days(58)
    net.releases("Third Album")
    net.canon()
    net.days(12)
    net.sql("DELETE FROM slice_clash_wins")
    net.sql("DELETE FROM mbws_answers WHERE kind = 'recording'")
    net.dump.version = dump_version(2)
    liar = Rewritten(net, _SOMEONE)
    net.sources = [liar, net.dump] if liar_first else [net.dump, liar]
    net.ask()
    assert set(net.outdated()) == {"sade"}
    drain()
    net.ask()
    assert net.held()[1] == net.dump.peer_pubkey


@pytest.mark.parametrize("days_ago", [2, 12])
@pytest.mark.parametrize("silent", [lambda names: {"error": "rate limited", "retry_after": 0.1},
                                    lambda names: {"v": q.PROTOCOL_VERSION, "slices": {}, "missing": names}])
def test_an_answer_refused_closes_no_name_a_source_was_not_heard_on(net, silent, days_ago):
    """It was limited, or its build budget was spent: it is asked again, and
    the one refused is not, however long ago the dump was cut."""
    _settled(net)
    net.releases("Third Album")
    net.canon()
    net.days(20)
    net.dump.version = dump_version(days_ago)
    held = net.held()
    liar, limited = Rewritten(net, _SOMEONE), Says(net, net.dump.says, silent)
    liar._says, net.sources = net.dump.says, [liar, limited]
    net.ask()
    assert net.held() == held and set(net.outdated()) == {"sade"}
    net.sources[1] = net.dump
    net.ask()
    assert net.held()[1] == net.dump.peer_pubkey and net.held()[2] != held[2]
    assert len(liar.asked) == 1


def test_a_source_that_never_answers_costs_the_others_one_request_an_event(net):
    """The dumps the others load meanwhile are no event."""
    _outrun(net)
    liar, silent = Rewritten(net, _SOMEONE), Says(net, {}, lambda names: {"error": "x"})
    net.sources = [liar, silent]
    for days_ago in (6, 5, 2):
        liar.version = dump_version(days_ago)
        liar._says = silent._says = {"mb_dump": liar.version}
        net.ask()
        net.ask()
    assert len(liar.asked) == 1 and set(net.outdated()) == {"sade"}
    net.sql("UPDATE mbws_artist_release_groups SET browsed_at = browsed_at + interval '3 days'")
    net.ask()                                   # his list was read again
    assert len(liar.asked) == 2
    net.sources = [liar]                        # the one that failed is left out until the next search
    net.ask()
    assert set(net.outdated()) == {"sade"}
    net.searched = True                         # which is without it: everyone there was heard
    net.ask()
    assert len(liar.asked) == 2 and net.outdated() == {}


def test_a_name_refused_waits_for_a_dump_node_whose_dump_is_not_so_late_yet(net):
    _outrun(net)
    held = net.held()
    liar, behind = Rewritten(net, _SOMEONE), Says(net, {"mb_dump": dump_version(6)})
    net.sql("UPDATE mbws_artist_release_groups SET browsed_at = now() - interval '4 days'")
    net.sources = [liar, behind]
    net.ask()
    net.ask()
    assert net.held() == held and set(net.outdated()) == {"sade"}
    assert (len(liar.asked), behind.asked) == (1, [])
    net.sources[1] = net.dump                   # it loaded one
    net.ask()
    assert net.held()[1] == net.dump.peer_pubkey


def _kept_up_to(monkeypatch, size: int) -> None:
    for module in (q, mb_slice_client):
        monkeypatch.setattr(module, "RESERVE_BLOB_MAX_GZ", size)


def _long(net) -> None:
    """MusicBrainz and the dump node have an album of many songs of his."""
    songs = [(f"long {n}", 100) for n in range(200)]
    with net.dump.conn.cursor() as cur:
        mb_fakes.record(Slice(cur), net.credit, "Long", songs)
    cr = credit(("Sade", A))
    net.fake.release(gid("release Long"), "Long", net.fake.release_group(gid("group Long"), "Long", cr), cr,
                     [{"title": t, "length": 100000, "recording": gid(f"Long/{t}")} for t, _s in songs])


def test_the_rows_of_a_false_answer_too_large_to_keep_hold_no_other_up_for_long(net, monkeypatch):
    """Two hundred false rows no blob tells of: MusicBrainz is asked about
    three, then about the rest at once, while its author's dumps are few."""
    _long(net)
    net.releases("First Album", "Second Album")
    net.copy("First Album")
    first = Rewritten(net, "UPDATE mb_recording SET gid = gen_random_uuid() WHERE name LIKE 'long %'")
    first._says, net.sources = net.dump.says, [first]
    _kept_up_to(monkeypatch, 10)
    net.ask()
    _kept_up_to(monkeypatch, 2 * 1024 * 1024)
    assert net.sql("SELECT count(*) FROM mb_slice_blobs") == [(0,)]
    net.canon()
    net.releases("Third Album")
    net.sql("DELETE FROM slice_clash_wins")
    net.sql("DELETE FROM mbws_answers WHERE kind = 'recording'")
    _a_month_on(net)
    drain()
    net.ask()
    assert net.held()[1] == net.dump.peer_pubkey
    slice_rebuild.rebuild(net.conn)
    assert net.sql(_TRACKS, gid("group Long")) == [(200,)]


def test_the_rows_nobody_s_answer_brought_go_with_the_rebuild(net):
    """Of an answer another replaced since: MusicBrainz is asked about three."""
    _long(net)
    net.releases("First Album", "Second Album")
    net.copy("First Album")
    net.sources = [Rewritten(net, "DELETE FROM mb_release_group WHERE name = 'Long'",
                             "DELETE FROM mb_recording WHERE name LIKE 'long %'")]
    net.sources[0]._says = net.dump.says
    net.ask()
    net.canon()
    with net.dump.conn.cursor() as cur:
        cur.execute("SELECT id FROM mb_recording WHERE name LIKE 'long %'")
        ids = [r[0] for r in cur.fetchall()]
    net.sql("INSERT INTO mb_recording (id, gid, name, artist_credit, length) "
            "SELECT i, gen_random_uuid(), 'x', 990001, 1000 FROM unnest(%s::int[]) i", ids)
    net.releases("Third Album")
    net.sql("DELETE FROM slice_clash_wins")
    _a_month_on(net)
    assert net.held()[1] == net.dump.peer_pubkey
    assert net.sql("SELECT count(*) FROM mbws_answers WHERE kind = 'recording' AND status = 'unknown'") == [(3,)]
    slice_rebuild.rebuild(net.conn)
    assert net.sql(_TRACKS, gid("group Long")) == [(200,)]


_GUEST = gid("a guest")


@pytest.mark.parametrize("table, mbid", [("mb_recording", gid("Alone/one")), ("mb_release", gid("release Alone")),
                                         ("mb_release_group", gid("group Alone")), ("mb_artist", _OTHER),
                                         ("mb_artist", _GUEST), ("mb_recording", gid("With/two"))])
def test_a_row_of_an_answer_too_large_to_keep_gives_way_to_no_false_one(net, monkeypatch, table, mbid):
    """Beside eight rows nobody's answer tells of, which the false answer is
    right about: once in its place, another's album would stay out for good."""
    _outrun(net)
    with net.conn.cursor() as cur:
        Library(cur, "Other").album("Alone", [("one", 200)])
    with net.dump.conn.cursor() as cur:
        s = Slice(cur)
        other, guest = s.artist(_OTHER, "Other"), s.artist(_GUEST, "Guest")
        mb_fakes.record(s, s.credit((other, "Other")), "Alone", [("one", 200)])
        s.credit((guest, "Guest"), (other, "Other"))
        cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) "
                    "SELECT 870001, %s, 'two', max(id), 1000 FROM mb_artist_credit", (gid("With/two"),))
        cur.execute(f"SELECT id FROM {table} WHERE gid = %s", (mbid,))
        row = cur.fetchone()[0]
    net.fake.artist(_OTHER, "Other")
    net.fake.artist(_GUEST, "Guest")
    cr = credit(("Other", _OTHER))
    net.fake.release(gid("release Alone"), "Alone", net.fake.release_group(gid("group Alone"), "Alone", cr), cr,
                     [{"title": "one", "length": 200000, "recording": gid("Alone/one")}])
    net.fake.recording(gid("With/two"), "two", 1000, credit(("Guest", _GUEST), ("Other", _OTHER)))
    net.sql("UPDATE artists SET name = 'not asked' WHERE name = 'Sade'")
    net.dump.version, net.sources = dump_version(2), [net.dump]
    _kept_up_to(monkeypatch, 10)
    net.ask()
    _kept_up_to(monkeypatch, 2 * 1024 * 1024)
    net.sql("UPDATE artists SET name = 'Sade' WHERE name = 'not asked'")
    assert net.sql(f"SELECT count(*) FROM {table} WHERE gid = %s", mbid) == [(1,)]
    assert net.sql("SELECT name_key FROM mb_slice_blobs") == [("sade",)]
    net.sql("INSERT INTO mb_recording (id, gid, name, artist_credit, length) "
            "SELECT 880000 + n, gen_random_uuid(), 'x', 990001, 1000 FROM generate_series(1, 8) n")
    for n in range(1, 9):
        net.fake.recording(gid(f"right {n}"), f"right {n}", 100000, credit(("Sade", A)))

    def false(cur):
        cur.execute("SELECT m.id, t.artist_credit FROM mb_medium m JOIN mb_track t ON t.medium = m.id "
                    "WHERE m.release = (SELECT id FROM mb_release WHERE gid = %s) LIMIT 1", (gid("release First Album"),))
        medium, c = cur.fetchone()
        for n in range(1, 9):
            cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) VALUES (%s, %s, 'r', %s, 100000)",
                        (880000 + n, gid(f"right {n}"), c))
            cur.execute("INSERT INTO mb_track (id, gid, recording, medium, position, number, name, artist_credit, length) "
                        "VALUES (%s, gen_random_uuid(), %s, %s, %s, 'x', 'x', %s, 100000)",
                        (890000 + n, 880000 + n, medium, 50 + n, c))
        cur.execute(f"UPDATE {table} SET gid = 'ffffffff-ffff-4fff-8fff-ffffffffffff' WHERE id = %s", (row,))
        if table == "mb_recording":
            cur.execute("INSERT INTO mb_track (id, gid, recording, medium, position, number, name, artist_credit, length) "
                        "VALUES (890009, gen_random_uuid(), %s, %s, 59, 'x', 'x', %s, 100000)", (row, medium, c))
        elif table == "mb_artist":
            cur.execute("INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name, join_phrase) "
                        "VALUES (%s, 1, %s, 'x', '')", (c, row))
        elif table == "mb_release":
            cur.execute("UPDATE mb_release SET release_group = (SELECT id FROM mb_release_group WHERE gid = %s) WHERE id = %s",
                        (gid("group First Album"), row))
        else:
            cur.execute("UPDATE mb_release_group SET artist_credit = %s WHERE id = %s", (c, row))
    # the false row drawn last, whatever the ledger's hour makes of it
    monkeypatch.setattr(mb_slice_client, "_drawn", lambda held, items: sorted(items, key=lambda x: x[1][:4] == "ffff"))
    liar = Rewritten(net, false)
    net.sources = [liar]
    net.sql("DELETE FROM slice_clash_wins")
    for _ in range(4):
        net.ask()
        drain()
    assert liar.asked and net.held()[1] != liar.peer_pubkey


def test_an_answer_with_a_release_of_no_mbid_is_none(net):
    net.releases("First Album")
    net.copy("First Album")
    net.sources = [Rewritten(net, "UPDATE mb_release SET gid = NULL"), net.dump]
    net.sources[0]._says = net.dump.says
    net.ask()
    assert net.held()[1] == net.dump.peer_pubkey


def test_a_group_whose_rows_here_credit_none_of_the_held_artists_is_judged_by_all_their_lists(net):
    _outrun(net)
    held = net.held()
    with net.conn.cursor() as cur:
        s = Slice(cur)
        cur.execute("UPDATE mb_release_group SET artist_credit = %s", (s.credit((s.artist(_OTHER, "Zed"), "Zed")),))
    net.sources = [Rewritten(net, "DELETE FROM mb_release_group WHERE name <> 'Third Album'")]
    net.ask()
    assert net.held()[1:] == held[1:]


def test_the_same_answer_built_again_is_the_same_answer(net, monkeypatch):
    """A spelling MusicBrainz has not is built anew at each ask; an older
    release writes the time into it."""
    import gzip
    import types
    net.releases("First Album", "Second Album")
    net.copy("First Album")
    amber = gid("First Album/First Album amber")
    net.sources = [Rewritten(net, _renamed(amber, _FALSE_TRACK))]
    net.sources[0]._says = net.dump.says
    net.ask()
    net.canon()
    net.days(58)
    net.releases("Third Album")
    net.canon()
    net.days(12)
    with net.dump.conn.cursor() as cur:
        cur.execute("UPDATE mb_artist SET name = 'Sadé', sort_name = 'Sadé'")
    net.sql("DELETE FROM slice_clash_wins")
    net.sql("DELETE FROM mbws_answers WHERE kind = 'recording'")
    net.dump.version, net.sources = dump_version(2), [net.dump]
    clock = iter(range(1, 1000))
    monkeypatch.setattr(q, "gzip", types.SimpleNamespace(
        **{**vars(gzip), "compress": lambda blob, mtime=None: gzip.compress(blob, mtime=next(clock))}))
    for _ in range(5):
        net.ask()                               # MusicBrainz has not come to it
    assert set(net.outdated()) == {"sade"}
    drain()
    net.ask()
    assert net.held()[1] == net.dump.peer_pubkey


# --------------------------------------------------------------------------
# A click on an artist here only as a guest
# --------------------------------------------------------------------------

def test_a_click_on_a_guest_brings_his_albums_from_the_dump_node(net, scratch_dsn, monkeypatch):
    """A guest's bare row came with the slice of the artist he sang with
    (B-639): the click asks the dump node for his own, and his page has albums."""
    from urllib.parse import urlparse
    import mb_answers
    import mb_discovery
    import p2p_identity
    import routers.sync
    from config import settings
    from desktop import api_client
    from discography import sync_artist_discography
    guest = gid("guest")
    net.releases("First Album")
    with net.dump.conn.cursor() as cur:
        s = Slice(cur)
        cur.execute("SELECT id FROM mb_artist WHERE gid = %s", (A,))
        host, his = cur.fetchone()[0], s.artist(guest, "The Guest")
        mb_fakes.record(s, s.credit((host, "Sade"), (his, "The Guest")), "Duet", [("Duet", 190)], primary="Single")
        mb_fakes.record(s, s.credit((his, "The Guest")), "Second Album", SONGS["Second Album"])
    net.fake.artist(guest, "The Guest")
    cr = credit(("The Guest", guest))
    group = net.fake.release_group(gid("group Second Album"), "Second Album", cr, first_release_date="1984")
    net.fake.release(gid("release Second Album"), "Second Album", group, cr,
                     [{"title": t, "length": s * 1000, "recording": gid(f"Second Album/{t}")}
                      for t, s in SONGS["Second Album"]])
    net.copy("First Album")
    net.ask()
    assert net.sql("SELECT name FROM mb_artist WHERE gid = %s", guest) == [("The Guest",)]

    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    net.dump.get_health = lambda: {"node_id": net.dump.peer_pubkey}
    monkeypatch.setattr(api_client, "BackendAPIClient", lambda *a, **k: net.dump)
    monkeypatch.setattr(p2p_identity, "peer_identity", lambda settings: None)
    monkeypatch.setattr(routers.sync, "sharing_enabled", lambda: True)
    monkeypatch.setattr(mb_discovery, "remote_sources", lambda kind=None: [
        {"url": net.dump.base_url, "kind": "dump", "node": net.dump.peer_pubkey}])

    def ask_now(items, priority=mb_answers.PRIORITY_PERSON, timeout=15.0):
        items = list(items)                     # the consumer's work, in the test's thread
        mb_answers.enqueue(items, priority)
        drain()
        return all((a := mb_answers.answer(*i)) is not None and a.fresh for i in items)
    monkeypatch.setattr(mb_answers, "ask_now", ask_now)
    net.dump.asked.clear()
    out = mb_discovery.mint(guest, artist_name="The Guest")
    while out["status"] == "waiting" and drain():
        out = mb_discovery.mint(guest, artist_name="The Guest")
    assert net.dump.asked == [(["the guest"], None)]
    assert out["status"] == "success"
    while sync_artist_discography(out["artist_id"], "The Guest")["status"] == "waiting" and drain():
        pass
    assert net.sql("""SELECT al.title FROM albums al JOIN album_artists aa ON aa.album_id = al.id
                       WHERE aa.artist_id = %s::uuid""", out["artist_id"]) == [("Second Album",)]


# --------------------------------------------------------------------------
# The two surfaces
# --------------------------------------------------------------------------

def test_both_surfaces_take_the_dump_a_request_needs_and_refuse_what_is_none(net, scratch_dsn, monkeypatch):
    """The launcher's sync server and the Docker peer surface, each over its
    own route, on the asking node's database as a replica of its own builds."""
    aiohttp = pytest.importorskip("aiohttp")
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    httpx = pytest.importorskip("httpx")
    import db_pool
    import p2p_app
    import routers.sync as sync
    from desktop.p2p.sync_server import SyncServer
    net.releases("First Album")
    with net.conn.cursor() as cur:
        s = Slice(cur)
        mb_fakes.record(s, s.credit((s.artist(A, "Sade"), "Sade")), "First Album", SONGS["First Album"])
    own, version = net.dump.peer_pubkey, dump_version(5)
    net.dump.version = version
    q.serve_slices(net.conn, ["Sade"], net.dump.key.sign, own, "", None, own)     # its build, kept
    cert = (certificate(own), None)

    server = SyncServer(scratch_dsn, node_id=own)
    server._sharing_enabled = lambda: True
    server._own_slice_cert = lambda: cert
    launcher = web.Application()
    launcher.router.add_post("/api/mb/slice", server.handle_mb_slice)
    monkeypatch.setattr(db_pool, "_lane_pools", {"peer": db_pool._pool})
    monkeypatch.setattr(sync, "_require_sharing", lambda: None)
    monkeypatch.setattr(sync, "mb_dump_version", lambda: None)
    monkeypatch.setattr(sync, "_own_slice_cert", lambda: cert)
    monkeypatch.setattr(sync, "node_pubkey_hex", lambda: own)
    monkeypatch.setattr(p2p_app, "mb_dump_version", lambda: None)
    monkeypatch.setattr(p2p_app, "node_pubkey_hex", lambda: own)

    async def ask(post, bodies):
        return [await post({"names": ["Sade"], **b}) for b in bodies]

    async def both(bodies):
        async with TestServer(launcher) as ts, aiohttp.ClientSession() as session:
            async def of_launcher(body):
                async with session.post(ts.make_url("/api/mb/slice"), json=body) as r:
                    return r.status, await r.json()
            first = await ask(of_launcher, bodies)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(p2p_app.app), base_url="http://peer") as client:
            async def of_docker(body):
                r = await client.post("/api/mb/slice", json=body)
                return r.status_code, r.json()
            return first, await ask(of_docker, bodies)

    later = dump_version(1)
    for answers in asyncio.run(both([{}, {"min_version": version}, {"min_version": later},
                                     {"min_version": None}, {"min_version": "soon"}, {"min_version": 5}])):
        assert [status for status, _body in answers] == [200, 200, 200, 200, 400, 400]
        assert [list(body.get("slices", [])) for _s, body in answers[:4]] == [["Sade"], ["Sade"], [], ["Sade"]]
    assert server._mb_inventory() == (1, version)
    said = p2p_app._dump_and_slice_counts()
    assert (said["mb_slices"], said["mb_slices_version"]) == (1, version)
    server._pool.closeall()
