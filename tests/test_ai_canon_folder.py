"""What the AI canon tier tells its provider about where an artist's albums
sit (canon/ai_canon._context, _prompt): the album's folders below the library
root, never an absolute path. On the module's scratch database, the
connection pool pointed at it."""

import sys
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

ROOT = "/srv/library-root"


@pytest.fixture
def cur(scratch_dsn, monkeypatch):
    import db_pool
    import psycopg2
    import psycopg2.pool
    from config import settings
    pool = psycopg2.pool.ThreadedConnectionPool(1, 2, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(settings, "music_library_path", "/music")
    monkeypatch.setattr(settings, "music_host_path", ROOT)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        yield c
    conn.close()
    pool.closeall()


def _artist_with_album_in(cur, *folders: str, endpoint=None) -> str:
    """An artist whose albums sit in `folders` — on this node, or in the
    library of the HQPlayer `endpoint` names."""
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, f"Кино {artist[:8]}"))
    for folder in folders:
        album = str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Группа крови')", (album,))
        cur.execute("INSERT INTO album_artists (album_id, artist_id) VALUES (%s, %s)", (album, artist))
        cur.execute("INSERT INTO album_variants (album_id, directory_path, location, hqp_endpoint_id) "
                    "VALUES (%s, %s, %s, %s)",
                    (album, folder, "hqplayer" if endpoint else "local", endpoint))
    return artist


def test_the_canon_names_the_album_folder_below_the_library_root(cur):
    from canon import ai_canon
    artist = _artist_with_album_in(cur, f"{ROOT}/Кино/1988 - Группа крови",
                                   "/home/someone/Downloads/stray")

    ctx, cands = ai_canon._context(artist, [])
    prompt = ai_canon._prompt([{"n": 1, "name": "Кино", "ctx": ctx, "cands": cands}])

    assert ctx["path"] == "Кино/1988 - Группа крови"
    assert ROOT not in prompt
    assert "/home/" not in prompt


def test_an_album_only_outside_the_library_root_names_no_folder(cur):
    from canon import ai_canon
    artist = _artist_with_album_in(cur, "/home/someone/Music/Кино")

    ctx, cands = ai_canon._context(artist, [])

    assert ctx["path"] is None
    assert "/home/" not in ai_canon._prompt([{"n": 1, "name": "Кино", "ctx": ctx, "cands": cands}])


def test_a_windows_root_names_the_same_folder(cur, monkeypatch):
    """The launcher's root as the OS spells it, stored paths with forward
    slashes (config.translate_to_host_path)."""
    from canon import ai_canon
    from config import settings
    monkeypatch.setattr(settings, "music_host_path", "E:\\Music\\")
    artist = _artist_with_album_in(cur, "E:/Music/Кино/1988 - Группа крови")

    ctx, cands = ai_canon._context(artist, [])

    assert ctx["path"] == "Кино/1988 - Группа крови"
    assert "E:/Music" not in ai_canon._prompt([{"n": 1, "name": "Кино", "ctx": ctx, "cands": cands}])


def test_a_copy_at_the_hqplayer_names_no_folder(cur):
    """An HQPlayer's library is another machine's disk, whatever its path."""
    from canon import ai_canon
    cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('Box') RETURNING id")
    artist = _artist_with_album_in(cur, f"{ROOT}/Кино/1988 - Группа крови",
                                   endpoint=cur.fetchone()[0])

    ctx, _ = ai_canon._context(artist, [])

    assert ctx["path"] is None


def test_an_artist_is_shown_the_albums_and_titles_of_its_own_files_first(cur):
    """AI-CANON-2: a name met only on a compilation has no album credited to
    it — what the model is shown is read off the artist's own files: the
    albums they are in (before the albums credited to the row), their folder,
    and its own titles with their lengths."""
    from canon import ai_canon
    artist = _artist_with_album_in(cur, f"{ROOT}/Кино/1988 - Группа крови")
    album, track = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Ленинградский рок-клуб')", (album,))
    cur.execute("INSERT INTO album_variants (album_id, directory_path, location) VALUES (%s, %s, 'local') "
                "RETURNING id", (album, f"{ROOT}/[VA]/Ленинградский рок-клуб"))
    variant = cur.fetchone()[0]
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Транквилизатор')", (track,))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (track, artist))
    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, sample_rate, bit_depth, "
                "duration_seconds, track_number, disc_number, raw_track_name) "
                "VALUES (%s, %s, %s, 44100, 16, 222.4, 3, 1, 'Транквилизатор')",
                (track, variant, f"{ROOT}/[VA]/Ленинградский рок-клуб/03.flac"))

    ctx, _ = ai_canon._context(artist, [])

    assert ctx["albums"] == "Ленинградский рок-клуб / Группа крови"
    assert ctx["path"] == "[VA]/Ленинградский рок-клуб"
    assert ctx["titles"] == ["Транквилизатор 3:42"]
