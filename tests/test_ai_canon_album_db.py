"""The AI canon's album tier (AI-CANON-ALBUM, backend/canon/ai_album.py): an
album the residue's rule left with candidates in hand is shown to the model
with its files and the candidates the rule's own SQL found; a pick binds
only where it is one of those candidates as the files and MusicBrainz's rows
stand at the bind, only at the level the run applies, as the AI's
('ai'): display-only — a group no id, stamp, export, carry or derived row
reads, which a deterministic tier's sure verdict replaces (the cascade's
with one it verifies) and nothing clears.

On a real PostgreSQL built from the migrations, MusicBrainz's rows as a dump
or a slice holds them (mb_fakes.Slice), MusicBrainz's answers faked, the
model a stub that records its prompt and answers as told."""

import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import mb_fakes  # noqa: E402
from mb_fakes import FakeMusicBrainz, credit, drain  # noqa: E402
from tests.test_canon_residue_db import (REICH, SIX, SIX_FILES, _asked, _dump_node, _group,  # noqa: E402
                                         _group_of, _quiet_import, _quiet_trigger, _reich, _residue)


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    import library_root
    from sqlalchemy.orm import sessionmaker
    from canon import ai_album, ai_canon
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    monkeypatch.setattr(ai_canon, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(ai_album, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(ai_canon, "_provider",
                        lambda: SimpleNamespace(name="anthropic", models=lambda: ["claude-opus"]))
    monkeypatch.setattr(library_root, "paths", lambda: ["/music"])
    fake = FakeMusicBrainz().install(monkeypatch)
    yield conn, fake
    conn.close()
    pool.closeall()
    engine.dispose()


def _model(monkeypatch, *answers):
    """The model: each call records its prompt and answers the next of
    `answers` — (pick, level), or a callable run first that returns one; a
    call past them fails the test."""
    from canon import ai_album
    prompts, queue = [], list(answers)

    def ask(text, model, provider):
        prompts.append(text)
        assert queue, "the model was asked again"
        a = queue.pop(0)
        pick, conf = a() if callable(a) else a
        return [{"n": 1, "pick": pick, "conf": conf, "why": "the folder names it"}]

    monkeypatch.setattr(ai_album, "ask", ask)
    return prompts


def _run(**kw):
    """A run of the AI canon: its last event's totals and the rows it listed."""
    from canon import ai_canon
    final, items = {}, []
    for ev in ai_canon.ai_canonize_stream(**kw):
        items += ev.get("items") or []
        if ev.get("event") == "done":
            final = ev
    return final, items


def _lantern(cur, dump=True):
    """An album of six positions four of which a studio group of another
    title carries, with a song the album has not: the rule abstains
    (weak_content). (artist, album, group, release, recordings)."""
    if dump:
        _dump_node(cur)
    lib, album, s, c = _reich(cur, title="Lantern Nine", files=SIX_FILES, titles=SIX)
    rg, rel, recs = _group(s, cur, "Quiet Harbour", c, (0, 0, 0, 0, None, None, 0 if dump else None),
                           files=(*SIX_FILES, 300.0), titles=(*SIX, "Harbour Lights"))
    return lib, album, rg, rel, recs


def _memo(cur, album):
    cur.execute("SELECT kind::text, conf::text, mbid::text FROM ai_album_abstentions WHERE album_id = %s",
                (album,))
    return cur.fetchone()


def test_an_album_the_rule_left_binds_as_the_ais_when_the_model_is_sure(node, monkeypatch):
    conn, _fake = node
    with conn.cursor() as cur:
        lib, album, rg, _rel, _recs = _lantern(cur)
    st = _residue()
    assert (st["abstained"], st["abstained_albums"]) == ({"weak_content": 1}, [album])
    prompts = _model(monkeypatch, (rg, "high"))

    final, items = _run()

    assert final["canonized"] == 1
    (prompt,) = prompts
    assert "«Lantern Nine» by Steve Reich — 6 positions" in prompt
    assert "folder: Steve Reich/Lantern Nine" in prompt                 # under the library folder, never the path
    assert f"GID={rg} «Quiet Harbour»" in prompt
    assert "your positions on it: 1→1 0.0s; 2→2 0.0s; 3→3 0.0s; 4→4 0.0s; 5→—; 6→—" in prompt
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (rg, "ai")
        assert _memo(cur, album) is None
        # the group alone: the rule's abstention on the album as it is stays,
        # no album artist's MBID, no copy's release
        assert _asked(cur, album)[0] == "weak_content"
        cur.execute("SELECT mbid FROM album_artists WHERE album_id = %s", (album,))
        assert cur.fetchone() == (None,)
        cur.execute("SELECT release_mbid FROM album_variants WHERE album_id = %s", (album,))
        assert cur.fetchone() == (None,)
    (row,) = items
    assert (row["kind"], row["verdict"], row["from"], row["to"], row["gid"], row["conf"]) == (
        "album", "canonized", "Lantern Nine", "Quiet Harbour", rg, "high")
    assert row["candidates"][0]["fits"] == 4 and row["candidates"][0]["of"] == 6
    # decided: a second run asks nothing and binds nothing; the residue reads
    # the album again only when it changes, and its abstention then wakes no
    # AI run — the album has the AI's group
    assert _run()[0]["canonized"] == 0
    assert _residue()["asked"] == 0
    with conn.cursor() as cur:
        cur.execute("""UPDATE media_files mf SET duration_seconds = duration_seconds + 0.5
                         FROM album_variants av WHERE av.id = mf.album_variant_id AND av.album_id = %s
                          AND mf.track_number = 1""", (album,))
    st = _residue()
    assert (st["asked"], st["abstained"], st["abstained_albums"]) == (1, {"weak_content": 1}, [])
    assert _run()[0]["canonized"] == 0
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (rg, "ai")


def test_a_pick_the_files_no_longer_fit_at_the_bind_is_refused(node, monkeypatch):
    """The guard is made again in the bind's transaction from the files and
    MusicBrainz's rows as they are then: a release whose lengths moved while
    the model thought fits nothing, and the pick binds nothing."""
    conn, _fake = node
    with conn.cursor() as cur:
        _lib, album, rg, rel, _recs = _lantern(cur)
    _residue()

    def moved():
        with conn.cursor() as cur:
            cur.execute("""UPDATE mb_track mt SET length = mt.length + 60000 FROM mb_medium md, mb_release r
                            WHERE md.id = mt.medium AND r.id = md.release AND r.gid = %s""", (rel,))
        return rg, "high"

    _model(monkeypatch, moved)
    final, items = _run()
    assert (final["canonized"], final["guard_rejected"]) == (0, 1)
    assert items[0]["verdict"] == "guard-rejected"
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None)
        assert _memo(cur, album) == ("guard", "high", rg)


def test_a_group_named_like_the_album_that_fits_too_little_is_never_bound(node, monkeypatch):
    """The rule deferred to a group of the album's own title that fits none
    of it (titled_group): it is shown apart, with no GID, and a pick of it —
    a GID the model knew from elsewhere — is refused."""
    conn, _fake = node
    titles = tuple(f"Song {i}" for i in range(1, 7))
    files = (200.0, 210.0, 220.0, 230.0, 240.0, 250.0)
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur, title="Forever and Ever", files=files, titles=titles)
        titled, _rel, _recs = _group(s, cur, "Forever and Ever", c, (60000,) * 6, files=files, titles=titles)
        other, _rel, _recs = _group(s, cur, "Love Is Blue", c, (0,) * 6, files=files, titles=titles)
    assert _residue()["abstained"] == {"titled_group": 1}
    prompts = _model(monkeypatch, (titled, "high"))
    final, items = _run()
    assert (final["canonized"], final["guard_rejected"]) == (0, 1)
    assert f"GID={other}" in prompts[0] and titled not in prompts[0]
    assert "named like the album, but cannot be picked" in prompts[0]
    assert (items[0]["verdict"], items[0]["gid"]) == ("guard-rejected", titled)
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None)


def test_a_group_the_owner_refused_is_not_shown_even_as_named_like_the_album(node, monkeypatch):
    """A group he said the album is not is shown neither as a candidate nor
    apart as the group named like the album."""
    conn, _fake = node
    titles = tuple(f"Song {i}" for i in range(1, 7))
    files = (200.0, 210.0, 220.0, 230.0, 240.0, 250.0)
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur, title="Forever and Ever", files=files, titles=titles)
        titled, _rel, _recs = _group(s, cur, "Forever and Ever", c, (60000,) * 6, files=files, titles=titles)
        other, _rel, _recs = _group(s, cur, "Love Is Blue", c, (0,) * 6, files=files, titles=titles)
        cur.execute("INSERT INTO ai_album_refusals (album_id, mbid) VALUES (%s, %s)", (album, titled))
    _residue()
    prompts = _model(monkeypatch, (other, "med"))
    _run()
    assert f"GID={other}" in prompts[0] and "named like the album" not in prompts[0]


def test_what_the_owner_says_of_an_album_while_the_model_thinks_stands(node, monkeypatch):
    """The landing reads his words under the run's lock: a group he said
    the album is not while the model thought is never bound, at high too;
    an album whose pick he applied meanwhile keeps his yes, no other
    answer written over it."""
    from canon import ai_album
    from db_pool import db_execute
    conn, _fake = node
    with conn.cursor() as cur:
        _lib, album, rg, _rel, _recs = _lantern(cur)
    _residue()
    _model(monkeypatch, (rg, "med"),
           lambda: (ai_album._approve(album, rg), ("SKIP", "low"))[1],
           lambda: (ai_album.refuse_pick(album, rg), (rg, "high"))[1])
    _run()
    db_execute("UPDATE ai_album_abstentions SET digest = 'what it was shown before'")

    assert _run()[0]["skipped"] == 1
    with conn.cursor() as cur:
        assert _memo(cur, album) == ("unsure", "med", rg) and _approved(cur, album)
    ai_album.undo_apply(album, rg)
    db_execute("UPDATE ai_album_abstentions SET digest = 'what it was shown before'")

    final, _items = _run()

    assert (final["canonized"], final["skipped"]) == (0, 1)
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None) and _memo(cur, album) == ("refused", "high", rg)
    ai_album.undo_refuse(album, rg)                 # asked again since: its answer stands
    with conn.cursor() as cur:
        assert _memo(cur, album) == ("refused", "high", rg)
    assert _listed() == []


def test_a_gid_never_offered_binds_nothing_and_is_remembered_as_a_skip(node, monkeypatch):
    conn, _fake = node
    with conn.cursor() as cur:
        _lib, album, _rg, _rel, _recs = _lantern(cur)
    _residue()
    _model(monkeypatch, (str(uuid.uuid4()), "high"))
    final, items = _run()
    assert (final["canonized"], final["skipped"], items) == (0, 1, [])
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None)
        assert _memo(cur, album)[0] == "skip"


def test_a_compilation_the_rule_would_not_take_whole_is_the_models(node, monkeypatch):
    """comp_partial: a best-of of the album's title carrying three of its
    four positions, which are its whole release — the rule binds a
    compilation only when it is the album whole; the model may."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur, title="Greatest Hits")
        rg, _rel, _recs = _group(s, cur, "Greatest Hits", c, (0, 0, 0, None), secondary=("Compilation",))
    assert _residue()["abstained"] == {"comp_partial": 1}
    prompts = _model(monkeypatch, (rg, "high"))
    assert _run()[0]["canonized"] == 1 and len(prompts) == 1
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (rg, "ai")


def test_a_compilation_the_album_became_too_small_a_part_of_at_the_bind_is_refused(node, monkeypatch):
    """The compilation's floor is the bind's too: a best-of that grew while
    the model thought — the album three of its twelve tracks — binds
    nothing."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur, title="Greatest Hits")
        rg, rel, _recs = _group(s, cur, "Greatest Hits", c, (0, 0, 0, None), secondary=("Compilation",))
    _residue()

    def grown():
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO mb_track (id, gid, recording, medium, position, number, name,
                                                 artist_credit, length)
                           SELECT (SELECT max(id) FROM mb_track) + n, gen_random_uuid(), mt.recording,
                                  mt.medium, 10 + n, (10 + n)::text, 'Bonus ' || n, mt.artist_credit,
                                  900000 + n
                             FROM mb_track mt JOIN mb_medium md ON md.id = mt.medium
                             JOIN mb_release r ON r.id = md.release,
                                  generate_series(1, 9) n
                            WHERE r.gid = %s AND mt.position = 1""", (rel,))
        return rg, "high"

    _model(monkeypatch, grown)
    final, items = _run()
    assert (final["canonized"], final["guard_rejected"]) == (0, 1)
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None)


def test_one_album_whose_context_fails_costs_the_others_nothing(node, monkeypatch):
    """Per-album isolation: the chunk read together fails on one album, is
    read again one album at a time, and the other is asked."""
    from canon import ai_album
    conn, _fake = node
    with conn.cursor() as cur:
        lib, album, rg, _rel, _recs = _lantern(cur)
        other = lib.album("Other Rooms", list(zip(SIX, SIX_FILES)))
    _residue()
    real = ai_album._item

    def item(al, *a, **kw):
        if al["album_id"] == other:
            raise ValueError("a position MusicBrainz left without a number")
        return real(al, *a, **kw)

    monkeypatch.setattr(ai_album, "_item", item)
    prompts = _model(monkeypatch, (rg, "high"))
    final, _items = _run()
    assert (final["canonized"], final["errors"], len(prompts)) == (1, 1, 1)
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (rg, "ai")


def _listed():
    from canon import ai_canon
    return [p["album_id"] for p in ai_canon.not_sure_picks() if p["kind"] == "album"]


def test_a_pick_not_sure_of_is_listed_only_while_a_run_would_take_its_album(node):
    """The "Not sure" list holds what a run would take: an album the
    residue has since left to no tier is no run's."""
    from canon import ai_album
    conn, _fake = node
    with conn.cursor() as cur:
        _lib, album, rg, _rel, _recs = _lantern(cur)
    _residue()
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO ai_album_abstentions (album_id, digest, kind, conf, mbid)
                       VALUES (%s, 'x', 'unsure', 'med', %s)""", (album, rg))
    assert _listed() == [album]
    with conn.cursor() as cur:
        cur.execute("UPDATE album_residue_asked SET reason = 'no_fit' WHERE album_id = %s", (album,))
    assert _listed() == []


def test_an_album_its_files_say_is_still_arriving_is_not_asked(node, monkeypatch):
    """Its files declare eight tracks and six are here: the tier waits for
    the rest — nor does the "Not sure" list show it."""
    from canon import ai_album
    conn, _fake = node
    with conn.cursor() as cur:
        _lib, album, rg, _rel, _recs = _lantern(cur)
    _residue()
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO ai_album_abstentions (album_id, digest, kind, conf, mbid)
                       VALUES (%s, 'x', 'unsure', 'med', %s)""", (album, rg))
    assert [a["album_id"] for a in ai_album.todo()] == [album] and _listed() == [album]
    with conn.cursor() as cur:
        cur.execute("""UPDATE media_files SET track_total = 8 WHERE album_variant_id IN
                         (SELECT id FROM album_variants WHERE album_id = %s)""", (album,))
    assert ai_album.todo() == [] and _listed() == []
    _model(monkeypatch)
    assert _run()[0]["canonized"] == 0


def test_a_compilation_the_album_is_a_small_part_of_is_never_offered(node, monkeypatch):
    """A best-of whose twenty tracks carry the four positions a studio group
    also carries: the studio group is offered, the best-of never — the album
    is too small a part of it — and a pick of it binds nothing."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur, title="Lantern Nine", files=SIX_FILES, titles=SIX)
        rg, _rel, recs = _group(s, cur, "Quiet Harbour", c, (0, 0, 0, 0, None, None),
                                files=SIX_FILES, titles=SIX)
        comp = str(uuid.uuid4())
        g = s.release_group(comp, "Best Of", c)
        cur.execute("INSERT INTO mb_release_group_secondary_type (id, name) VALUES "
                    "((SELECT coalesce(max(id), 0) + 1 FROM mb_release_group_secondary_type), 'Compilation') "
                    "ON CONFLICT DO NOTHING")
        cur.execute("INSERT INTO mb_release_group_secondary_type_join (release_group, secondary_type) "
                    "SELECT %s, id FROM mb_release_group_secondary_type WHERE name = 'Compilation'", (g,))
        s.release(str(uuid.uuid4()), "Best Of", g, c,
                  [(t, round(f * 1000), r) for t, f, r in zip(SIX[:4], SIX_FILES[:4], recs[:4])]
                  + [(f"Other {i}", 180000 + 1000 * i, str(uuid.uuid4())) for i in range(16)])
    assert _residue()["abstained"] == {"weak_content": 1}
    prompts = _model(monkeypatch, (comp, "high"))
    final, _items = _run()
    assert f"GID={rg}" in prompts[0] and comp not in prompts[0]
    assert (final["canonized"], final["skipped"]) == (0, 1)
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None)


def _approved(cur, album):
    cur.execute("SELECT approved_at IS NOT NULL FROM ai_album_abstentions WHERE album_id = %s", (album,))
    return cur.fetchone()[0]


def test_only_a_sure_pick_binds_and_a_fairly_sure_one_waits_for_the_owners_apply(node, monkeypatch):
    """A run binds high only; a med pick waits on the "Not sure" list with
    whose album it is, and the owner's Apply is the tier's bind, his — the
    guard made again, no model asked, the memo's row kept as what he
    applied. His Undo clears the AI's group and puts the row back."""
    from canon import ai_album, ai_canon
    conn, _fake = node
    with conn.cursor() as cur:
        _lib, album, rg, _rel, _recs = _lantern(cur)
    _residue()
    _model(monkeypatch, (rg, "med"))
    final, items = _run()
    assert (final["canonized"], final["unsure"]) == (0, 1)
    assert (items[0]["verdict"], items[0]["conf"]) == ("unsure", "med")
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None)
        assert _memo(cur, album) == ("unsure", "med", rg)
    assert _run()[0]["canonized"] == 0                       # remembered: not asked again, not applied
    (p,) = ai_canon.not_sure_picks()
    assert {k: p[k] for k in ("kind", "album_id", "name", "artist", "mbid", "to", "conf", "approved", "wait")} == {
        "kind": "album", "album_id": album, "name": "Lantern Nine", "artist": "Steve Reich", "mbid": rg,
        "to": "Quiet Harbour", "conf": "med", "approved": False, "wait": "answers"}

    assert ai_album.apply_pick(album, rg) == {"outcome": "applied"}

    with conn.cursor() as cur:
        assert _group_of(cur, album) == (rg, "ai")
        assert _memo(cur, album) == ("unsure", "med", rg) and _approved(cur, album)
    assert ai_canon.not_sure_picks() == []
    assert ai_album.apply_pick(album, rg) == {"outcome": "applied"}      # a second tap

    ai_album.undo_apply(album, rg)

    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None) and not _approved(cur, album)
    assert _listed() == [album]

    # his yes landed before the list was drawn again, and he says Not this
    # one on the row: the bind is cleared and the row refused; its Undo
    # puts the row back, his yes gone
    ai_album.apply_pick(album, rg)
    ai_album.refuse_pick(album, rg)
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None) and _memo(cur, album) == ("refused", "med", rg)
    ai_album.undo_refuse(album, rg)
    with conn.cursor() as cur:
        assert _memo(cur, album) == ("unsure", "med", rg) and not _approved(cur, album)
    assert _listed() == [album]


def test_an_apply_on_a_group_a_run_bound_first_offers_no_undo_and_not_this_one_unbinds(node, monkeypatch):
    """The list was drawn before a run bound the same group: his Apply
    stands applied with nothing of his to undo. His Not this one on the
    row clears the AI's bind of it and keeps the group against the album."""
    from canon import ai_album
    conn, _fake = node
    with conn.cursor() as cur:
        _lib, album, rg, _rel, _recs = _lantern(cur)
    _residue()
    _model(monkeypatch, (rg, "high"))
    _run()

    assert ai_album.apply_pick(album, rg) == {"outcome": "applied", "undo": False}
    ai_album.refuse_pick(album, rg)

    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None)
        cur.execute("SELECT mbid::text, turned FROM ai_album_refusals WHERE album_id = %s", (album,))
        assert cur.fetchall() == [(rg, None)]


def test_an_apply_the_files_no_longer_fit_binds_nothing_and_says_so(node, monkeypatch):
    """The guard is made again at his Apply: a group the files no longer
    fit is refuted — kept as a run keeps a guarded pick, off the list."""
    from canon import ai_album
    conn, _fake = node
    with conn.cursor() as cur:
        _lib, album, rg, _rel, _recs = _lantern(cur)
    _residue()
    _model(monkeypatch, (rg, "med"))
    _run()
    with conn.cursor() as cur:
        cur.execute("""UPDATE media_files mf SET duration_seconds = duration_seconds + 30 FROM album_variants av
                        WHERE av.id = mf.album_variant_id AND av.album_id = %s""", (album,))

    assert ai_album.apply_pick(album, rg) == {"outcome": "refuted"}

    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None) and _memo(cur, album) == ("guard", "med", rg)
    assert _listed() == []


def test_not_this_one_leaves_the_group_out_of_what_the_model_is_shown(node, monkeypatch):
    """Not this one on an album keeps the group against it: the list drops
    it, and the model, asked again, is shown the album without it — its
    other pick is the list's then. Undo puts the group back."""
    from canon import ai_album
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        lib, album, s, c = _reich(cur, title="Lantern Nine", files=SIX_FILES, titles=SIX)
        rg, _rel, recs = _group(s, cur, "Quiet Harbour", c, (0, 0, 0, 0, None, None), files=SIX_FILES, titles=SIX)
        rg2, _rel2, _ = _group(s, cur, "Quiet Harbour Revisited", c, (0, 0, 0, 0, None, None),
                               files=SIX_FILES, titles=SIX, recs=recs)
    assert _residue()["abstained"]
    prompts = _model(monkeypatch, (rg, "med"), (rg2, "med"))
    _run()

    assert ai_album.refuse_pick(album, rg) == {"artists": [lib.id], "undo": True}
    assert _listed() == []
    ai_album.undo_refuse(album, rg)
    assert _listed() == [album]
    ai_album.refuse_pick(album, rg)
    final, _items = _run()

    assert (final["unsure"], len(prompts)) == (1, 2)
    assert f"GID={rg}" in prompts[0] and f"GID={rg}" not in prompts[1] and f"GID={rg2}" in prompts[1]
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None) and _memo(cur, album) == ("unsure", "med", rg2)
    assert _listed() == [album]


def test_a_pick_far_from_sure_is_never_applied(node, monkeypatch):
    conn, _fake = node
    with conn.cursor() as cur:
        _lib, album, rg, _rel, _recs = _lantern(cur)
    _residue()
    _model(monkeypatch, (rg, "low"))
    assert _run()[0]["unsure"] == 1
    assert _run()[0]["canonized"] == 0
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None)
        assert _memo(cur, album) == ("unsure", "low", rg)


def test_an_undecided_album_is_asked_again_only_when_what_it_is_shown_changes(node, monkeypatch):
    conn, _fake = node
    with conn.cursor() as cur:
        lib, album, rg, _rel, _recs = _lantern(cur)
    _residue()
    prompts = _model(monkeypatch, ("SKIP", "low"), (rg, "high"))
    assert _run()[0]["skipped"] == 1
    assert _run()[0]["skipped"] == 0 and len(prompts) == 1
    with conn.cursor() as cur:                                # a file is longer now
        cur.execute("""UPDATE media_files mf SET duration_seconds = 251.0 FROM album_variants av
                        WHERE av.id = mf.album_variant_id AND av.album_id = %s AND mf.track_number = 6""",
                    (album,))
    assert _run()[0]["canonized"] == 1 and len(prompts) == 2


def test_the_cascade_replaces_an_ai_group_only_with_one_it_verifies_and_never_clears_it(node, monkeypatch):
    """Q1's condition: a cascade pass over an album the AI bound, whose plan
    finds no group for it, leaves the AI's group — and the album's own title
    and row: a title renamed after the group would corroborate it by name in
    the next resolve — and the AI asks nothing again; a plan that verifies a
    group, the AI's own included, makes it the cascade's."""
    from canon import ai_album, content
    conn, _fake = node
    with conn.cursor() as cur:
        lib, album, rg, _rel, recs = _lantern(cur)
    # the residue's shape: the cascade's resolve, by the artist's name, finds
    # no MusicBrainz artist (a name spelt otherwise); the residue reads the
    # MBID the artist is bound to
    with monkeypatch.context() as m:
        m.setattr(content, "_candidates", lambda name: [])
        content.canonicalize_pending(artist_ids=[lib.id])
        with conn.cursor() as cur:
            assert _group_of(cur, album) == (None, None)
        assert _residue()["abstained"] == {"weak_content": 1}
        prompts = _model(monkeypatch, (rg, "high"))
        assert (_run()[0]["canonized"], len(prompts)) == (1, 1)

        content.canonicalize_pending(artist_ids=[lib.id])      # the cascade's own pass over the artist
        with conn.cursor() as cur:
            assert _group_of(cur, album) == (rg, "ai")
            cur.execute("SELECT title FROM albums WHERE id = %s", (album,))
            assert cur.fetchone() == ("Lantern Nine",)
        assert ai_album.todo() == []
        assert _run()[0]["canonized"] == 0                     # the model is not asked

    # the resolve finding the artist: four songs of six give no other name
    # (CANON-FLOOR-1), and a release of the group with all of them does
    content.canonicalize_pending(artist_ids=[lib.id])
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (rg, "ai")
        cur.execute("SELECT id, artist_credit FROM mb_release_group WHERE gid = %s", (rg,))
        mb_fakes.Slice(cur).release(str(uuid.uuid4()), "Quiet Harbour", *cur.fetchone(),
                                    [(t, round(f * 1000), r) for t, f, r in zip(SIX, SIX_FILES, recs)])
    content.canonicalize_pending(artist_ids=[lib.id])
    with conn.cursor() as cur:
        cur.execute("SELECT a.id::text FROM albums a JOIN album_artists aa ON aa.album_id = a.id "
                    "WHERE aa.artist_id = %s", (lib.id,))
        (album,), = cur.fetchall()
        assert _group_of(cur, album) == (rg, "overlap_verified")
        cur.execute("UPDATE albums SET mb_match_confidence = 'ai' WHERE id = %s", (album,))

    def plan(group):
        return {"albums": [{"album_id": album, "verified": True, "rg_mbid": group, "held_rg": None,
                            "release_mbid": None, "artist_mbid": None, "recordings": {}}],
                "artist_mbids": []}

    content.apply_artist(lib.id, "Steve Reich", plan(None))     # verified, no group: never NULL
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (rg, "ai")
    content.apply_artist(lib.id, "Steve Reich", plan(rg))       # the AI's group, verified
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (rg, "overlap_verified")
        cur.execute("UPDATE albums SET mb_match_confidence = 'ai' WHERE id = %s", (album,))
    other = str(uuid.uuid4())
    content.apply_artist(lib.id, "Steve Reich", plan(other))    # another, verified
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (other, "overlap_verified")


def test_a_sibling_edition_never_attaches_to_a_group_the_ai_gave(node):
    from canon import content
    conn, _fake = node
    with conn.cursor() as cur:
        _lib, album, rg, _rel, _recs = _lantern(cur)
        cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'ai' WHERE id = %s",
                    (rg, album))
    assert content._cluster_rg(album) is None
    with conn.cursor() as cur:
        cur.execute("UPDATE albums SET mb_match_confidence = 'overlap_verified' WHERE id = %s", (album,))
    assert content._cluster_rg(album) == rg


def test_the_share_export_carries_no_group_the_ai_gave(node, scratch_dsn):
    """Nor anything read through it: the group's Cover Art Archive front,
    the seed pick's group."""
    import psycopg2
    import seed_export
    conn, _fake = node
    with conn.cursor() as cur:
        _lib, album, rg, _rel, _recs = _lantern(cur)
        cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'ai' WHERE id = %s",
                    (rg, album))
    out = psycopg2.connect(scratch_dsn)
    try:
        sections = dict(seed_export.structural_sections(out, [album], [], []))
        (pick,) = seed_export._resolve_picks(out, {"picks": [
            {"rank": 1, "tier": 1, "artist": "Steve Reich", "title": "Lantern Nine"}]})
    finally:
        out.close()
    (row,) = sections["albums"]
    assert (row["musicbrainz_id"], row["mb_match_confidence"], row["cover_url"]) == (None, None, None)
    assert (pick["album_id"], pick["_row"]["mbid"]) == (album, None)


# ── a node fed by slices: the candidates as MusicBrainz answers them ──────

def _answered(fake, rg, rel, recs, offsets=(0, 0, 0, 0)):
    who = credit(("Steve Reich", REICH))
    fake.artist(REICH, "Steve Reich")
    fake.release_group(rg, "Quiet Harbour", who)
    fake.release(rel, "Quiet Harbour", rg, who,
                 [{"title": t, "length": round(f * 1000) + o, "recording": r}
                  for t, f, o, r in zip(SIX, SIX_FILES, offsets, recs)])


def test_on_a_slice_fed_node_an_album_waits_for_musicbrainz_and_binds_on_its_answers(node, monkeypatch):
    import mb_answers
    import routers.settings as settings
    from canon import ai_album
    conn, fake = node
    with conn.cursor() as cur:
        lib, album, rg, rel, recs = _lantern(cur, dump=False)
    assert _residue()["abstained"] == {"weak_content": 1}
    _answered(fake, rg, rel, recs)
    prompts = _model(monkeypatch, (rg, "high"))

    assert _run()[0]["waiting"] == 1 and prompts == []
    assert ai_album.waiting() == 1
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM mbws_queue")
        queued = cur.fetchone()[0]
    assert _run()[0]["waiting"] == 0                            # a waiting album is not asked again
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM mbws_queue")
        assert cur.fetchone()[0] == queued
    woken, started = [], []
    monkeypatch.setitem(mb_answers._wakers, "ai_album", woken.extend)
    drain()
    assert woken == [album]
    monkeypatch.setattr(settings, "start_aicanon_job", lambda **kw: started.append(kw) or False)
    ai_album.wake(woken)
    assert started == [{"artists": [lib.id]}]

    assert _run()[0]["canonized"] == 1
    assert f"GID={rg}" in prompts[0]
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (rg, "ai")
        # the release its copy keeps is evidence its artist's binding is
        # re-checked on: never the AI's
        cur.execute("SELECT release_mbid::text FROM album_variants WHERE album_id = %s", (album,))
        assert cur.fetchone() == (None,)


def test_on_a_slice_fed_node_an_apply_that_waits_binds_as_his_when_the_answers_arrive(node, monkeypatch):
    """The answers his Apply's guard needs are not here: his yes is kept,
    the row says it waits for MusicBrainz's answers, and the landing their
    arrival wakes binds the group, asking no model."""
    from canon import ai_album, ai_canon
    from db_pool import db_execute
    conn, fake = node
    with conn.cursor() as cur:
        lib, album, rg, rel, recs = _lantern(cur, dump=False)
    _residue()
    _answered(fake, rg, rel, recs)
    prompts = _model(monkeypatch, (rg, "med"))
    _run()
    drain()
    assert _run()[0]["unsure"] == 1 and len(prompts) == 1
    db_execute("UPDATE mbws_answers SET answered_at = answered_at - interval '10 years'")

    assert ai_album.apply_pick(album, rg) == {"outcome": "waits", "wait": "answers"}

    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None) and _approved(cur, album)
    assert [(p["approved"], p["wait"]) for p in ai_canon.not_sure_picks()] == [(True, "answers")]
    assert ai_canon.approved_artists() == [lib.id]
    drain()

    assert ai_canon.land_approved([lib.id]) == 1

    with conn.cursor() as cur:
        assert _group_of(cur, album) == (rg, "ai")
    assert ai_canon.not_sure_picks() == [] and ai_canon.approved_artists() == [] and len(prompts) == 1


def test_a_dry_run_on_a_slice_fed_node_asks_musicbrainz_nothing_for_an_album(node, monkeypatch):
    """A dry run writes nothing: an album whose candidates' answers are not
    here is counted waiting, its candidates' release and group are not
    asked for and it waits under no subject; a run asks them."""
    from canon import ai_album
    conn, fake = node
    with conn.cursor() as cur:
        _lib, album, rg, rel, recs = _lantern(cur, dump=False)
    _residue()
    _answered(fake, rg, rel, recs)
    prompts = _model(monkeypatch)

    def asked():
        with conn.cursor() as cur:
            cur.execute("SELECT kind::text FROM mbws_queue WHERE mbid IN (%s, %s) ORDER BY 1", (rg, rel))
            return [r[0] for r in cur.fetchall()]

    assert _run(dry_run=True)[0]["waiting"] == 1 and prompts == []
    assert asked() == [] and ai_album.waiting() == 0
    assert [a["album_id"] for a in ai_album.todo()] == [album]
    assert _run()[0]["waiting"] == 1 and prompts == []
    assert "release" in asked() and ai_album.waiting() == 1


def test_on_a_slice_fed_node_a_candidate_musicbrainz_refutes_is_never_shown(node, monkeypatch):
    conn, fake = node
    with conn.cursor() as cur:
        _lib, album, rg, rel, recs = _lantern(cur, dump=False)
    _residue()
    _answered(fake, rg, rel, recs, offsets=(0, 0, 0, 45000))
    prompts = _model(monkeypatch)
    _run()
    drain()
    assert _run()[0]["canonized"] == 0 and prompts == []
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None)


# ── what wakes the tier ───────────────────────────────────────────────────

def test_the_canon_trigger_wakes_the_tier_for_what_the_rule_abstained_on(node, monkeypatch):
    import routers.settings as settings
    conn, _fake = node
    with conn.cursor() as cur:
        lib, album, _rg, _rel, _recs = _lantern(cur)
    main = _quiet_trigger(monkeypatch)
    started = []
    monkeypatch.setattr(settings, "start_aicanon_job", lambda **kw: started.append(kw) or False)
    main._canon_run(True, [], [], [])
    assert [kw for kw in started if kw.get("artists")] == [{"artists": [lib.id]}]
    started.clear()
    main._canon_run(True, [], [], [])                           # an abstention unchanged wakes nothing
    assert [kw for kw in started if kw.get("artists")] == []


def test_an_imports_canon_wakes_the_tier_a_watchers_run_too(node, monkeypatch):
    """The import's canon wakes the tier with the artists of the albums its
    residue abstained on, whether or not the AI canon runs on the import's
    new files: a watcher's run defers that run, and the residue left the
    albums still arriving."""
    from datetime import datetime, timezone
    import routers.settings as settings
    conn, _fake = node
    with conn.cursor() as cur:
        lib, _album, _rg, _rel, _recs = _lantern(cur)
    post_import = _quiet_import(monkeypatch)
    started = []
    monkeypatch.setattr(settings, "start_aicanon_job", lambda **kw: started.append(kw) or False)
    post_import.run({"progress": "", "cancel_requested": False}, {}, datetime.now(timezone.utc),
                    take_arriving=False)
    assert started == [{"artists": [lib.id]}]


def test_an_abstention_the_tier_cannot_ask_wakes_nothing(node, monkeypatch):
    import routers.settings as settings
    from canon import ai_album
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur, title="Lantern Nine", files=SIX_FILES, titles=SIX)
        _group(s, cur, "Quiet Harbour", c, (60000,) * 6, files=SIX_FILES, titles=SIX)
    assert _residue()["abstained"] == {"no_fit": 1}
    started = []
    monkeypatch.setattr(settings, "start_aicanon_job", lambda **kw: started.append(kw) or False)
    ai_album.wake([album], abstained=True)
    assert started == [] and ai_album.todo() == []


# ── a deterministic tier after the AI ─────────────────────────────────────

def test_an_album_a_tier_has_bound_since_is_never_asked_again(node, monkeypatch):
    """The model left the album undecided; a deterministic tier bound it
    since. What the model would be shown of it changes: it is asked nothing,
    its remembered answer lands nothing, and MusicBrainz's answers arriving
    for it wake no run."""
    import routers.settings as settings
    from canon import ai_album
    conn, _fake = node
    with conn.cursor() as cur:
        _lib, album, rg, _rel, _recs = _lantern(cur)
    _residue()
    prompts = _model(monkeypatch, (rg, "med"))
    assert _run()[0]["unsure"] == 1
    with conn.cursor() as cur:
        cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'overlap_verified' "
                    "WHERE id = %s", (rg, album))
        cur.execute("""UPDATE media_files mf SET duration_seconds = duration_seconds + 0.5
                         FROM album_variants av WHERE av.id = mf.album_variant_id AND av.album_id = %s
                          AND mf.track_number = 1""", (album,))
    _residue()
    assert ai_album.todo() == [] and _listed() == []
    started = []
    monkeypatch.setattr(settings, "start_aicanon_job", lambda **kw: started.append(kw) or False)
    ai_album.wake([album])                                      # MusicBrainz's answers arriving late
    assert started == []
    assert ai_album.apply_pick(album, rg) == {"outcome": "settled"}
    final, items = _run()
    assert (final["canonized"], items, len(prompts)) == (0, [], 1)
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (rg, "overlap_verified")


def test_one_pick_of_apply_all_that_fails_costs_the_others_nothing(node, monkeypatch):
    """Two albums the model was fairly sure of; the owner's Apply all binds
    them without a call, and one failing leaves the other bound and says
    its own failure."""
    import routers.settings as settings
    from canon import ai_album
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        lib, first, s, c = _reich(cur, title="Lantern Nine", files=SIX_FILES, titles=SIX)
        rg1, _, _ = _group(s, cur, "Quiet Harbour", c, (0, 0, 0, 0, None, None), files=SIX_FILES, titles=SIX)
        later, tunes = tuple(f + 60 for f in SIX_FILES), tuple(f"Tune {i}" for i in range(1, 7))
        second = lib.album("Lantern Ten", list(zip(tunes, later)))
        rg2, _, _ = _group(s, cur, "Still Water", c, (0, 0, 0, 0, None, None), files=later, titles=tunes)
    assert _residue()["abstained"] == {"weak_content": 2}
    monkeypatch.setattr(ai_album, "_BATCH", 1)
    calls = []

    def ask(text, model, provider):
        calls.append(text)
        return [{"n": 1, "pick": rg1 if "Lantern Nine" in text else rg2, "conf": "med", "why": "the lengths"}]

    monkeypatch.setattr(ai_album, "ask", ask)
    assert _run()[0]["unsure"] == 2 and len(calls) == 2
    bind = ai_album.bind

    def failing(it, *a, **kw):
        if it["album_id"] == first:
            raise RuntimeError("the database went away")
        return bind(it, *a, **kw)

    monkeypatch.setattr(ai_album, "bind", failing)
    out = settings.apply_ai_canon_picks(settings.AiCanonPicks(picks=[
        {"kind": "album", "key": first, "mbid": rg1}, {"kind": "album", "key": second, "mbid": rg2}]))
    assert out == {"results": [{"outcome": "error", "error": "the database went away"}, {"outcome": "applied"}]}
    assert len(calls) == 2
    with conn.cursor() as cur:
        assert _group_of(cur, first) == (None, None)
        assert _group_of(cur, second) == (rg2, "ai")


# ── display-only: nothing is read off the AI's group ──────────────────────

def test_nothing_is_derived_from_a_group_the_ai_gave(node, scratch_dsn, monkeypatch):
    """No cover (a held album's Cover Art Archive front, a file's fallback),
    no MusicBrainz genre, no album credit is read off a group the AI canon
    gave, and its bind wakes no derive; the same group verified by another
    tier gives each, and the replacement wakes the album's credit. The held
    album's front is not given to one with files here: those may have a
    picture of their own, not looked for yet."""
    import asyncio
    import select

    import psycopg2

    import caa
    import covers
    import credits
    from canon import genres
    from routers import covers as covers_route
    conn, _fake = node
    with conn.cursor() as cur:
        _lib, album, rg, _rel, _recs = _lantern(cur)
        cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('box') RETURNING id")
        box = cur.fetchone()[0]
        cur.execute("INSERT INTO albums (id, title) VALUES (gen_random_uuid(), 'Lantern Nine, held') RETURNING id::text")
        only_held = cur.fetchone()[0]
        for held_id in (album, only_held):
            cur.execute("INSERT INTO album_variants (album_id, directory_path, location, hqp_endpoint_id) "
                        "VALUES (%s, '/box/' || %s, 'hqplayer', %s)", (held_id, held_id, box))
        cur.execute("SELECT id FROM mb_release_group WHERE gid = %s", (rg,))
        rg_id = cur.fetchone()[0]
        cur.execute("INSERT INTO mb_genre (id, name) VALUES (90001, 'minimalism')")
        cur.execute("INSERT INTO mb_tag (id, name) VALUES (90001, 'minimalism')")
        cur.execute("INSERT INTO mb_release_group_tag (release_group, tag, count) VALUES (%s, 90001, 3)",
                    (rg_id,))
        cur.execute("SELECT min(mf.id) FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id "
                    "WHERE av.album_id = %s", (album,))
        mf = cur.fetchone()[0]
    listen = psycopg2.connect(scratch_dsn)
    listen.autocommit = True
    with listen.cursor() as lc:
        lc.execute(f"LISTEN {credits.ALBUM_CREDITS_CHANNEL}")
    asked = []

    async def ask_art(source, url, quiet=False):
        asked.append(url)
        return 404, "", b""
    monkeypatch.setattr(covers_route, "fetch_art", ask_art)

    def derived():
        with conn.cursor() as cur:
            cur.execute("UPDATE media_files mf SET cover_id = NULL FROM album_variants av "
                        "WHERE av.id = mf.album_variant_id AND av.album_id = %s", (album,))
            cur.execute("UPDATE albums SET cover_url = NULL WHERE id::text IN (%s, %s)", (album, only_held))
            cur.execute("UPDATE albums h SET musicbrainz_id = al.musicbrainz_id, "
                        "mb_match_confidence = al.mb_match_confidence FROM albums al "
                        "WHERE h.id = %s AND al.id = %s", (only_held, album))
        asked.clear()
        held = caa.fill_held_album_covers()
        with conn.cursor() as cur:
            cur.execute("SELECT cover_url FROM albums WHERE id = %s", (album,))
            assert cur.fetchone()[0] is None
        with conn.cursor() as cur:
            cur.execute("UPDATE media_files mf SET cover_id = %s FROM album_variants av "
                        "WHERE av.id = mf.album_variant_id AND av.album_id = %s",
                        (str(covers.SENTINEL_COVER_ID), album))
        assert asyncio.run(covers_route.get_cover_by_media(mf)).status_code == 404
        genres.refresh_album_mb_genres()
        genres.materialize_album_genres([album])
        credits.derive_album_credits([album])
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM album_genres WHERE album_id = %s AND source = 'mb'", (album,))
            mb_genres = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM album_credits WHERE album_id = %s", (album,))
            credited = cur.fetchone()[0]
        return len(asked), held, mb_genres, credited

    def woken():
        select.select([listen], [], [], 0.2)
        listen.poll()
        got = [n.payload for n in listen.notifies]
        listen.notifies.clear()
        return got

    with conn.cursor() as cur:
        cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'ai' WHERE id = %s",
                    (rg, album))
    assert woken() == []
    assert derived() == (0, 0, 0, 0)
    with conn.cursor() as cur:
        cur.execute("UPDATE albums SET mb_match_confidence = 'overlap_verified' WHERE id = %s", (album,))
    assert woken() == [album]
    assert derived() == (1, 1, 1, 1)
    listen.close()
