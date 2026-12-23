"""Settings › Library's figures and Beyond your library's footprint are
state (UI-READS-1, library_counts): counted again when the library says they
moved — a scan's end, files removed, and the rest of library_counts.CHANNELS
— and only at a read that wants them; a page's wake reads them as counted
last and counts nothing. The database is real (conftest.scratch_dsn)."""

import asyncio
import sys
import threading
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import mb_fakes  # noqa: E402

WAIT = 10.0


@pytest.fixture
def lib(scratch_dsn, monkeypatch):
    """The pool, the sessions and the listener's DSN on this module's
    database; each count of the two screens' figures kept in `counts`, each
    Library wake an event."""
    import library_counts
    from config import settings
    from conftest import PG
    from db_pool import Listener
    from routers import settings as settings_router
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    monkeypatch.chdir(BACKEND)   # main mounts static/ relative to the server's directory
    for key, value in dict(postgres_host=PG["host"], postgres_port=PG["port"], postgres_user=PG["user"],
                           postgres_password=PG["password"],
                           postgres_db=scratch_dsn.rsplit("/", 1)[1]).items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(Listener, "RETRY_S", 0.1)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE hqp_endpoints, listening_history CASCADE")
        lib = _Lib(cur, settings_router, monkeypatch)
        heard = threading.Event()
        real_moved = library_counts.moved

        def moved():
            before = len(lib.wakes)
            real_moved()
            lib.woke_by_word = len(lib.wakes) > before
            heard.set()
        monkeypatch.setattr(library_counts, "moved", moved)
        lib.heard = heard
        yield lib
    library_counts.stop()
    conn.close()
    pool.closeall()
    engine.dispose()


class _Lib:
    def __init__(self, cur, settings_router, monkeypatch):
        self.cur = cur
        self.settings = settings_router
        self.counts = []
        self.woken = threading.Event()
        for counted in (settings_router._library_counts, settings_router._phantom_counts):
            count = counted._count

            def counting(count=count, name=counted.name):
                self.counts.append(name)
                return count()
            monkeypatch.setattr(counted, "_count", counting)
        self.wakes = []

        def wake():
            self.wakes.append(1)
            self.woken.set()
        monkeypatch.setattr(settings_router, "notify_library_subscribers", wake)

    def owned_track(self, n: int) -> str:
        artist, album, track = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        self.cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (str(artist), f"Owned {n}"))
        self.cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (str(album), f"Album {n}"))
        self.cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) RETURNING id",
                         (str(album), f"/music/{n}"))
        variant = self.cur.fetchone()[0]
        self.cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (str(track), f"Track {n}"))
        self.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                         (str(track), str(artist)))
        self.cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path) VALUES (%s, %s, %s)",
                         (str(track), variant, f"/music/{n}/01.flac"))
        return str(track)

    def phantom_artist(self, n: int) -> None:
        self.cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (str(uuid.uuid4()), f"Phantom {n}"))

    def library(self) -> dict:
        return asyncio.run(self.settings._library_state())

    def streaming(self) -> dict:
        return self.settings.get_phantom_state()

    def served(self) -> tuple:
        lib, streaming = self.library(), self.streaming()
        return lib["total_tracks"], lib["total_artists"], streaming["artists"]

    def counted_after_the_word(self) -> None:
        """The word heard wakes the pages by itself; their read starts the
        count, whose end wakes them again."""
        assert self.heard.wait(WAIT), "the library's word was never heard"
        assert self.woke_by_word, "the library's word did not wake the pages"
        self.heard.clear()
        self.woken.clear()
        self.library()
        self.streaming()
        assert self.woken.wait(WAIT), "the count never woke the pages"
        for counted in (self.settings._library_counts, self.settings._phantom_counts):
            with counted._cond:
                assert counted._cond.wait_for(lambda: not counted._counting, WAIT)


def _said_in_one(cur, channel):
    cur.execute(f"NOTIFY {channel}")


def test_a_wake_reads_the_figures_counted_last_and_counts_nothing(lib):
    lib.owned_track(1)
    lib.phantom_artist(1)
    assert lib.served() == (1, 1, 1)
    assert sorted(lib.counts) == ["Beyond your library", "Library"]

    # the library grew with no word of it: every read, a page's wake among
    # them, serves what was counted
    lib.owned_track(2)
    lib.phantom_artist(2)
    for _ in range(3):
        lib.settings.notify_library_subscribers()
        assert lib.served() == (1, 1, 1)
    assert sorted(lib.counts) == ["Beyond your library", "Library"]


@pytest.mark.parametrize("word", ["sautium_scan_done", "the delete trigger", "a CLI command's end"])
def test_the_librarys_word_counts_the_figures_again_at_the_next_read(lib, word):
    import library_counts
    from main import library_figures
    from routers.settings import _count_phantoms
    first = lib.owned_track(1)
    lib.phantom_artist(1)
    library_counts.start()
    assert lib.heard.wait(WAIT)              # the listener's connect: its sweep
    lib.heard.clear()
    assert lib.served() == (1, 1, 1)
    del lib.counts[:]

    lib.owned_track(2)
    lib.phantom_artist(2)
    if word == "sautium_scan_done":
        _said_in_one(lib.cur, word)
        expected = (2, 2, 2)
    elif word == "a CLI command's end":
        from click.testing import CliRunner
        import cli
        assert CliRunner().invoke(cli.cli, ["normalize-genres", "--dry-run"]).exit_code == 0
        expected = (2, 2, 2)
    else:
        lib.cur.execute("DELETE FROM media_files WHERE track_id = %s", (first,))
        # the track and its artist leave the library: the artist is a phantom now
        expected = (1, 1, 3)
    lib.counted_after_the_word()
    # both screens counted again (a delete is two words: files removed, and the
    # listening history its rows set to NULL — one count each or one for both)
    assert set(lib.counts) == {"Library", "Beyond your library"}
    assert lib.served() == expected
    # the figures served are the counts the screens made per wake before
    figures = asyncio.run(lib.settings._library_state())
    direct = library_figures()
    assert (figures["total_tracks"], figures["present_tracks"], figures["embeddings_done"]) == \
        (direct["total_tracks"], direct["present_tracks"], direct["tracks_with_embeddings"])
    assert {k: lib.streaming()[k] for k in ("tracks", "artists", "albums")} == \
        {k: int(_count_phantoms()[k]) for k in ("tracks", "artists", "albums")}


def test_the_owners_files_changing_is_said_to_the_pages_at_the_librarys_word(lib, monkeypatch):
    """The node's start subscribes the pages' `owned` word to the library's
    own word that the owner's files changed (library_counts.OWNED_CHANGED):
    the listener's connect, a scan's end and the delete trigger each tell the
    pages a new key (B-542: Home redraws its shelves at it). The canon's word
    on the files' channel that a track is now another changes no file of his
    and tells them none."""
    import queue

    import library_counts
    told = queue.Queue()
    monkeypatch.setattr(library_counts, "_subscribers", [])
    monkeypatch.setattr(lib.settings, "_tell_library_streams",
                        lambda kind: told.put(lib.settings._owned_word()["key"]) if kind == "owned" else None)
    monkeypatch.setattr(lib.settings._sync_listener, "start", lambda: None)
    monkeypatch.setattr(lib.settings._guidance, "start", lambda: None)
    keys = [lib.settings._owned_word()["key"]]
    lib.settings.start_sync_listener()
    keys.append(told.get(timeout=WAIT))                 # the listener's connect: its sweep
    first = lib.owned_track(1)
    _said_in_one(lib.cur, "sautium_scan_done")
    keys.append(told.get(timeout=WAIT))
    # the canon's word, then a listen's, heard in that order: the listen's
    # marker comes first only if the canon's told the pages nothing
    library_counts.subscribe(lambda: told.put("a listen"), ("sautium_listens",))
    lib.cur.execute("SELECT pg_notify('sautium_files_removed', %s)", (f"track {first} {uuid.uuid4()}",))
    _said_in_one(lib.cur, "sautium_listens")
    assert told.get(timeout=WAIT) == "a listen"
    lib.cur.execute("DELETE FROM media_files WHERE track_id = %s", (first,))
    keys.append(told.get(timeout=WAIT))
    _said_in_one(lib.cur, library_counts.FILES_ADDED)   # a scan under way saved more
    keys.append(told.get(timeout=WAIT))
    assert len(set(keys)) == 5
    assert (lib.settings._tell_owned, frozenset((*library_counts.OWNED_CHANGED, library_counts.FILES_ADDED)),
            library_counts.files_word) in library_counts._subscribers


def test_a_cli_command_that_writes_nothing_says_nothing(lib, monkeypatch):
    """Help, a usage error and a command that reads alone send no word: a
    page open on the node counts nothing for them."""
    from click.testing import CliRunner
    import cli
    said = []
    monkeypatch.setattr(cli, "_say_the_figures_moved", lambda: said.append(1))
    runner = CliRunner()
    assert runner.invoke(cli.cli, ["sonic-pass", "--help"]).exit_code == 0
    assert runner.invoke(cli.cli, ["sonic-pass", "--no-such-flag"]).exit_code == 2
    assert runner.invoke(cli.cli, ["stats"]).exit_code == 0
    assert said == []
    assert runner.invoke(cli.cli, ["normalize-genres", "--dry-run"]).exit_code == 0
    assert said == [1]


@pytest.mark.parametrize("local", [True, False])
def test_the_answer_says_whether_this_node_analyses_beside_the_figures(lib, monkeypatch, local):
    """Not a figure: the profile's, read at every answer (main.analysis_flags;
    tests/test_nano_node.py reads it through the owner's switch). The line
    under the analysis rows chooses its words by it (B-488)."""
    import hardware_profile
    profile = hardware_profile.HardwareProfile(
        name="lite", source="auto", device="cpu", accel_name=None, accel_memory_gb=4.0, ram_gb=4.0, cores=4,
        models="on" if local else "off")
    monkeypatch.setattr(hardware_profile, "resolve", lambda: profile)
    answer = lib.library()
    assert answer["local_analysis"] is local and answer["analysis_available"] is local
