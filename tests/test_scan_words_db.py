"""A scan under way says what it has saved (FIRST-HOUR-1): Home showed the
albums of a first scan's first hundred files and stood still until its end,
while its words promised albums as they are found. The word comes with the
save that makes the files visible, at the first and then each time their count
has doubled — a library of 35 000 files costs an open screen nine reads."""

import select

import pytest

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import library_counts  # noqa: E402
import scanner  # noqa: E402
from tests.test_copy_removal_db import _file, cur, library  # noqa: E402,F401


def test_the_first_save_and_each_doubling_say_the_files_that_are_there(cur, library, scratch_dsn):
    listener = psycopg2.connect(scratch_dsn)
    listener.autocommit = True
    listener.cursor().execute(f"LISTEN {library_counts.FILES_ADDED}")
    said = []

    def heard():
        while select.select([listener], [], [], 0.2)[0]:
            listener.poll()
            if not listener.notifies:
                return
            del listener.notifies[:]
            cur.execute("SELECT count(*) AS n FROM media_files")
            said.append(cur.fetchone()["n"])

    files = [_file(library, "An Artist", f"Album {n // 10}", n % 10 + 1, f"Track {n}") for n in range(950)]
    scanner.import_metadata(files, sink=scanner.LOCAL_FILES, stats={},
                            progress_cb=lambda message, stats: heard())
    heard()
    listener.close()
    assert said == [100, 200, 400, 800]
