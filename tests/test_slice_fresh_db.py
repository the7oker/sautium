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
import json
import sys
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
from desktop.p2p import mb_slice_cycle, mb_slice_queries as q, slice_checks  # noqa: E402
from desktop.p2p.sync_walk import DeadAddresses  # noqa: E402
from mb_fakes import FakeMusicBrainz, Library, Slice, credit, drain, gid  # noqa: E402
from tests.slice_certs import certificate, dump_version, pub, trust  # noqa: E402

A = gid("sade")
SONGS = {title: [(f"{title} {w}", 200 + i * 9 + len(title)) for i, w in enumerate(words)]
         for title, words in {"First Album": ["amber", "birch", "cedar", "dune", "ember"],
                              "Second Album": ["fern", "gorse", "hazel", "iris", "juniper"],
                              "Third Album": ["kelp", "larch", "maple", "nettle", "olive"],
                              "Fourth Album": ["pine", "quince", "rowan", "sedge", "thyme"]}.items()}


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
        with dump.conn.cursor() as cur:
            s = Slice(cur)
            self.credit = s.credit((s.artist(A, "Sade"), "Sade"))
        fake.artist(A, "Sade")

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

    def ask(self):
        """One run of the asking node's slice cycle."""
        async def find():
            return [(s, s.peer_pubkey, s.says) for s in self.sources], False

        async def publish(**state):
            self.published.append(state)
        cycle = mb_slice_cycle.MbSliceCycle(
            self.dsn, connect=None, dead=DeadAddresses(), after_import=lambda: None,
            has_identity=lambda: True, sharing_enabled=lambda: True)
        cycle._sources, cycle._publish = SimpleNamespace(find=find, drop=lambda node: None), publish
        return asyncio.run(cycle.run())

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
        cur.execute("DELETE FROM user_settings WHERE key LIKE 'mb_slice.%'")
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
    net.sql("INSERT INTO listening_history (track_id, started_at, completed, skipped) "
            "VALUES (%s::uuid, now(), TRUE, FALSE)", tracks[0])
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


def _without(net, *titles):
    """The dump node's rows, some of his groups left out."""
    with net.dump.conn.cursor() as cur:
        cur.execute("DELETE FROM mb_release_group WHERE gid = ANY(%s::uuid[])", ([gid(f"group {t}") for t in titles],))


def test_an_answer_that_matches_nobody_replaces_nothing_and_the_next_source_is_asked(net, caplog):
    _outrun(net)
    held, honest = net.held(), net.dump
    with net.dump.conn.cursor() as cur:
        cur.execute("UPDATE mb_artist SET name = 'Someone Else', sort_name = 'Someone Else'")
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
    net.ask()
    assert net.held()[1:] == held[1:]
    assert "lacks 1 artist(s) or group(s) this node binds to" in caplog.text
    assert net.sql("SELECT count(*) FROM mb_release_group WHERE gid = %s", gid("group Third Album")) == [(0,)]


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
    partial = Says(net, {"mb_slices": 1, "mb_slices_version": dump_version(2)}, None)
    third = gid("group Third Album")

    def without_third(names, min_version=None):
        with net.dump.conn.cursor() as cur:
            cur.execute("BEGIN")
            cur.execute("DELETE FROM mb_release_group WHERE gid = %s", (third,))
            try:
                return Source.mb_slice(partial, names, min_version)
            finally:
                cur.execute("ROLLBACK")
    partial.mb_slice = without_third
    net.sources = [net.dump, partial]
    net.ask()
    assert (len(partial.asked), len(net.dump.asked)) == (1, 1)
    assert net.sql("SELECT count(*) FROM mb_release_group WHERE gid = %s", third) == [(1,)]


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
