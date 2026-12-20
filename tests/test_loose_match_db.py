"""An artist's loose tracks bind their recordings one track at a time
(LOOSE-MATCH-1, B-445), on a real PostgreSQL built from the migrations, from
real FLAC files a scan reads (test_library_reread_db's fixtures): what the
cascade leaves of the loose tracks is the track layer's match and gates,
under an artist MBID the artist's own releases name; the bucket stays
ungrouped, no track id changes and a re-run writes nothing; a copy lifted
later takes the cascade's recordings and the loose binding goes, and a copy
the plan lifts is no residue; a guest's
track in another artist's loose tracks binds under the guest's pass; an
artist with loose tracks alone is the track layer's; and a node without the
dump asks MusicBrainz by MBID, through the queue, before it binds. Skipped
without a cluster or ffmpeg."""

import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("mutagen.flac")

from album_identity import LOOSE, LOOSE_NAME  # noqa: E402
from tests.test_library_reread_db import _clean, _flac, _scan, pytestmark, template  # noqa: E402,F401
from tests.test_loose_tracks_db import ARTIST_MBID, RG, TITLES, _copies, _track_ids, node  # noqa: E402,F401
from tests.test_scan_unreachable import cur, library  # noqa: E402,F401
from uuid_utils import album_uuid, artist_uuid, loose_album_uuid  # noqa: E402

LOOSE_TITLES = ("Stray", "Demo One", "Demo Two")
STRAY = "100e0000-0000-4000-8000-000000000001"


def _mbid() -> str:
    return str(uuid.uuid4())


def _album(template, library, artist="Artist", title="Album Title", titles=TITLES):
    """A tagged, numbered album of the artist's: never loose."""
    for n, t in enumerate(titles, 1):
        _flac(template, library / artist / title / f"{n:02d}.flac", t, artist, album=title, track=n)


def _loose(template, library, titles=LOOSE_TITLES, artist="Artist", folder="Artist"):
    for t in titles:
        _flac(template, library / folder / f"{t}.flac", t, artist)


class _Catalogue:
    """One artist's releases, as a slice delivers them and, where `mb` is
    given, as MusicBrainz's web service answers them."""

    def __init__(self, cur, gid, name, mb=None):
        from mb_fakes import Slice, credit
        self.s, self.mb, self.gid, self.name = Slice(cur), mb, gid, name
        self.credit = self.s.credit((self.s.artist(gid, name), name))
        if mb is not None:
            self.by = credit((name, gid))
            mb.artist(gid, name)

    def release(self, title, tracks, group=None, primary="Album"):
        """tracks: (title, length ms, recording)."""
        group, rel = group or _mbid(), _mbid()
        self.s.release(rel, title, self.s.release_group(group, title, self.credit, primary), self.credit, tracks)
        if self.mb is not None:
            self.mb.release_group(group, title, self.by, primary=primary)
            self.mb.release(rel, title, group, self.by,
                            [{"title": t, "length": ms, "recording": r} for t, ms, r in tracks])


def _artist_releases(c, mb=None, stray=(STRAY, 3000)):
    """Artist's album (TITLES, 3 s each, as the files) and the single
    "Stray"; the demos are on no release."""
    cat = _Catalogue(c, ARTIST_MBID, "Artist", mb)
    cat.release("Album Title", [(t, 3000, _mbid()) for t in TITLES], group=RG)
    cat.release("Stray", [("Stray", stray[1], stray[0])], primary="Single")
    return cat


def _apply(name="Artist"):
    from canon import content
    return content.apply_artist(str(artist_uuid(name)), name)


def _loose_bindings(cur):
    """[(title, the file's recording, the track's bindings)] of every file in
    a bucket, a binding as (recording, confidence, matcher version)."""
    cur.execute("""SELECT t.title, mf.recording_mbid::text,
                          coalesce(array_agg(ARRAY[tm.recording_mbid::text, tm.confidence::text,
                                                   tm.matcher_version::text] ORDER BY tm.recording_mbid)
                                   FILTER (WHERE tm.recording_mbid IS NOT NULL), '{}')
                     FROM media_files mf JOIN tracks t ON t.id = mf.track_id
                     JOIN album_variants av ON av.id = mf.album_variant_id
                     JOIN albums al ON al.id = av.album_id AND al.loose
                     LEFT JOIN track_mbids tm ON tm.track_id = mf.track_id
                    GROUP BY mf.id, t.title ORDER BY t.title""")
    return [(t, rec, [tuple(b) for b in bs]) for t, rec, bs in cur.fetchall()]


def _bucket(cur, name="Artist"):
    cur.execute("SELECT musicbrainz_id, mb_match_confidence, loose FROM albums WHERE id = %s",
                (str(loose_album_uuid(name)),))
    return cur.fetchone()


def _snapshot(cur):
    cur.execute("""SELECT (SELECT array_agg(ARRAY[file_path, coalesce(recording_mbid::text, '')]
                                            ORDER BY file_path) FROM media_files),
                          (SELECT array_agg(ARRAY[recording_mbid::text, track_id::text, confidence::text,
                                                  matcher_version::text] ORDER BY recording_mbid)
                             FROM track_mbids)""")
    return cur.fetchone()


def _bound(rec):
    from record_sig import MATCHER_VERSION
    return [(rec, "overlap_verified", str(MATCHER_VERSION))]


def test_a_loose_track_binds_its_recording_its_bucket_stays_ungrouped_and_a_rerun_writes_nothing(
        node, cur, library, template):
    _album(template, library)
    _loose(template, library)
    _scan()
    bucket = str(loose_album_uuid("Artist"))
    assert _copies(cur)["Music/Artist"] == (bucket, LOOSE_NAME, True, None, None, LOOSE, "Artist")
    with node.cursor() as c:
        _artist_releases(c)
    ids = _track_ids(cur)

    st = _apply()
    assert _loose_bindings(cur) == [("Demo One", None, []), ("Demo Two", None, []),
                                    ("Stray", STRAY, _bound(STRAY))]
    assert (st["loose_files"], st["loose_track_mbids"], st["lifted"]) == (1, 1, 0)
    assert _bucket(cur) == (None, None, True)
    assert _copies(cur)["Music/Artist"] == (bucket, LOOSE_NAME, True, None, None, LOOSE, "Artist")
    assert _track_ids(cur) == ids

    # the same plan again binds nothing new
    before = _snapshot(cur)
    st = _apply()
    assert (st["loose_files"], st["loose_track_mbids"], st["lifted"]) == (0, 0, 0)
    assert _snapshot(cur) == before


def test_loose_tracks_that_name_an_artist_his_releases_do_not_bind_nothing(node, cur, library, template):
    """Two loose tracks are a namesake's recordings, one is his: the track
    layer's dominant MBID is the namesake's, which none of his releases
    names — nothing binds. Without the namesake's files his own binds."""
    _album(template, library)
    _loose(template, library, LOOSE_TITLES + ("Other One", "Other Two", "Demo Three"))
    _scan()
    with node.cursor() as c:
        _artist_releases(c)
        _Catalogue(c, _mbid(), "Artist").release("Elsewhere", [("Other One", 3000, _mbid()),
                                                              ("Other Two", 3000, _mbid())])
    _apply()
    assert all(rec is None and not bs for _t, rec, bs in _loose_bindings(cur))

    cur.execute("DELETE FROM media_files WHERE file_path LIKE %s", ("%/Other %",))
    st = _apply()
    assert [b for b in _loose_bindings(cur) if b[1]] == [("Stray", STRAY, _bound(STRAY))]
    assert (st["loose_files"], st["loose_track_mbids"]) == (1, 1)


def test_a_copy_lifted_after_its_loose_binding_takes_the_cascade_s_recordings(node, cur, library, template):
    """The single's recording, 9 s longer than the file (the track layer's
    reach, not the cascade's strict one), binds the loose "Stray"; then the
    copy's own release arrives: the copy is lifted as that release, its
    files take the release's recordings, and the loose binding goes."""
    _album(template, library)
    _loose(template, library)
    _scan()
    single = _mbid()
    c = node.cursor()
    cat = _artist_releases(c, stray=(single, 12000))
    ids = _track_ids(cur)
    _apply()
    assert [b for b in _loose_bindings(cur) if b[1]] == [("Stray", single, _bound(single))]

    group, own = _mbid(), {t: _mbid() for t in LOOSE_TITLES}
    cat.release("Loose Ends", [(t, 3000, own[t]) for t in LOOSE_TITLES], group=group)
    st = _apply()
    assert st["lifted"] == 1 and st["loose_files"] == 0
    lifted = str(album_uuid("Artist", "Artist"))
    assert _copies(cur)["Music/Artist"][:4] == (lifted, "Artist", False, group)
    cur.execute("""SELECT t.title, mf.recording_mbid::text, array_agg(tm.recording_mbid::text)
                     FROM media_files mf JOIN tracks t ON t.id = mf.track_id
                     JOIN album_variants av ON av.id = mf.album_variant_id AND av.album_id = %s
                     JOIN track_mbids tm ON tm.track_id = mf.track_id
                    GROUP BY t.title, mf.recording_mbid ORDER BY t.title""", (lifted,))
    assert cur.fetchall() == [(t, own[t], [own[t]]) for t in sorted(LOOSE_TITLES)]
    cur.execute("SELECT count(*) FROM track_mbids WHERE recording_mbid = %s", (single,))
    assert cur.fetchone() == (0,)
    assert _track_ids(cur) == ids


def test_a_guest_s_track_in_another_artist_s_loose_tracks_binds_under_the_guest_s_releases(
        node, cur, library, template):
    """A remix by a guest among the host's loose files: the guest's pass
    binds it, behind his own album's MBID; the host's bucket stays his and
    ungrouped."""
    from canon import content
    guest = "51e60000-0000-4000-8000-000000000002"
    remix = "100e0000-0000-4000-8000-000000000002"
    _album(template, library, "Guest", "Guest Album", ("Arrival", "Departure", "Layover"))
    _loose(template, library, ("Host One", "Host Two"), artist="Host", folder="Host")
    _flac(template, library / "Host" / "Visit (Host Remix).flac", "Visit (Host Remix)", "Guest")
    _scan()
    bucket = str(loose_album_uuid("Host"))
    assert _copies(cur)["Music/Host"][0] == bucket
    with node.cursor() as c:
        cat = _Catalogue(c, guest, "Guest")
        cat.release("Guest Album", [(t, 3000, _mbid()) for t in ("Arrival", "Departure", "Layover")])
        cat.release("Visit", [("Visit (Host Remix)", 3000, remix)], primary="Single")
    ids = _track_ids(cur)

    assert content.canonicalize_pending()["errors"] == 0
    assert _loose_bindings(cur) == [("Host One", None, []), ("Host Two", None, []),
                                    ("Visit (Host Remix)", remix, _bound(remix))]
    assert _bucket(cur, "Host") == (None, None, True)
    cur.execute("SELECT artist_id::text FROM album_artists WHERE album_id = %s AND role = 'primary'", (bucket,))
    assert cur.fetchall() == [(str(artist_uuid("Host")),)]
    assert _track_ids(cur) == ids


def test_a_copy_the_plan_lifts_is_no_loose_residue_and_its_lift_vouches_for_the_rest(node, cur, library, template):
    """Loose tracks alone, one copy of them a release ("Artist", self-titled,
    in [TR24]) and the other a single and demos — the bucket as a whole
    verifies nothing: the artist is no track layer's, for the plan lifts the
    release; its tracks are the cascade's, never the residue's, and the
    lift's MBID vouches for the single the other copy holds."""
    from canon import content
    pair = TITLES[:2]
    for t in pair:
        _flac(template, library / "Artist" / "[TR24]" / f"{t}.flac", t, "Artist")
    _loose(template, library, LOOSE_TITLES + ("Demo Three",))
    _scan()
    bucket = str(loose_album_uuid("Artist"))
    assert {v[0] for v in _copies(cur).values()} == {bucket}
    group, own = _mbid(), {t: _mbid() for t in pair}
    with node.cursor() as c:
        cat = _Catalogue(c, ARTIST_MBID, "Artist")
        cat.release("Artist", [(t, 3000, own[t]) for t in pair], group=group)
        cat.release("Stray", [("Stray", 3000, STRAY)], primary="Single")
    plan = content.resolve_artist(str(artist_uuid("Artist")), "Artist")
    ids = _track_ids(cur)

    assert content.canonicalize_pending()["track_only"] == 0
    lifted = str(album_uuid("Artist", "Artist"))
    copies = _copies(cur)
    assert copies["Artist/[TR24]"][:4] == (lifted, "Artist", False, group)
    assert copies["Music/Artist"][:4] == (bucket, LOOSE_NAME, True, None)
    assert _loose_bindings(cur) == [("Demo One", None, []), ("Demo Three", None, []), ("Demo Two", None, []),
                                    ("Stray", STRAY, _bound(STRAY))]
    cur.execute("""SELECT t.title, mf.recording_mbid::text FROM media_files mf JOIN tracks t ON t.id = mf.track_id
                     JOIN album_variants av ON av.id = mf.album_variant_id AND av.album_id = %s
                    ORDER BY 1""", (lifted,))
    assert cur.fetchall() == [(t, own[t]) for t in sorted(pair)]
    cur.execute("SELECT title, id::text FROM tracks")
    by_id = {i: t for t, i in cur.fetchall()}
    assert [by_id[h["track_id"]] for h in plan["loose"]["hits"]] == ["Stray"]
    assert _track_ids(cur) == ids


def test_an_artist_with_loose_tracks_alone_is_the_track_layer_s(node, cur, library, template):
    """No release of his own here, only loose tracks no pass verifies: the
    track layer binds what it can (a lone exact hit) and the artist's MBID,
    and his name and bucket stay."""
    from canon import content
    _loose(template, library)
    _scan()
    with node.cursor() as c:
        _Catalogue(c, ARTIST_MBID, "Artist").release("Stray", [("Stray", 3000, STRAY)], primary="Single")
    ids = _track_ids(cur)

    assert content.canonicalize_pending()["track_only"] == 1
    assert _loose_bindings(cur) == [("Demo One", None, []), ("Demo Two", None, []),
                                    ("Stray", STRAY, _bound(STRAY))]
    cur.execute("SELECT a.name, am.mbid::text FROM artists a JOIN artist_mbids am ON am.artist_id = a.id")
    assert cur.fetchall() == [("Artist", ARTIST_MBID)]
    assert _bucket(cur) == (None, None, True)
    assert _track_ids(cur) == ids


# -- a node fed by slices, without the dump ------------------------------------

@pytest.fixture
def fed(cur, library, scratch_dsn, monkeypatch):
    import mb_answers
    import mb_fakes
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    monkeypatch.setattr(mb_answers, "_wakers", {})
    _clean(cur)
    yield conn
    conn.close()
    pool.closeall()
    engine.dispose()


def test_a_node_without_the_dump_asks_by_mbid_through_the_queue_before_it_binds(fed, cur, library, template,
                                                                                 monkeypatch):
    """The slice's evidence is re-made on MusicBrainz's answers, as the track
    layer's is (the artist's name, then the hit's recording): a pass binds
    nothing of the loose tracks while an answer is missing and asks nothing
    itself — its asks are queued by MBID, and the artist is left unstamped
    for the answers to bring back; once the queue is answered the loose
    track binds."""
    from canon import content
    from mb_fakes import FakeMusicBrainz, drain
    mb = FakeMusicBrainz().install(monkeypatch)
    _album(template, library)
    _loose(template, library)
    _scan()
    with fed.cursor() as c:
        _artist_releases(c, mb)

    assert content.canonicalize_pending()["errors"] == 0
    assert all(rec is None and not bs for _t, rec, bs in _loose_bindings(cur))
    assert mb.asked == []
    cur.execute("SELECT kind::text, mbid::text FROM mbws_queue")
    assert ("artist", ARTIST_MBID) in cur.fetchall()

    # the artist answered: the hit's recording is asked, and the artist waits
    drain()
    content.canonicalize_pending()
    assert all(rec is None and not bs for _t, rec, bs in _loose_bindings(cur))
    cur.execute("SELECT kind::text, mbid::text FROM mbws_queue")
    assert ("recording", STRAY) in cur.fetchall()
    cur.execute("SELECT last_mb_sync FROM artists WHERE id = %s", (str(artist_uuid("Artist")),))
    assert cur.fetchone() == (None,)

    for _ in range(6):
        drain()
        st = content.canonicalize_pending()
        if not st["waiting"]:
            break
    assert st["waiting"] == 0
    assert _loose_bindings(cur) == [("Demo One", None, []), ("Demo Two", None, []),
                                    ("Stray", STRAY, _bound(STRAY))]
    assert ("recording", STRAY) in mb.asked
    assert all(uuid.UUID(m) for _kind, m in mb.asked)
    assert _bucket(cur) == (None, None, True)


COMPOUND = "Jeff Golub & Brian Augur"


def test_a_split_compound_s_loose_track_is_asked_by_its_member_s_name(fed, cur, library, template,
                                                                      monkeypatch):
    """A compound the reading keeps whole ("Brian Augur" is no artist), whose
    recordings carry MusicBrainz's credit of two — the second credited under
    that spelling — is split by the content and bound by its own plan; its
    loose track binds under the member's MBID, asked of MusicBrainz by the
    member's name (CANON-WITH-1). The row's name reached him through the
    slice's alias, which MusicBrainz's own answer does not hold: asked by it,
    the pair would be refuted for good and the track never bound."""
    from canon import content
    from mb_fakes import FakeMusicBrainz, Slice, drain
    mb = FakeMusicBrainz().install(monkeypatch)
    jeff, brian, group, release, stray = (_mbid() for _ in range(5))
    recs = [_mbid() for _ in TITLES]
    _album(template, library, artist=COMPOUND)
    _loose(template, library, artist=COMPOUND, folder=COMPOUND)
    _scan()
    with fed.cursor() as c:
        s = Slice(c)
        duo = s.credit((s.artist(jeff, "Jeff Golub", aliases=(COMPOUND,)), "Jeff Golub"),
                       (s.artist(brian, "Brian Auger"), "Brian Augur"))
        s.release(release, "Album Title", s.release_group(group, "Album Title", duo), duo,
                  [(t, 3000, r) for t, r in zip(TITLES, recs)])
        s.release(_mbid(), "Stray", s.release_group(_mbid(), "Stray", duo, "Single"), duo,
                  [("Stray", 3000, stray)])
    by = [{"name": "Jeff Golub", "joinphrase": " & ", "artist": {"id": jeff, "name": "Jeff Golub"}},
          {"name": "Brian Augur", "joinphrase": "", "artist": {"id": brian, "name": "Brian Auger"}}]
    mb.artist(jeff, "Jeff Golub")
    mb.artist(brian, "Brian Auger")
    mb.release_group(group, "Album Title", by)
    mb.release(release, "Album Title", group, by,
               [{"title": t, "length": 3000, "recording": r} for t, r in zip(TITLES, recs)])
    mb.recording(stray, "Stray", 3000, by)

    for _ in range(8):
        st = content.canonicalize_pending()
        if not st["waiting"]:
            break
        drain()
    assert st["waiting"] == 0
    compound = str(artist_uuid(COMPOUND))
    cur.execute("SELECT artist_type::text, verification_status::text FROM artists WHERE id = %s", (compound,))
    assert cur.fetchone() == ("collaboration", "verified_collab")
    cur.execute("SELECT mbid::text FROM mb_refuted_bindings WHERE artist_id = %s", (compound,))
    assert cur.fetchall() == []
    assert _loose_bindings(cur) == [("Demo One", None, []), ("Demo Two", None, []),
                                    ("Stray", stray, _bound(stray))]
