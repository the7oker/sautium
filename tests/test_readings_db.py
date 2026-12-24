"""The key and tempo carried from one of the owner's nodes to another
(KEY-TEMPO-2; backend/readings.py), on a real PostgreSQL built from the
migrations: which records take a reading and which are left, that a second
take changes nothing, what file is refused whole, that a record taken is
signed, stamped and offered to peers as any other, and the whole road on two
databases (REREAD-ALL-1): the records one node made reach the other over the
sync, are read anew there from the same files, and come back as readings."""

import gzip
import json
import select
import uuid

import psycopg2
import psycopg2.extras
import pytest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from desktop.p2p import material, record_sig as rs, sync_queries
from tests.p2p.fingerprints import encode, flip, noise
from tests.p2p.sealed_records import TERMS_TEXT, pub, seal_track
from tests.test_analysis_passes_db import FP, _file, _source, _track, cur, prints  # noqa: F401
from tests.test_lyrics_vectors_sign_db import NODE, conn as sealing, peer_dsn as master_dsn  # noqa: F401
from tests.test_reread_db import node  # noqa: F401

import readings
import share

NEW = rs.FEATURES_ANALYSIS_VERSION
OLD = NEW - 1
LAPTOP = Ed25519PrivateKey.generate()
LOUD = {"energy": 0.25, "energy_db": -14.2, "brightness": 0.1234, "dynamic_range_db": 11.0,
        "zero_crossing_rate": 0.051234}
READ = {"bpm": 104.98, "key": "D", "mode": "minor", "key_confidence": 0.91}


def _print(seed: int) -> str:
    return encode(noise(900, seed))


def _moved(fp: str) -> str:
    """The print as another decoder makes it."""
    return encode(flip(material.decode(fp), 0.003, 1))


def _record(cur, fp, *, track=None, version=OLD, duration=240, **source) -> str:  # noqa: F811
    track = track or _track(cur)
    src = _source(cur, track, fp, duration=duration, **source)
    values = {"bpm": 99.0, "key": "C", "mode": "major", "key_confidence": 0.5, **LOUD}
    cur.execute(f"""INSERT INTO audio_features (track_id, {", ".join(values)}, analysis_source_id, analysis_version,
                                                author_pubkey, signature)
                    VALUES (%s, {", ".join(["%s"] * len(values))}, %s, %s, %s, %s)""",
                (track, *values.values(), src, version, "a" * 64, "b" * 128))
    return track


def _row(cur, track) -> tuple:  # noqa: F811
    cur.execute("""SELECT bpm, key::text, analysis_version, signature IS NOT NULL, energy, energy_db, brightness,
                          dynamic_range_db, zero_crossing_rate FROM audio_features WHERE track_id = %s""", (track,))
    return cur.fetchone()


WAS = (99.0, "C", OLD, True, *LOUD.values())
IS = (READ["bpm"], "D", NEW, False, *LOUD.values())     # the loudness is this node's own; the old seal is shed


def _file_of(path, items, key=LAPTOP, version=NEW):
    """`items` ((track, print, seconds[, values])) as `give` writes them."""
    with gzip.open(path, "wt", encoding="utf-8", newline="\n") as fp:
        out = share.ExportWriter(fp, {"exporter": {"pubkey": pub(key), "username": "laptop"},
                                      "analysis_version": version}, key.sign, readings.FORMAT)
        out.section("readings", [
            {"track_uuid": t, "provenance": {"chromaprint": f, "duration_seconds": s}, **READ, **(more[0] if more else {})}
            for t, f, s, *more in items])
        out.finish({"readings": len(items)})
    return path


def _take(cur, path, maker=LAPTOP) -> dict:  # noqa: F811
    conn = psycopg2.connect(cur.connection.dsn, password=cur.connection.info.password)
    try:
        return readings.take(conn, path, pub(maker))
    finally:
        conn.close()


def test_what_one_node_gives_another_takes_and_a_second_take_changes_nothing(cur, tmp_path):  # noqa: F811
    """`give` writes this release's readings of the node's own files alone;
    `take` finds the same material by its print, whatever track it is on."""
    given = _record(cur, FP, version=NEW)
    _record(cur, _print(1), version=OLD)                            # not read again yet
    _record(cur, _print(2), version=NEW, imported=True)             # a peer's
    _record(cur, _print(3), version=NEW, provider="lossless-test")  # a stream's
    conn = psycopg2.connect(cur.connection.dsn, password=cur.connection.info.password)
    path = tmp_path / "readings"
    assert readings.give(conn, path, {"pubkey": pub(LAPTOP), "username": "laptop"}, LAPTOP.sign) == 1
    conn.close()
    assert [r["track_uuid"] for line in share.read_export(path, readings.FORMAT)
            for r in line.get("rows", ())] == [given]
    cur.execute("TRUNCATE tracks CASCADE")
    here = _record(cur, FP)                                         # another track id
    assert _take(cur, path) == {"readings": 1, "by_print": 1, "by_track": 0, "left": 0}
    assert _row(cur, here) == (99.0, "C", NEW, False, *LOUD.values())
    cur.execute("SELECT xmin::text FROM audio_features")
    wrote = cur.fetchall()
    assert _take(cur, path) == {"readings": 1, "by_print": 0, "by_track": 0, "left": 0}
    cur.execute("SELECT xmin::text FROM audio_features")
    assert cur.fetchall() == wrote


def test_only_this_nodes_own_older_records_of_the_same_material_take_it(cur, tmp_path):  # noqa: F811
    moved, others = _print(4), _print(5)
    own = _record(cur, FP)
    twin = _record(cur, FP)                                         # one print under two tracks
    imported = _record(cur, FP, imported=True)
    stream = _record(cur, FP, provider="lossless-test")
    first_method = _record(cur, FP, version=1)                      # its loudness is another method's
    longer = _record(cur, FP, duration=250)
    by_track = _record(cur, _moved(moved))
    other_recording = _record(cur, others)
    unread = _record(cur, _print(6))
    left = (imported, stream, first_method, longer, other_recording, unread)
    before = [_row(cur, t) for t in left]
    path = _file_of(tmp_path / "f", [(str(uuid.uuid4()), FP, 240), (by_track, moved, 241),
                                     (other_recording, _print(7), 240), (str(uuid.uuid4()), _print(8), 240)])
    assert _take(cur, path) == {"readings": 4, "by_print": 2, "by_track": 1, "left": 3}
    assert [_row(cur, t) for t in (own, twin, by_track)] == [IS] * 3
    assert [_row(cur, t) for t in left] == before


def test_of_two_readings_of_one_print_the_records_own_tracks_is_taken(cur, tmp_path):  # noqa: F811
    here = _record(cur, FP)
    path = _file_of(tmp_path / "f", [(str(uuid.uuid4()), FP, 240, {"bpm": 60.0}), (here, FP, 240)])
    _take(cur, path)
    assert _row(cur, here) == IS


def test_a_record_made_anew_meanwhile_is_left(cur, tmp_path, monkeypatch):  # noqa: F811
    """The match is read, then another pass saves the record: the write asks
    again and leaves it."""
    here = _record(cur, FP)
    path = _file_of(tmp_path / "f", [(here, FP, 240)])
    monkeypatch.setattr(readings, "_BY_PRINT", readings._BY_PRINT.replace(readings._OLDER, "true"))
    cur.execute("UPDATE audio_features SET analysis_version = %s, bpm = 77", (NEW,))
    assert _take(cur, path)["by_print"] == 0
    assert _row(cur, here)[0] == 77


@pytest.mark.parametrize("wrong,said", [
    ("maker", "not by the one named"), ("older", "another method"), ("newer", "another method"),
    ("edited", "edited or damaged"), ("cut", "summary|truncated|trailer|ends"), ("share", "not a sautium-readings file"),
    ("tempo", "a bpm that is not one"), ("key", "musical_key"), ("below", "chk_af_bpm")])
def test_a_file_that_is_not_the_named_nodes_or_not_whole_changes_nothing(cur, tmp_path, wrong, said):  # noqa: F811
    here = _record(cur, FP)
    values = {"tempo": {"bpm": "fast"}, "key": {"key": "H"}, "below": {"bpm": -1.0}}.get(wrong, {})
    path = _file_of(tmp_path / "f", [(here, FP, 240, values)],
                    key=NODE if wrong == "maker" else LAPTOP,
                    version={"older": OLD, "newer": NEW + 1}.get(wrong, NEW))
    if wrong in ("edited", "cut", "share"):
        lines = gzip.open(path, "rt").read().splitlines(keepends=True)
        lines = {"edited": [lines[0], lines[1].replace("104.98", "104.99"), *lines[2:]], "cut": lines[:-1],
                 "share": [json.dumps({**json.loads(lines[0]), "format": share.FORMAT}) + "\n", *lines[1:]]}[wrong]
        with gzip.open(path, "wt", newline="\n") as fp:
            fp.writelines(lines)
    with pytest.raises((share.ShareError, psycopg2.Error), match=said):
        _take(cur, path)
    assert _row(cur, here) == WAS


def test_the_command_says_a_damaged_file_and_changes_nothing(cur, tmp_path, monkeypatch, capsys):  # noqa: F811
    here = _record(cur, FP)
    path = _file_of(tmp_path / "f", [(here, FP, 240)])
    path.write_bytes(path.read_bytes()[:-60])
    monkeypatch.setattr(readings.psycopg2, "connect", lambda url, connect=psycopg2.connect: connect(
        cur.connection.dsn, password=cur.connection.info.password))
    assert readings.main(["take", str(path), "--from", pub(LAPTOP)]) == 1
    assert "Nothing was changed" in capsys.readouterr().err and _row(cur, here) == WAS


def test_a_record_taken_is_signed_stamped_and_offered_as_any_other(
        cur, sealing, scratch_dsn, tmp_path):  # noqa: F811
    """The write tells the node's notary (SIGNABLE_CHANNEL). Until it signed,
    no peer is served the record; signed and stamped, the walk's inventory
    names it at the new method, a pull hands it over under this node's key,
    and the carry offers it."""
    import notary
    import sign_audio
    here, artist = _track(cur), str(uuid.uuid4())
    cur.execute("INSERT INTO terms_accepted (version, text_sha256) VALUES (1, %s)", (TERMS_TEXT,))
    cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512)",
                (rs.SEGMENT_MODEL_UUID, rs.SEGMENT_MODEL_NAME))
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'an artist')", (artist,))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (here, artist))
    cur.execute("INSERT INTO artist_mbids (artist_id, mbid, confidence) VALUES (%s, %s, 'overlap_verified')",
                (artist, str(uuid.uuid4())))
    seal_track(cur, NODE, here, rs.SEGMENT_MODEL_UUID, recording=str(uuid.uuid4()), first_hand=True, chromaprint=FP,
               duration=240, analysis_version=OLD)

    def seen() -> tuple:
        """The method the inventory names, what a pull serves, whether the carry gives the features."""
        rows = {str(r[0]): r[1] for r in sync_queries.get_inventory(sealing, [here])["audio_features"]}
        items = sync_queries.pull_audio_features(sealing, [here])["items"]
        return (rows.get(here), [(i["analysis_version"], i["author_pubkey"], i["bpm"], i["energy"]) for i in items],
                [r["gives_features"] for r in sync_queries.get_pushable_tracks(sealing, 10)])
    assert seen() == (OLD, [(OLD, pub(NODE), 120.5, 0.25)], [True])

    cur.execute(f"LISTEN {notary.SIGNABLE_CHANNEL}")
    assert _take(cur, _file_of(tmp_path / "f", [(here, FP, 240)]))["by_print"] == 1
    select.select([cur.connection], [], [], 5)
    cur.connection.poll()
    assert [n.channel for n in cur.connection.notifies] == [notary.SIGNABLE_CHANNEL]
    assert seen() == (None, [], [False])
    stage = psycopg2.connect(scratch_dsn, cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        assert sign_audio.sign(stage).signed == 1
        assert sign_audio.stamp(stage).stamped == 1
    finally:
        stage.close()
    assert seen() == (NEW, [(NEW, pub(NODE), READ["bpm"], 0.25)], [True])


def test_the_notary_hears_a_command_by_hand(monkeypatch):
    """The word of another process of the node wakes it for all it may sign;
    a sighting's, and the sweep at the connect, for the sightings alone."""
    import types
    import notary
    woken = []
    monkeypatch.setattr(notary._notary, "wake", woken.append)
    assert notary.SIGNABLE_CHANNEL in notary._witness_listener.channels
    notary._listener_wake([types.SimpleNamespace(channel=notary.SIGNABLE_CHANNEL)])
    notary._listener_wake([types.SimpleNamespace(channel="sautium_witness")])
    notary._listener_wake()
    assert woken[0] != notary.WITNESS and woken[1:] == [notary.WITNESS] * 2


def test_the_owners_road_the_records_come_are_read_anew_and_go_back(
        cur, node, scratch_dsn, master_dsn, tmp_path, monkeypatch):  # noqa: F811
    """The master's own records, sealed under the key it had before, reach the
    laptop over the sync's own gate; the laptop holds the files, reads them
    anew and gives; the master takes what it holds of the same material into
    its own records and signs it under the key it has now. The laptop's
    received embeddings and instruments stay as they came. The road again
    changes nothing on either node, and neither node's own record gives way
    to the other's."""
    import audio_analysis
    import birth_authority
    import sign_audio
    from desktop import sync_client
    from tests.p2p.test_witness import AUTHORITY, ISSUER
    before, now = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    for module in (sync_client, birth_authority):
        monkeypatch.setattr(module, "TRUSTED_AUTHORITIES", [ISSUER])
    monkeypatch.setattr(sign_audio, "_signer", lambda: (now, pub(now)))

    def stamp(root, key, author):
        date, ip_hash = "2026-12-24T10:00:00Z", str(uuid.uuid4())
        return {"root": root, "date": date, "ip_hash": ip_hash, "authority": ISSUER, "v": 2, "not_before": None,
                "sig": AUTHORITY.sign(rs.timestamp_payload(root, date, ip_hash)).hex()}
    monkeypatch.setattr(sign_audio, "_timestamp_root", stamp)

    # The master: its own analysis of a CD track, of two slices of one image, of
    # an MP3 whose print another decoder moves, and of a lossless copy the
    # laptop holds as an MP3
    cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512)",
                (rs.SEGMENT_MODEL_UUID, rs.SEGMENT_MODEL_NAME))
    heard = {"cd": (_print(20), True), "first": (_print(21), True), "second": (_print(22), True),
             "mp3": (_print(23), False), "better": (_print(24), True)}
    tracks = {name: _track(cur, name) for name in heard}
    master = psycopg2.connect(master_dsn)
    master.autocommit = True
    there = master.cursor()
    there.execute("TRUNCATE tracks, embedding_models, signing_batches CASCADE")
    there.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512)",
                  (rs.SEGMENT_MODEL_UUID, rs.SEGMENT_MODEL_NAME))
    for name, track in tracks.items():
        fp, lossless = heard[name]
        there.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, name))
        seal_track(there, before, track, rs.SEGMENT_MODEL_UUID, recording=str(uuid.uuid4()), first_hand=True,
                   chromaprint=fp, duration=240, analysis_version=OLD, instruments={"piano": 0.62})
        there.execute("UPDATE analysis_sources SET is_lossless = %s WHERE track_id = %s", (lossless, track))

    def sync(category) -> int:
        """The master's records of `category` through the laptop's import gate."""
        client = sync_client.SyncClient(api_client=None, db_dsn=scratch_dsn)
        try:
            payload = sync_queries.PULL_HANDLERS[category](master, list(tracks.values()))
            return client._import_items(category, sync_client.answer_to(payload, set(tracks.values())))
        finally:
            client._close_conn()
    kinds = ("segments", "audio_features", "instruments")
    assert [sync(kind) for kind in kinds] == [5, 5, 5]

    # The laptop: the files the records were made of, one of them only as an MP3
    files = {"cd": "/music/cd.flac", "first": "/music/image.flac", "second": "/music/image.flac",
             "mp3": "/music/song.mp3", "better": "/music/better.mp3"}
    tempo = {("cd.flac", None): 101.0, ("image.flac", 0.0): 102.0, ("image.flac", 240.0): 103.0,
             ("song.mp3", None): 104.0}
    says = {("cd.flac", None): heard["cd"][0], ("image.flac", 0.0): heard["first"][0],
            ("image.flac", 240.0): heard["second"][0], ("song.mp3", None): _moved(heard["mp3"][0])}
    for name, path in files.items():
        file = _file(cur, tracks[name], path, lossless=path.endswith(".flac"))
        if "image" in path:
            start = 0 if name == "first" else 240
            cur.execute("UPDATE media_files SET cue_start_seconds = %s, cue_end_seconds = %s WHERE id = %s",
                        (start, start + 240, file))
    import provenance
    named = lambda path, start: (path.rsplit("/", 1)[-1], start)                                # noqa: E731
    monkeypatch.setattr(provenance, "chromaprint_file", lambda path, start, end: says[named(path, start)])
    monkeypatch.setattr(audio_analysis, "load_full_track_48k", lambda path, start, *a: tempo[named(path, start)])
    monkeypatch.setattr(audio_analysis.AudioAnalyzer, "features_from_array",
                        lambda self, audio, sr=48000: {**LOUD, **READ, "bpm": audio, "energy": 0.5})

    def read_and_give(path) -> int:
        one = node.make()
        one.begin()
        one.join()
        conn = psycopg2.connect(scratch_dsn)
        try:
            return readings.give(conn, path, {"pubkey": pub(LAPTOP), "username": "laptop"}, LAPTOP.sign)
        finally:
            conn.close()
    assert read_and_give(tmp_path / "f") == 4
    cur.execute("""SELECT count(*) FROM embeddings e JOIN analysis_sources s ON s.id = e.analysis_source_id
                     JOIN track_instruments i ON i.analysis_source_id = s.id
                     JOIN embedding_seals z ON z.embedding_id = e.id
                    WHERE s.imported AND z.unsigned = 0 AND i.author_pubkey = %s""", (pub(before),))
    assert cur.fetchone() == (5,)

    def rows(c) -> dict:
        c.execute("""SELECT t.title, af.bpm, af.key::text, af.analysis_version, af.energy, s.imported, af.author_pubkey
                       FROM audio_features af JOIN tracks t ON t.id = af.track_id
                       JOIN analysis_sources s ON s.id = af.analysis_source_id""")
        return {r[0]: r[1:] for r in c.fetchall()}
    came = (120.5, None, OLD, 0.25, True, pub(before))
    assert rows(cur)["better"] == came                              # the lossless copy's, never an MP3's

    taking = psycopg2.connect(master_dsn)
    assert readings.take(taking, tmp_path / "f", pub(LAPTOP)) == {
        "readings": 4, "by_print": 3, "by_track": 1, "left": 1}
    stage = psycopg2.connect(master_dsn, cursor_factory=psycopg2.extras.RealDictCursor)
    assert (sign_audio.sign(stage).signed, sign_audio.stamp(stage).stamped) == (4, 4)
    stage.close()
    # the master's own records: the laptop's key and tempo, its own loudness, its key of now
    assert rows(there) == {
        "cd": (101.0, "D", NEW, 0.25, False, pub(now)), "first": (102.0, "D", NEW, 0.25, False, pub(now)),
        "second": (103.0, "D", NEW, 0.25, False, pub(now)), "mp3": (104.0, "D", NEW, 0.25, False, pub(now)),
        "better": (120.5, None, OLD, 0.25, False, pub(before))}

    held, there_held = rows(cur), rows(there)
    assert sync("audio_features") == 0                              # the laptop's own stand against the master's
    assert read_and_give(tmp_path / "again") == 4
    assert readings.take(taking, tmp_path / "again", pub(LAPTOP)) == {
        "readings": 4, "by_print": 0, "by_track": 0, "left": 1}
    assert (rows(cur), rows(there)) == (held, there_held)
    taking.close()
    master.close()
