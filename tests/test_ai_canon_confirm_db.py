"""The AI canon tier on a node with catalogue slices and no MusicBrainz
database (backend/canon/ai_canon.py): its residue is what the file
identity's artist layer left undecided once MusicBrainz answered for the
slice's candidates ("Jon": two artists MusicBrainz names "Jon", and the
copy's album and titles fit neither), the model is shown MusicBrainz's own
answers for them, a pick must be one of those, a proposed name must be one
MusicBrainz carries for the artist the slice resolves it to, and the verdict
moves the copy onto MusicBrainz's name at its settle (CANON-SYNC-1: the
reading is the one writer of a file's track). On a node with the dump, a
name no MB artist bears is offered the reading's looser candidates.

On the module's scratch database; MusicBrainz is tests/mb_fakes.py's fake,
the model a stub that records its prompt and answers as told."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import mb_fakes  # noqa: E402
from mb_fakes import FakeMusicBrainz, Library, Slice, drain, mbid  # noqa: E402

JON, OTHER_JON, ANDERSON = mbid(), mbid(), mbid()


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    import mb_answers
    from canon import ai_canon
    from sqlalchemy.orm import sessionmaker
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    monkeypatch.setattr(ai_canon, "SessionLocal", sessionmaker(bind=engine))
    fake = FakeMusicBrainz().install(monkeypatch)

    monkeypatch.setattr(ai_canon, "_provider",
                        lambda: SimpleNamespace(name="anthropic", models=lambda: ["claude-opus"]))
    with conn.cursor() as cur:
        Library(cur, "Jon").album("The Friends of Mr. Cairo", [("State of Independence", 470)])
        cur.execute("""UPDATE media_files SET raw_artist = 'Jon', raw_track_name = 'State of Independence',
                                              raw_album = 'The Friends of Mr. Cairo'""")
        s = Slice(cur)
        s.artist(JON, "Jon")
        s.artist(OTHER_JON, "Jon")
        s.artist(ANDERSON, "Jon Anderson")
        _fetched(cur, "jon anderson", ANDERSON)
    fake.artist(JON, "Jon", disambiguation="Yes singer")
    fake.artist(OTHER_JON, "Jon", disambiguation="Danish rapper")
    fake.artist(ANDERSON, "Jon Anderson", disambiguation="Yes singer, solo")
    # the reading's own asks: MusicBrainz's answers for the slice's
    # candidates, then for their discographies (the album channel)
    for _ in range(3):
        ai_canon._residue(None)
        drain()
    yield conn, fake, ai_canon, monkeypatch
    conn.close()
    pool.closeall()
    engine.dispose()


def _fetched(cur, key, *artists):
    """The name's own slice is here (a closed world per name), the artists it
    matched its subjects."""
    cur.execute("""INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES (%s, %s)
                   ON CONFLICT (name_key) DO UPDATE SET void = FALSE, matched_ids = EXCLUDED.matched_ids""",
                (key, len(artists)))
    cur.execute("""INSERT INTO slice_index (family, key, author, relay, payload_sha256, dump_version,
                                            subject_artists)
                   VALUES ('mb', %s, repeat('a', 64), repeat('a', 64), md5(%s) || md5(%s), 'v', %s::uuid[])""",
                (key, key, str(artists), list(artists)))


def _answered(*gids):
    """MusicBrainz's answers for these artists here, as a proposal finds them
    when they were asked before."""
    import mb_answers
    mb_answers.enqueue([("artist", g) for g in gids], mb_answers.PRIORITY_OWNED)
    drain()


def _model(monkeypatch, ai_canon, pick):
    prompts = []

    def ask(prompt, model, provider):
        prompts.append(prompt)
        return [{"n": 1, "pick": pick, "conf": "high", "why": "the folder"}]

    monkeypatch.setattr(ai_canon, "_ask", ask)
    return prompts


def _on(cur):
    """The artist of the owned file's track."""
    cur.execute("""SELECT a.name FROM media_files mf JOIN track_artists ta ON ta.track_id = mf.track_id
                     JOIN artists a ON a.id = ta.artist_id""")
    return [r[0] for r in cur.fetchall()]


def _bound(cur):
    cur.execute("""SELECT a.name, am.mbid::text, am.confidence::text
                     FROM artist_mbids am JOIN artists a ON a.id = am.artist_id""")
    return cur.fetchall()


def test_the_model_sees_musicbrainz_answers_and_the_artist_takes_musicbrainz_name(node):
    conn, fake, ai_canon, monkeypatch = node
    _answered(ANDERSON)
    prompts = _model(monkeypatch, ai_canon, "PROPOSE: Jon Anderson")

    stats = ai_canon.ai_canonize()

    assert stats["canonized"] == 1
    assert f"GID={JON} Jon (Yes singer)" in prompts[0]
    assert f"GID={OTHER_JON} Jon (Danish rapper)" in prompts[0]
    with conn.cursor() as cur:
        assert _bound(cur) == [("Jon Anderson", ANDERSON, "ai")]
        assert _on(cur) == ["Jon Anderson"]
        cur.execute("SELECT name, mbid::text, mb_name FROM ai_artist_verdicts")
        assert cur.fetchall() == [("Jon", ANDERSON, "Jon Anderson")]
    # decided: the name has left the residue and is not asked again
    assert ai_canon._residue(None) == []


def test_a_namesake_the_copy_fits_is_no_residue(node):
    """Namesakes of one name are asked the channels that decide among names:
    one of them holding the copy's album decides it, and the model is not
    asked."""
    conn, fake, ai_canon, monkeypatch = node
    import mb_answers
    from db_pool import db_execute
    from mb_fakes import credit
    fake.release_group(mbid(), "The Friends of Mr. Cairo", credit(("Jon", OTHER_JON)))
    db_execute("DELETE FROM mbws_answers WHERE kind = 'artist_release_groups'")
    for _ in range(2):
        ai_canon._residue(None)
        drain()
    assert mb_answers.answer("artist_release_groups", OTHER_JON) is not None
    assert ai_canon._residue(None) == []


def test_the_log_says_what_each_decision_was_and_what_it_weighed(node):
    """BACKLOG B-86: a row of the More → AI list can say what happened and
    open its details — the artist MusicBrainz knows it as (MBID,
    disambiguation), the candidates the model weighed, what it was shown —
    and a pick the name guard refused says that it was the guard."""
    conn, fake, ai_canon, monkeypatch = node
    _model(monkeypatch, ai_canon, JON)

    batches = [ev for ev in ai_canon.ai_canonize_stream(dry_run=True) if ev["event"] == "batch"]

    [item] = batches[-1]["items"]
    assert (item["from"], item["to"], item["verdict"], item["why"]) == ("Jon", "Jon", "canonized",
                                                                        "the folder")
    assert (item["gid"], item["comment"], item["proposed"], item["guard"]) == (JON, "Yes singer", False, None)
    assert sorted(item["candidates"], key=lambda c: c["comment"]) == [
        {"gid": OTHER_JON, "name": "Jon", "comment": "Danish rapper", "via": "reading", "groups": 0,
         "album": [], "recordings": []},
        {"gid": JON, "name": "Jon", "comment": "Yes singer", "via": "reading", "groups": 0,
         "album": [], "recordings": []}]
    assert item["evidence"] == {"albums": "The Friends of Mr. Cairo", "genres": "",
                                "folder": "Jon/The Friends of Mr. Cairo", "titles": "State of Independence 7:50"}

    # A pick whose name does not correspond to the library's: refused by the guard, and said so
    kitaro = mbid()
    with conn.cursor() as cur:
        Slice(cur).artist(kitaro, "Kitaro")
        _fetched(cur, "kitaro", kitaro)
    fake.artist(kitaro, "Kitaro", disambiguation="Japanese composer")
    _answered(kitaro)
    _model(monkeypatch, ai_canon, "PROPOSE: Kitaro")
    batches = [ev for ev in ai_canon.ai_canonize_stream(dry_run=True) if ev["event"] == "batch"]
    [refused] = batches[-1]["items"]
    assert (refused["verdict"], refused["guard"], refused["to"], refused["comment"]) == (
        "guard-rejected", "name", "Kitaro", "Japanese composer")
    assert batches[-1]["guard_rejected"] == 1 and batches[-1]["canonized"] == 0


def test_a_proposed_names_row_carries_musicbrainz_own_disambiguation(node):
    """A name the model proposed is none of the candidates it was offered:
    its row reads the artist MusicBrainz answered for (B-86), and says the
    name was proposed."""
    conn, fake, ai_canon, monkeypatch = node
    _answered(ANDERSON)
    _model(monkeypatch, ai_canon, "PROPOSE: Jon Anderson")

    batches = [ev for ev in ai_canon.ai_canonize_stream(dry_run=True) if ev["event"] == "batch"]

    [item] = batches[-1]["items"]
    assert (item["to"], item["gid"], item["comment"], item["proposed"]) == (
        "Jon Anderson", ANDERSON, "Yes singer, solo", True)
    assert ANDERSON not in {c["gid"] for c in item["candidates"]}


def test_a_row_that_cannot_be_read_is_that_artists_error_and_nothing_is_written(node):
    """The row of a decision is read before the decision is applied (its
    disambiguation: a read of MusicBrainz's rows): a read that fails counts
    as that artist's error — nothing was renamed or bound that the list
    could not show, and the run goes on."""
    conn, fake, ai_canon, monkeypatch = node
    _model(monkeypatch, ai_canon, JON)

    def unread(gid, cands, checked):
        raise RuntimeError("the row could not be read")
    monkeypatch.setattr(ai_canon, "_disambiguation", unread)

    stats = ai_canon.ai_canonize()

    assert (stats["canonized"], stats["errors"]) == (0, 1)
    with conn.cursor() as cur:
        assert _bound(cur) == []


def test_a_gid_that_was_not_offered_is_refused(node):
    conn, fake, ai_canon, monkeypatch = node
    _model(monkeypatch, ai_canon, mbid())

    stats = ai_canon.ai_canonize()

    assert stats["canonized"] == 0 and stats["skipped"] == 1
    with conn.cursor() as cur:
        assert _bound(cur) == []


def test_a_proposed_name_counts_only_when_musicbrainz_carries_it(node):
    """A proposal MusicBrainz's answer refused is not remembered as a SKIP:
    it rested on that answer, which what the model is shown does not hold —
    the next run asks again, and MusicBrainz now carrying the name applies it."""
    conn, fake, ai_canon, monkeypatch = node
    import mb_answers
    from db_pool import db_execute
    prompts = _model(monkeypatch, ai_canon, "PROPOSE: Jon Anderson")
    fake.artist(ANDERSON, "Jon Anderson of Yes")   # MusicBrainz does not carry the proposed name
    _answered(ANDERSON)

    assert ai_canon.ai_canonize()["canonized"] == 0
    with conn.cursor() as cur:
        assert _memo(cur) == []
    fake.artist(ANDERSON, "Jon Anderson")
    db_execute("DELETE FROM mbws_answers WHERE mbid = %s::uuid", (ANDERSON,))
    assert mb_answers.answer("artist", ANDERSON) is None

    # The proposal's answer is not here: the name waits for it — no timer —
    # out of the residue meanwhile, and its arrival is the name's to run
    stats = ai_canon.ai_canonize()
    assert (stats["canonized"], stats["waiting"], len(prompts)) == (0, 1, 2)
    assert ai_canon._residue(None) == []
    drain()
    assert ai_canon.ai_canonize()["canonized"] == 1
    with conn.cursor() as cur:
        assert _bound(cur) == [("Jon Anderson", ANDERSON, "ai")]
        assert _on(cur) == ["Jon Anderson"]


def test_an_artist_whose_decision_came_to_wait_during_the_model_call_is_not_renamed(node):
    """The algorithmic canon queued a decision of the artist while the model
    was asked: keyed by the artist's id, it would wake nothing after a rename,
    so the AI's pick waits too."""
    import mb_answers
    conn, fake, ai_canon, monkeypatch = node
    with conn.cursor() as cur:
        cur.execute("SELECT id::text FROM artists WHERE name = 'Jon'")
        jon = cur.fetchone()[0]

    def ask(prompt, model, provider):
        mb_answers.enqueue([("release", mbid())], mb_answers.PRIORITY_OWNED, "owned_artist", jon)
        fake.down = True        # the decision's answer does not come during this run
        return [{"n": 1, "pick": JON, "conf": "high", "why": "the folder"}]
    monkeypatch.setattr(ai_canon, "_ask", ask)

    stats = ai_canon.ai_canonize()

    assert stats["canonized"] == 0 and stats["skipped"] == 1
    with conn.cursor() as cur:
        assert _bound(cur) == []
        cur.execute("SELECT name FROM artists WHERE id = %s", (jon,))
        assert cur.fetchone() == ("Jon",)
        assert _on(cur) == ["Jon"]


def test_on_a_dump_node_a_name_no_artist_bears_is_offered_the_readings_looser_candidates(node):
    """A dump node asks MusicBrainz nothing: the model is offered the
    reading's looser candidates of a name with no fit (a prefix stripped),
    the copy's album fitting none of them, and its pick moves the copy."""
    conn, fake, ai_canon, monkeypatch = node
    neon = mbid()
    with conn.cursor() as cur:
        from desktop.p2p import mb_asks
        cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, '\"1\"') ON CONFLICT DO NOTHING",
                    (mb_asks.DUMP_MARKER,))
        Slice(cur).artist(neon, "Neon Overdrive")
        Library(cur, "The Neon Overdrive").album("Retro Nights", [("Drive", 250)])
        cur.execute("""UPDATE media_files SET raw_artist = 'The Neon Overdrive', raw_track_name = 'Drive',
                                              raw_album = 'Retro Nights' WHERE raw_artist IS NULL""")
    residue = {r["name"]: r["gids"] for r in ai_canon._residue(None)}
    assert residue["The Neon Overdrive"] == [neon] and set(residue) == {"Jon", "The Neon Overdrive"}
    prompts = []

    def ask(prompt, model, provider):
        prompts.append(prompt)
        return [{"n": 1, "pick": "SKIP", "conf": "low", "why": "nothing"},
                {"n": 2, "pick": neon, "conf": "high", "why": "the prefix"}]
    monkeypatch.setattr(ai_canon, "_ask", ask)

    stats = ai_canon.ai_canonize()

    assert stats["canonized"] == 1 and stats["skipped"] == 1
    assert f"GID={neon} Neon Overdrive" in prompts[0]
    with conn.cursor() as cur:
        assert sorted(_on(cur)) == ["Jon", "Neon Overdrive"]
        assert _bound(cur) == [("Neon Overdrive", neon, "ai")]
    # a SKIP leaves its name in the residue, remembered: the next run does
    # not ask it again while what it would be shown is the same
    assert [r["name"] for r in ai_canon._residue(None)] == ["Jon"]
    prompts.clear()
    assert ai_canon.ai_canonize()["remembered"] == 1 and prompts == []


def _answers(monkeypatch, ai_canon, conf, pick=JON):
    prompts = []

    def ask(prompt, model, provider):
        prompts.append(prompt)
        return [{"n": 1, "pick": pick, "conf": conf, "why": "the album"}]

    monkeypatch.setattr(ai_canon, "_ask", ask)
    return prompts


def _memo(cur):
    cur.execute("SELECT name, kind::text, conf::text, mbid::text FROM ai_artist_abstentions ORDER BY name")
    return cur.fetchall()


def test_the_guard_takes_a_name_musicbrainz_holds_for_the_artist_and_never_a_path_token(node):
    """B-256: 喜多郎 carries "Kitaro" as its sort name and an alias: a pick of it
    for the library's "Kitaro" (or "Kitarō", folded as the reading folds a
    name) passes the guard, from MusicBrainz's answer on a node fed by slices
    and from the dump's rows on a node with it. A name MusicBrainz does not
    hold for the artist still needs the names to correspond: an orchestra's
    album filed under Kitaro, a pianist's record with Copper Engine. A
    slice's alias is never MusicBrainz's answer."""
    import mb_answers
    conn, fake, ai_canon, monkeypatch = node
    kitaro, machine, sliced = mbid(), mbid(), mbid()
    with conn.cursor() as cur:
        s = Slice(cur)
        s.artist(kitaro, "喜多郎", aliases=["Kitaro"], sort_name="Kitaro")
        s.artist(machine, "Copper Engine")
        s.artist(sliced, "坂本龍一", aliases=["Kitaro"])
    fake.artist(kitaro, "喜多郎", aliases=["Kitaro"], sort_name="Kitaro")
    fake.artist(machine, "Copper Engine")
    fake.artist(sliced, "坂本龍一", sort_name="Sakamoto, Ryuichi")
    mb_answers.enqueue([("artist", kitaro), ("artist", machine), ("artist", sliced)], mb_answers.PRIORITY_OWNED)
    drain()

    for checked in (True, False):
        assert ai_canon._guard_ok("Kitaro", kitaro, "喜多郎", checked)
        assert ai_canon._guard_ok("kitarō ", kitaro, "喜多郎", checked)
        assert not ai_canon._guard_ok("Harbour City Philharmonic Orchestra", kitaro, "喜多郎", checked)
        assert not ai_canon._guard_ok("Velin At Piano", machine, "Copper Engine", checked)
        # the name's own words hold it: a compound credit, not a path
        assert ai_canon._guard_ok("Velin At Piano With Copper Engine, The", machine, "Copper Engine", checked)
    assert not ai_canon._guard_ok("Kitaro", sliced, "坂本龍一", True)
    assert ai_canon._guard_ok("Kitaro", sliced, "坂本龍一", False)


def _verdicts(cur):
    cur.execute("SELECT name, mbid::text, decided_by::text FROM ai_artist_verdicts ORDER BY name")
    return cur.fetchall()


def _approved(cur):
    cur.execute("SELECT name FROM ai_artist_abstentions WHERE approved_at IS NOT NULL ORDER BY name")
    return [r[0] for r in cur.fetchall()]


def _artist_id(cur, name):
    cur.execute("SELECT id::text FROM artists WHERE name = %s", (name,))
    return cur.fetchone()[0]


def test_only_a_sure_pick_is_applied_and_a_fairly_sure_one_waits_on_the_not_sure_list(node):
    """AI-CANON-2 (the design session's Q1 (a)): a run applies a pick of
    conf high only. A med pick is shown "not sure" and remembered; the next
    run does not ask the name again while what it would be shown is the same,
    and no run applies it: it waits on the AI screen's "Not sure" list, read
    off the memo (AI-CANON-UNSURE-1), with what it would move."""
    conn, fake, ai_canon, monkeypatch = node
    prompts = _answers(monkeypatch, ai_canon, "medium")

    stats = ai_canon.ai_canonize()

    assert (stats["canonized"], stats["unsure"], len(prompts)) == (0, 1, 1)
    with conn.cursor() as cur:
        assert _bound(cur) == [] and _on(cur) == ["Jon"]
        assert _memo(cur) == [("Jon", "unsure", "med", JON)]
    picks = ai_canon.not_sure_picks()
    assert [{k: p[k] for k in ("kind", "name", "mbid", "to", "about", "conf", "why", "files", "tracks", "joint",
                               "approved", "wait")} for p in picks] == [
        {"kind": "artist", "name": "Jon", "mbid": JON, "to": "Jon", "about": "Yes singer", "conf": "med",
         "why": "the album", "files": [{"title": "The Friends of Mr. Cairo", "tracks": 1, "whole": True}],
         "tracks": 1, "joint": None, "approved": False, "wait": "answers"}]

    for _ in range(2):
        stats = ai_canon.ai_canonize()
        assert (stats["canonized"], stats["remembered"], len(prompts)) == (0, 1, 1)
    assert len(ai_canon.not_sure_picks()) == 1


def test_a_pick_far_from_sure_is_never_applied_and_waits_on_the_list_too(node):
    conn, fake, ai_canon, monkeypatch = node
    prompts = _answers(monkeypatch, ai_canon, "low")

    assert ai_canon.ai_canonize()["unsure"] == 1
    stats = ai_canon.ai_canonize()

    assert (stats["canonized"], stats["remembered"], len(prompts)) == (0, 1, 1)
    assert [(p["name"], p["conf"]) for p in ai_canon.not_sure_picks()] == [("Jon", "low")]
    with conn.cursor() as cur:
        assert _bound(cur) == [] and _memo(cur) == [("Jon", "unsure", "low", JON)]


def test_the_owners_apply_writes_the_verdict_as_his_and_its_link_never_leaves(node, scratch_dsn):
    """The owner's Apply on the list writes the verdict a run writes, with no
    model and no hold, said as his (decided_by 'owner'); the files move onto
    MusicBrainz's artist; its link is the AI's ('ai'), which the share, the
    seed and the carry leave out as they leave a run's. The memo's row
    stays, approved, as what he applied; the list is empty; a second tap
    answers the same. His Undo puts the files, the link and the row back as
    they were."""
    import psycopg2
    import seed_export
    conn, fake, ai_canon, monkeypatch = node
    _answers(monkeypatch, ai_canon, "med", pick="PROPOSE: Jon Anderson")
    _answered(ANDERSON)
    ai_canon.ai_canonize()
    from desktop.p2p import load_meter
    monkeypatch.setattr(load_meter.listening, "hold",
                        lambda **kw: pytest.fail("an owner's Apply waits for no music"))
    monkeypatch.setattr(ai_canon, "_ask", lambda *a: pytest.fail("an owner's Apply asks no model"))
    monkeypatch.setattr(ai_canon, "_provider", lambda: None)

    assert ai_canon.apply_pick("Jon", ANDERSON) == {"outcome": "applied"}

    with conn.cursor() as cur:
        assert _verdicts(cur) == [("Jon", ANDERSON, "owner")]
        assert _on(cur) == ["Jon Anderson"] and _bound(cur) == [("Jon Anderson", ANDERSON, "ai")]
        assert _approved(cur) == ["Jon"]
    assert ai_canon.not_sure_picks() == [] and ai_canon._residue(None) == []
    assert ai_canon.apply_pick("Jon", ANDERSON) == {"outcome": "applied"}
    # what never leaves the node: the share export and the seed write no
    # MBID of the owner's verdict, as none of a run's
    with conn.cursor() as cur:
        anderson = _artist_id(cur, "Jon Anderson")
    out = psycopg2.connect(scratch_dsn)
    try:
        sections = dict(seed_export.structural_sections(out, [], [], [anderson]))
    finally:
        out.close()
    assert sections["artist_mbids"] == []

    ai_canon.undo_apply("Jon", ANDERSON)

    with conn.cursor() as cur:
        assert _verdicts(cur) == [] and _bound(cur) == [] and _on(cur) == ["Jon"]
        assert _approved(cur) == [] and _memo(cur) == [("Jon", "unsure", "med", ANDERSON)]
    assert [p["to"] for p in ai_canon.not_sure_picks()] == ["Jon Anderson"]
    assert [a["name"] for a in ai_canon._residue(None)] == ["Jon"]


def test_an_apply_that_waits_keeps_the_owners_yes_and_lands_as_his_at_the_arrival(node):
    """MusicBrainz's answer for the pick is not here when he applies it: his
    yes is kept (approved_at), the row says it waits, a run of the tier
    never asks the name again, and the landing the answer's arrival wakes
    (land_approved, the run's first step) writes his verdict, asking no
    model. His Undo of a yes still waiting clears it alone."""
    from db_pool import db_execute
    conn, fake, ai_canon, monkeypatch = node
    prompts = _answers(monkeypatch, ai_canon, "med")
    ai_canon.ai_canonize()
    db_execute("UPDATE mbws_answers SET answered_at = answered_at - interval '10 years' WHERE mbid = %s::uuid",
               (JON,))

    assert ai_canon.apply_pick("Jon", JON) == {"outcome": "waits", "wait": "answers"}
    ai_canon.undo_apply("Jon", JON)
    with conn.cursor() as cur:
        assert _approved(cur) == [] and _verdicts(cur) == []
    assert ai_canon.apply_pick("Jon", JON) == {"outcome": "waits", "wait": "answers"}

    with conn.cursor() as cur:
        assert _approved(cur) == ["Jon"] and _verdicts(cur) == [] and _on(cur) == ["Jon"]
    assert [(p["approved"], p["wait"]) for p in ai_canon.not_sure_picks()] == [(True, "answers")]
    with conn.cursor() as cur:
        assert ai_canon.approved_artists() == [_artist_id(cur, "Jon")]
    assert ai_canon.ai_canonize()["canonized"] == 0 and len(prompts) == 1
    drain()

    assert ai_canon.land_approved() == 1

    with conn.cursor() as cur:
        assert _verdicts(cur) == [("Jon", JON, "owner")] and _bound(cur) == [("Jon", JON, "ai")]
    assert ai_canon.not_sure_picks() == [] and ai_canon.approved_artists() == [] and len(prompts) == 1


def test_not_this_one_hides_the_pick_and_the_model_asked_again_may_name_another(node):
    """Not this one keeps the pick against the name (never by digest): the
    list drops it, the model is shown the name without that candidate and
    told it is not that artist, and its next pick is offered. A run whose
    model names the refused artist anyway — at high too — applies nothing.
    Undo puts the refusal away and the pick back — not where a run has
    asked the name again since: its answer stands, never a high pick on the
    list."""
    conn, fake, ai_canon, monkeypatch = node
    answers = iter([("med", JON), ("med", OTHER_JON), ("high", JON)])
    prompts = []

    def ask(prompt, model, provider):
        prompts.append(prompt)
        conf, pick = next(answers)
        return [{"n": 1, "pick": pick, "conf": conf, "why": "the album"}]

    monkeypatch.setattr(ai_canon, "_ask", ask)
    ai_canon.ai_canonize()
    with conn.cursor() as cur:
        jon_id = _artist_id(cur, "Jon")

    assert ai_canon.refuse_pick("Jon", JON) == {"artists": [jon_id], "undo": True}
    assert ai_canon.not_sure_picks() == []
    ai_canon.undo_refuse("Jon", JON)
    assert [p["mbid"] for p in ai_canon.not_sure_picks()] == [JON]
    ai_canon.refuse_pick("Jon", JON)

    stats = ai_canon.ai_canonize()

    assert (stats["unsure"], len(prompts)) == (1, 2)
    assert f"GID={JON}" not in prompts[1].split("not:")[0]
    assert f"  not: GID={JON} Jon (the owner said this name is not that artist)" in prompts[1]
    assert [p["mbid"] for p in ai_canon.not_sure_picks()] == [OTHER_JON]

    ai_canon.refuse_pick("Jon", OTHER_JON)
    stats = ai_canon.ai_canonize()
    assert (stats["canonized"], len(prompts)) == (0, 3)
    with conn.cursor() as cur:
        assert _bound(cur) == [] and _on(cur) == ["Jon"]
        assert _memo(cur) == [("Jon", "refused", "high", JON)]
    assert ai_canon.not_sure_picks() == []

    ai_canon.undo_refuse("Jon", JON)               # a toast's Undo, after the run asked again
    ai_canon.refuse_pick("Jon", JON)               # a stale row's Not this one
    ai_canon.undo_refuse("Jon", JON)               # and its Undo: it turned no row
    with conn.cursor() as cur:
        assert _memo(cur) == [("Jon", "refused", "high", JON)]
    assert ai_canon.not_sure_picks() == []


def test_not_this_one_on_a_pick_that_landed_before_the_list_redrew_withdraws_it(node):
    """His yes landed (the answers arrived) before the list was drawn
    again, and he says Not this one on the row: the verdict is withdrawn —
    the name stays as it was — and the pick refused; its Undo puts the pick
    back on the list, his yes gone."""
    conn, fake, ai_canon, monkeypatch = node
    _answers(monkeypatch, ai_canon, "med", pick="PROPOSE: Jon Anderson")
    _answered(ANDERSON)
    ai_canon.ai_canonize()
    assert ai_canon.apply_pick("Jon", ANDERSON) == {"outcome": "applied"}

    ai_canon.refuse_pick("Jon", ANDERSON)

    with conn.cursor() as cur:
        assert _verdicts(cur) == [] and _bound(cur) == [] and _on(cur) == ["Jon"]
        assert _memo(cur) == [("Jon", "refused", "med", ANDERSON)] and _approved(cur) == []
    ai_canon.undo_refuse("Jon", ANDERSON)
    assert [(p["to"], p["approved"]) for p in ai_canon.not_sure_picks()] == [("Jon Anderson", False)]


def test_what_the_owner_says_while_the_model_thinks_stands(node):
    """A run asks a name again (what it is shown changed) and the owner
    answers its old pick while the model thinks — his words take the run's
    lock, and the landing reads them: a pick he applied (waiting) keeps his
    yes and no other is applied over it; an artist he said the name is not,
    picked at high, is applied never."""
    from db_pool import db_execute
    conn, fake, ai_canon, monkeypatch = node
    _answers(monkeypatch, ai_canon, "med")
    ai_canon.ai_canonize()

    def asked_again(said, pick):
        def ask(prompt, model, provider):
            said()
            return [{"n": 1, "pick": pick, "conf": "high", "why": "the album"}]
        monkeypatch.setattr(ai_canon, "_ask", ask)
        db_execute("UPDATE ai_artist_abstentions SET digest = 'what it was shown before'")

    asked_again(lambda: ai_canon._approve("Jon", JON), OTHER_JON)
    assert ai_canon.ai_canonize()["canonized"] == 0
    with conn.cursor() as cur:
        assert _verdicts(cur) == [] and _approved(cur) == ["Jon"]
        assert _memo(cur) == [("Jon", "unsure", "med", JON)]
    ai_canon.undo_apply("Jon", JON)

    asked_again(lambda: ai_canon.refuse_pick("Jon", JON), JON)
    assert ai_canon.ai_canonize()["canonized"] == 0
    with conn.cursor() as cur:
        assert _verdicts(cur) == [] and _bound(cur) == [] and _on(cur) == ["Jon"]
        assert _memo(cur) == [("Jon", "refused", "high", JON)]


def test_not_this_one_on_a_pick_a_run_applied_first_withdraws_the_runs_verdict(node):
    """The list was drawn before a run applied the same pick at high: his
    Not this one withdraws the run's verdict too — the files back on the
    library's name, the AI's link gone — and keeps the pick against the
    name; there was no row of the list to turn: no Undo is offered (one
    would put none back, the name only the residue's again). While a dump load holds the dump
    lock a verdict to withdraw waits for it: nothing is changed, and the
    route says why."""
    import contextlib
    import canon
    import routers.settings as settings
    conn, fake, ai_canon, monkeypatch = node
    _model(monkeypatch, ai_canon, "PROPOSE: Jon Anderson")
    _answered(ANDERSON)
    assert ai_canon.ai_canonize()["canonized"] == 1
    held = canon._dump_lock_held
    monkeypatch.setattr(canon, "_dump_lock_held", contextlib.contextmanager(lambda: (yield False)))
    pick = settings.AiCanonPick(kind="artist", key="Jon", mbid=ANDERSON)
    assert settings.refuse_ai_canon_pick(pick) == {
        "error": "the MusicBrainz catalogue is loading; try again when it has loaded"}
    with conn.cursor() as cur:
        assert _verdicts(cur) == [("Jon", ANDERSON, "model")]
        cur.execute("SELECT count(*) FROM ai_artist_refusals")
        assert cur.fetchone() == (0,)
    monkeypatch.setattr(canon, "_dump_lock_held", held)

    assert ai_canon.refuse_pick("Jon", ANDERSON)["undo"] is False

    with conn.cursor() as cur:
        assert _verdicts(cur) == [] and _bound(cur) == [] and _on(cur) == ["Jon"]
        cur.execute("SELECT mbid::text, turned FROM ai_artist_refusals")
        assert cur.fetchall() == [(ANDERSON, None)]
    ai_canon.undo_refuse("Jon", ANDERSON)
    with conn.cursor() as cur:
        assert _memo(cur) == [] and _verdicts(cur) == []
    assert [a["name"] for a in ai_canon._residue(None)] == ["Jon"]


def test_an_apply_while_the_catalogue_loads_waits_and_its_undo_needs_no_catalogue(node):
    """A load holding the dump lock: his Apply keeps his yes, the row says
    it waits for the catalogue, and its Undo clears that yes at once. The
    Undo of a verdict (its settle reads MusicBrainz's rows) waits for the
    load: that row's failure is its own, the other rows of the Undo go."""
    import contextlib
    import canon
    import routers.settings as settings
    conn, fake, ai_canon, monkeypatch = node
    _answers(monkeypatch, ai_canon, "med")
    ai_canon.ai_canonize()
    loading = contextlib.contextmanager(lambda: (yield False))
    held = canon._dump_lock_held

    monkeypatch.setattr(canon, "_dump_lock_held", loading)
    assert ai_canon.apply_pick("Jon", JON) == {"outcome": "waits", "wait": "catalogue"}
    assert [(p["approved"], p["wait"]) for p in ai_canon.not_sure_picks()] == [(True, "catalogue")]
    ai_canon.undo_apply("Jon", JON)
    with conn.cursor() as cur:
        assert _approved(cur) == []

    monkeypatch.setattr(canon, "_dump_lock_held", held)
    assert ai_canon.apply_pick("Jon", JON) == {"outcome": "applied"}
    monkeypatch.setattr(canon, "_dump_lock_held", loading)
    out = settings.undo_ai_canon_picks(settings.AiCanonUndo(of="apply", picks=[
        {"kind": "artist", "key": "Jon", "mbid": JON}, {"kind": "artist", "key": "Nobody", "mbid": OTHER_JON}]))
    assert out == {"results": [
        {"outcome": "error", "error": "the MusicBrainz catalogue is loading; try again when it has loaded"},
        {"outcome": "undone"}]}
    with conn.cursor() as cur:
        assert _verdicts(cur) == [("Jon", JON, "owner")]
    monkeypatch.setattr(canon, "_dump_lock_held", held)
    ai_canon.undo_apply("Jon", JON)
    with conn.cursor() as cur:
        assert _verdicts(cur) == [] and _on(cur) == ["Jon"]


def test_an_apply_whose_reading_lacks_an_answer_waits_and_never_settles_the_name(node):
    """On a node fed by slices a name whose reading lacks MusicBrainz's
    answer for a candidate is not undecided yet, nor decided: his Apply
    waits for that answer under his yes — its arrival wakes the name
    (subject ai_canon) — and lands when it is here."""
    import mb_answers
    conn, fake, ai_canon, monkeypatch = node
    woken = []
    monkeypatch.setitem(mb_answers._wakers, "ai_canon", woken.extend)
    _answers(monkeypatch, ai_canon, "med")
    ai_canon.ai_canonize()
    third = mbid()
    with conn.cursor() as cur:
        Slice(cur).artist(third, "Jon")
    fake.artist(third, "Jon", disambiguation="a third Jon")

    assert ai_canon.apply_pick("Jon", JON) == {"outcome": "waits", "wait": "answers"}

    with conn.cursor() as cur:
        assert _memo(cur) == [("Jon", "unsure", "med", JON)] and _approved(cur) == ["Jon"]
        jon = _artist_id(cur, "Jon")
    for _ in range(3):
        drain()
        ai_canon._residue(None)
    assert jon in woken
    assert ai_canon.land_approved() == 1
    with conn.cursor() as cur:
        assert _verdicts(cur) == [("Jon", JON, "owner")]


def test_an_apply_on_a_pick_a_run_applied_first_offers_no_undo(node):
    """The list he tapped was drawn before a run applied the same pick: it
    stands applied, and his Undo would have nothing of his to withdraw."""
    conn, fake, ai_canon, monkeypatch = node
    _answers(monkeypatch, ai_canon, "high")
    ai_canon.ai_canonize()
    assert ai_canon.apply_pick("Jon", JON) == {"outcome": "applied", "undo": False}


def test_an_apply_on_a_pick_that_changed_or_a_name_settled_since_applies_nothing(node):
    """The row he tapped is no longer the memo's pick, or the name was settled
    without the AI, or another source now links the row to another artist:
    nothing is applied, and each says which."""
    conn, fake, ai_canon, monkeypatch = node
    _answers(monkeypatch, ai_canon, "med")
    ai_canon.ai_canonize()

    assert ai_canon.apply_pick("Jon", OTHER_JON) == {"outcome": "changed"}
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO artist_mbids (mbid, artist_id, confidence)
                       SELECT %s, id, 'overlap_verified' FROM artists WHERE name = 'Jon'""", (OTHER_JON,))
    assert ai_canon.apply_pick("Jon", JON) == {"outcome": "linked"}
    with conn.cursor() as cur:
        assert _memo(cur) == [("Jon", "binding", "med", JON)] and _verdicts(cur) == []
    assert ai_canon.not_sure_picks() == []


def test_a_skip_is_asked_again_only_when_what_the_model_is_shown_changes(node):
    conn, fake, ai_canon, monkeypatch = node
    prompts = _answers(monkeypatch, ai_canon, "low", pick="SKIP")

    assert ai_canon.ai_canonize()["skipped"] == 1
    with conn.cursor() as cur:
        assert _memo(cur) == [("Jon", "skip", "low", None)]
    assert ai_canon.ai_canonize()["remembered"] == 1 and len(prompts) == 1

    with conn.cursor() as cur:
        cur.execute("INSERT INTO genres (id, name) VALUES (gen_random_uuid(), 'Progressive Rock') RETURNING id")
        genre = cur.fetchone()[0]
        cur.execute("INSERT INTO album_genres (album_id, genre_id, source) SELECT id, %s, 'musicbrainz' FROM albums",
                    (genre,))

    assert ai_canon.ai_canonize()["skipped"] == 1 and len(prompts) == 2
    assert "genres: Progressive Rock" in prompts[1]


def test_a_name_waits_for_musicbrainz_answers_and_is_shown_only_what_musicbrainz_answered(node):
    """On a node fed by slices the slice's rows only nominate: an artist
    MusicBrainz sorts under "Jon" is a candidate of the library's "Jon" once
    MusicBrainz has answered for it — the artist, its groups, and, its group
    holding the copy's album, the release the pick order takes, each a lookup
    by MBID in the one queue under the subject ai_canon. Until then the name
    waits (out of the residue), and the answers' arrival lets a run of it ask
    the model, which sees MusicBrainz's name and the recording's length, never
    the slice's spelling."""
    import mb_answers
    from mb_fakes import credit
    conn, fake, ai_canon, monkeypatch = node
    vale, group, release, recording = mbid(), mbid(), mbid(), mbid()
    wren, wren_group, forged = mbid(), mbid(), mbid()
    with conn.cursor() as cur:
        s = Slice(cur)
        own = s.credit((s.artist(vale, "Jon Vael", sort_name="Jon"), "Jon Vael"))
        rg = s.release_group(group, "The Friends of Mr. Cairo", own)
        s.release(release, "The Friends of Mr. Cairo", rg, own, [("State of Independence", 471000, recording)])
        # a group holding the copy's album whose releases no slice brought:
        # shown without recordings, never waited for
        s.release_group(wren_group, "The Friends of Mr. Cairo",
                        s.credit((s.artist(wren, "Jon Wren", sort_name="Jon"), "Jon Wren")))
        # the slice says MusicBrainz sorts this one under "Jon"; MusicBrainz does not
        s.artist(forged, "Forged Name", sort_name="Jon")
        cur.execute("SELECT id::text FROM artists WHERE name = 'Jon'")
        jon = cur.fetchone()[0]
    fake.artist(vale, "Jon Vale", sort_name="Jon", disambiguation="answered by MusicBrainz")
    fake.artist(wren, "Jon Wren", sort_name="Jon")
    fake.release_group(wren_group, "The Friends of Mr. Cairo", credit(("Jon Wren", wren)))
    fake.artist(forged, "Forged Name", sort_name="Name, Forged")
    fake.release_group(group, "The Friends of Mr. Cairo", credit(("Jon Vale", vale)))
    fake.release(release, "The Friends of Mr. Cairo", group, credit(("Jon Vale", vale)),
                 [{"title": "State of Independence", "length": 471000, "recording": recording}])
    prompts = _answers(monkeypatch, ai_canon, "high", pick=vale)

    stats = ai_canon.ai_canonize()

    assert (stats["waiting"], prompts) == (1, [])
    assert mb_answers.waiting("ai_canon", jon) and ai_canon._residue(None) == []
    for _ in range(8):
        drain()
        if not mb_answers.waiting("ai_canon", jon):
            stats = ai_canon.ai_canonize(artists={jon})
            if prompts:
                break
    assert prompts, "the name was never asked once MusicBrainz had answered"
    assert {("artist", vale), ("release", release)} <= set(fake.asked)
    assert (f"GID={vale} Jon Vale (answered by MusicBrainz) [sort name] groups 1: The Friends of Mr. Cairo"
            " | ALBUM: The Friends of Mr. Cairo | recordings: State of Independence 7:51") in prompts[-1]
    assert "Jon Vael" not in prompts[-1]
    assert f"GID={wren} Jon Wren [sort name] groups 1: The Friends of Mr. Cairo | ALBUM: The Friends of Mr. Cairo\n" \
        in prompts[-1]
    assert forged not in prompts[-1]
    assert stats["canonized"] == 1
    with conn.cursor() as cur:
        assert _on(cur) == ["Jon Vale"]


def test_a_remembered_pick_musicbrainz_no_longer_answers_for_is_asked_again(node):
    """The owner's Apply weighs a remembered med pick by MusicBrainz's answer
    for it now: a proposed artist (none of the candidates shown, so no part
    of the digest) MusicBrainz no longer answers for leaves the memo — his
    yes kept while the answer was asked again lands nothing — and the next
    run asks the name again."""
    conn, fake, ai_canon, monkeypatch = node
    _answered(ANDERSON)
    prompts = _answers(monkeypatch, ai_canon, "med", pick="PROPOSE: Jon Anderson")
    assert ai_canon.ai_canonize()["unsure"] == 1
    from db_pool import db_execute
    # MusicBrainz forgets the artist: its answer here, aged, is asked again
    # and answers 404
    fake.entities["artist"].pop(ANDERSON)
    db_execute("UPDATE mbws_answers SET answered_at = answered_at - interval '10 years' WHERE mbid = %s::uuid",
               (ANDERSON,))

    assert ai_canon.apply_pick("Jon", ANDERSON) == {"outcome": "waits", "wait": "answers"}
    drain()
    assert ai_canon.land_approved() == 0
    with conn.cursor() as cur:
        assert _memo(cur) == [] and _bound(cur) == []
    stats = ai_canon.ai_canonize()

    assert (stats["canonized"], len(prompts)) == (0, 2)


def test_a_pick_the_guard_refused_is_weighed_again_when_musicbrainz_comes_to_hold_the_name(node):
    """The guard reads what MusicBrainz holds of the pick, which the model is
    not shown: a refused pick is remembered, not asked again, and weighed
    again by the guard alone each run — applied once MusicBrainz's answer
    lists the library's name for that artist."""
    import mb_answers
    from db_pool import db_execute
    conn, fake, ai_canon, monkeypatch = node
    kitaro = mbid()
    with conn.cursor() as cur:
        Slice(cur).artist(kitaro, "Kitaro")
        _fetched(cur, "kitaro", kitaro)
    fake.artist(kitaro, "Kitaro")
    _answered(kitaro)
    prompts = _answers(monkeypatch, ai_canon, "high", pick="PROPOSE: Kitaro")

    assert ai_canon.ai_canonize()["guard_rejected"] == 1
    with conn.cursor() as cur:
        assert _memo(cur) == [("Jon", "guard", "high", kitaro)]
    assert ai_canon.ai_canonize()["canonized"] == 0 and len(prompts) == 1

    fake.artist(kitaro, "Kitaro", aliases=["Jon"])
    db_execute("DELETE FROM mbws_answers WHERE mbid = %s::uuid", (kitaro,))
    mb_answers.enqueue([("artist", kitaro)], mb_answers.PRIORITY_OWNED)
    drain()

    assert ai_canon.ai_canonize()["canonized"] == 1 and len(prompts) == 1
    with conn.cursor() as cur:
        assert _bound(cur) == [("Kitaro", kitaro, "ai")] and _memo(cur) == []


def test_a_name_whose_context_cannot_be_read_is_that_names_error_and_the_run_goes_on(node):
    conn, fake, ai_canon, monkeypatch = node
    neon = mbid()
    with conn.cursor() as cur:
        Slice(cur).artist(neon, "Neon Overdrive")
        Library(cur, "Neon Overdrive").album("Retro Nights", [("Drive", 250)])
        cur.execute("""UPDATE media_files SET raw_artist = 'Neon Overdrive', raw_track_name = 'Drive',
                                              raw_album = 'Retro Nights' WHERE raw_artist IS NULL""")
    fake.artist(neon, "Neon Overdrive")
    real = ai_canon._context

    def context(artist_id, gids, name=None, asks=None):
        if name == "Jon":
            raise RuntimeError("unreadable")
        return real(artist_id, gids, name, asks)
    monkeypatch.setattr(ai_canon, "_context", context)
    prompts = _answers(monkeypatch, ai_canon, "low", pick="SKIP")

    stats = ai_canon.ai_canonize()

    assert stats["errors"] == 1
    assert all('"Jon"' not in p for p in prompts)


def test_a_special_purpose_artist_is_never_a_pick(node):
    """MusicBrainz's special-purpose artists ([anonymous], Various Artists,
    …) are the canon's one list (canon.positional): proposed, refused."""
    from canon.positional import SPECIAL_PURPOSE_ARTISTS
    conn, fake, ai_canon, monkeypatch = node
    anonymous = SPECIAL_PURPOSE_ARTISTS[1]
    with conn.cursor() as cur:
        Slice(cur).artist(anonymous, "[anonymous]")
    fake.artist(anonymous, "[anonymous]", aliases=["Jon"])
    _answered(anonymous)
    _model(monkeypatch, ai_canon, "PROPOSE: [anonymous]")

    stats = ai_canon.ai_canonize()

    # A bracketed special name is one the slice pool never asks: no pick,
    # never a wait nobody ends
    assert (stats["canonized"], stats["skipped"], stats["waiting"]) == (0, 1, 0)
    with conn.cursor() as cur:
        assert _bound(cur) == [] and _on(cur) == ["Jon"]
        cur.execute("SELECT count(*) FROM ai_slice_asks")
        assert cur.fetchone() == (0,)


def test_the_models_answer_is_read_for_what_it_decides_and_nothing_else(node):
    """A GID written as the prompt writes it, braced or upper-case, is that
    GID; an answer element that is no decision is none, and the run goes on."""
    conn, fake, ai_canon, monkeypatch = node

    def ask(prompt, model, provider):
        return ["prose", {"n": [1], "pick": JON}, {"n": 1, "pick": {"gid": JON}},
                {"n": 1, "pick": "GID={" + JON.upper() + "}", "conf": "high", "why": {"folder": "Jon"}}]
    monkeypatch.setattr(ai_canon, "_ask", ask)

    stats = ai_canon.ai_canonize()

    assert (stats["canonized"], stats["errors"]) == (1, 0)
    with conn.cursor() as cur:
        assert _bound(cur) == [("Jon", JON, "ai")]


def test_a_proposed_name_is_one_artist_only_in_its_own_slice(node):
    """A slice row that came as another name's co-credit is no proof the
    proposed name has no other artist: the name's own slice is asked, the
    proposing name waits for it (out of the residue, no timer), and its
    arrival runs the name again — two artists of that name now, and an
    ambiguous proposal is not applied."""
    from desktop.p2p.mb_slice_queries import pending_slice_names
    from routers import settings as settings_router
    conn, fake, ai_canon, monkeypatch = node
    quill, other_quill = mbid(), mbid()
    with conn.cursor() as cur:
        Slice(cur).artist(quill, "Jon Quill")
    fake.artist(quill, "Jon Quill")
    _answered(quill)
    prompts = _model(monkeypatch, ai_canon, "PROPOSE: Jon Quill")

    stats = ai_canon.ai_canonize()

    assert (stats["canonized"], stats["waiting"]) == (0, 1)
    assert ai_canon._residue(None) == [] and ai_canon.waiting_names() == 1
    assert "jon quill" in pending_slice_names(conn, limit=1000)
    with conn.cursor() as cur:
        assert _bound(cur) == [] and _memo(cur) == []

    woken = []
    monkeypatch.setattr(settings_router, "start_aicanon_job", lambda **kw: woken.append(kw["artists"]))
    ai_canon.wake_slices()
    assert woken == []
    with conn.cursor() as cur:
        Slice(cur).artist(other_quill, "Jon Quill")
        _fetched(cur, "jon quill", quill, other_quill)
    fake.artist(other_quill, "Jon Quill")
    ai_canon.wake_slices()
    [artists] = woken

    stats = ai_canon.ai_canonize(artists=artists)

    assert (stats["canonized"], stats["skipped"], len(prompts)) == (0, 1, 2)
    with conn.cursor() as cur:
        assert _bound(cur) == [] and _on(cur) == ["Jon"]


def test_a_settle_that_fails_leaves_no_verdict_and_the_name_in_the_residue(node):
    """The verdict and the settle it drives are one transaction."""
    from canon import occurrence
    conn, fake, ai_canon, monkeypatch = node
    _model(monkeypatch, ai_canon, "PROPOSE: Jon Anderson")
    _answered(ANDERSON)
    real = occurrence.settle_copies

    def settle(db, *a, **kw):
        real(db, *a, **kw)
        raise RuntimeError("the settle failed")
    monkeypatch.setattr(occurrence, "settle_copies", settle)

    stats = ai_canon.ai_canonize()

    assert (stats["canonized"], stats["errors"]) == (0, 1)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM ai_artist_verdicts")
        assert cur.fetchone() == (0,)
        assert _bound(cur) == [] and _on(cur) == ["Jon"]
    assert [a["name"] for a in ai_canon._residue(None)] == ["Jon"]


def test_a_pick_against_another_sources_link_is_held_for_the_owner(node):
    """The row is linked by the content tier to one artist and the AI picks
    another: the two disagree, so nothing is applied — the pick is held "not
    sure" (memo kind binding, no row of the "Not sure" list), the row keeps
    its one link, and the name is asked again when what links it changes."""
    conn, fake, ai_canon, monkeypatch = node
    prompts = _model(monkeypatch, ai_canon, JON)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO artist_mbids (mbid, artist_id, confidence)
                       SELECT %s, id, 'overlap_verified' FROM artists WHERE name = 'Jon'""", (OTHER_JON,))

    stats = ai_canon.ai_canonize()

    assert (stats["canonized"], stats["unsure"]) == (0, 1)
    with conn.cursor() as cur:
        assert _bound(cur) == [("Jon", OTHER_JON, "overlap_verified")]
        assert _memo(cur) == [("Jon", "binding", "high", JON)]
    assert ai_canon.not_sure_picks() == []
    assert ai_canon.apply_pick("Jon", JON) == {"outcome": "changed"}
    assert ai_canon.ai_canonize()["canonized"] == 0 and len(prompts) == 1

    with conn.cursor() as cur:
        cur.execute("DELETE FROM artist_mbids")
    assert ai_canon.ai_canonize()["canonized"] == 1 and len(prompts) == 2
    with conn.cursor() as cur:
        assert _bound(cur) == [("Jon", JON, "ai")]


def test_the_owners_apply_of_a_proposal_lands_the_artist_he_was_shown(node):
    """A proposal remembered "not sure" is the MusicBrainz artist the list
    shows him, by its MBID and caption: his Apply lands that artist, though
    the name's slice fetched again now holds a second artist of the name —
    the closed world a model's proposed NAME needs, not his pick of one."""
    conn, fake, ai_canon, monkeypatch = node
    _answered(ANDERSON)
    prompts = _answers(monkeypatch, ai_canon, "med", pick="PROPOSE: Jon Anderson")
    assert ai_canon.ai_canonize()["unsure"] == 1
    other = mbid()
    with conn.cursor() as cur:
        Slice(cur).artist(other, "Jon Anderson")
        cur.execute("DELETE FROM slice_index WHERE key = 'jon anderson'")
        _fetched(cur, "jon anderson", ANDERSON, other)
    assert [(p["to"], p["about"]) for p in ai_canon.not_sure_picks()] == [("Jon Anderson", "Yes singer, solo")]

    assert ai_canon.apply_pick("Jon", ANDERSON) == {"outcome": "applied"}

    with conn.cursor() as cur:
        assert _bound(cur) == [("Jon Anderson", ANDERSON, "ai")] and _verdicts(cur) == [("Jon", ANDERSON, "owner")]
    assert len(prompts) == 1


def test_a_verdict_whose_copies_wait_waits_with_them(node):
    """The settle moved nothing (its copies wait on MusicBrainz): the verdict
    is not kept — it would settle later with no link —, the name is counted
    waiting, and nothing is remembered."""
    from canon import occurrence
    conn, fake, ai_canon, monkeypatch = node
    _answered(ANDERSON)
    _model(monkeypatch, ai_canon, "PROPOSE: Jon Anderson")
    monkeypatch.setattr(occurrence, "settle_copies", lambda db, *a, **kw: {"copies": 0, "moved": 0})

    stats = ai_canon.ai_canonize()

    assert (stats["canonized"], stats["waiting"], stats["errors"]) == (0, 1, 0)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM ai_artist_verdicts")
        assert cur.fetchone() == (0,)
        assert _bound(cur) == [] and _memo(cur) == []


def test_a_pick_that_is_one_of_the_rows_links_is_applied_and_a_link_not_answered_waits(node):
    """Namesake rows hold several links: a pick that is one of them agrees.
    On a node fed by slices a link whose answer is not here is asked, and the
    pick waits for it; a link MusicBrainz does not know is no source."""
    import mb_answers
    conn, fake, ai_canon, monkeypatch = node
    prompts = _model(monkeypatch, ai_canon, JON)
    stale = mbid()
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO artist_mbids (mbid, artist_id, confidence)
                       SELECT m, id, 'overlap_verified' FROM artists, unnest(%s::uuid[]) m
                        WHERE name = 'Jon'""", ([stale],))

    stats = ai_canon.ai_canonize()

    assert (stats["canonized"], stats["waiting"]) == (0, 1)
    with conn.cursor() as cur:
        cur.execute("SELECT id::text FROM artists WHERE name = 'Jon'")
        assert mb_answers.waiting("ai_canon", cur.fetchone()[0])
    drain()     # MusicBrainz answers 404 for the stale link: no source
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO artist_mbids (mbid, artist_id, confidence)
                       SELECT %s, id, 'overlap_verified' FROM artists WHERE name = 'Jon'""", (OTHER_JON,))
        cur.execute("""INSERT INTO artist_mbids (mbid, artist_id, confidence)
                       SELECT %s, id, 'overlap_verified' FROM artists WHERE name = 'Jon'""", (JON,))

    assert ai_canon.ai_canonize()["canonized"] == 1 and len(prompts) == 2


def test_a_run_held_between_names_says_why_until_the_wait_ends(node):
    """B-296: the hold between names says the hours' line at its start, the
    music's when it comes, the hours' again when it goes, and None at the
    wait's end — what the run's strip shows while it waits."""
    import threading
    import time
    from desktop.p2p import load_meter
    conn, fake, ai_canon, monkeypatch = node
    _model(monkeypatch, ai_canon, JON)
    said, switch = [], load_meter.listening

    def until(n):
        deadline = time.monotonic() + 5
        while len(said) < n and time.monotonic() < deadline:
            time.sleep(0.01)
        return len(said) == n
    quiet = "Waits for the quiet hours to end at 08:00"
    switch.set_quiet("08:00")
    run = threading.Thread(target=lambda: list(ai_canon.ai_canonize_stream(dry_run=True, said=said.append)),
                           daemon=True)
    run.start()
    assert until(1)
    switch.set(True)
    assert until(2)
    switch.set(False)
    assert until(3)
    switch.set_quiet(None)
    run.join(5)
    assert not run.is_alive()
    assert said == [quiet, load_meter.LISTENING_WAIT, quiet, None]


# ── what never leaves the node, and a run that writes nothing ─────────────

def test_the_ais_artist_mbid_never_leaves_and_the_cascades_verification_lets_it(node, scratch_dsn):
    """B-433 (B-256: AI verdicts are local and never travel): the share
    export and the seed write no artist MBID the AI canon gave, no album
    credit naming it and no MusicBrainz word or type read through it (a
    wrong pick would send a wrong gender). The cascade's verification of the
    same pair raises it to its own — never another artist's — and from then
    on it travels as any verified link."""
    import psycopg2
    import seed_export
    from canon import content
    conn, fake, ai_canon, monkeypatch = node
    _answered(ANDERSON)
    _model(monkeypatch, ai_canon, "PROPOSE: Jon Anderson")
    assert ai_canon.ai_canonize()["canonized"] == 1
    with conn.cursor() as cur:
        cur.execute("""SELECT aa.album_id::text, aa.artist_id::text FROM album_artists aa
                         JOIN artists a ON a.id = aa.artist_id WHERE a.name = 'Jon Anderson'""")
        (album, anderson), = cur.fetchall()
        # the residue's bind credits the album to the artist's one MBID;
        # MusicBrainz says the man he is
        cur.execute("UPDATE album_artists SET mbid = %s WHERE artist_id = %s", (ANDERSON, anderson))
        cur.execute("UPDATE mb_artist SET type = 1, gender = 1 WHERE gid = %s", (ANDERSON,))
        cur.execute("SELECT apply_mb_artist_facts(ARRAY[%s::uuid])", (anderson,))
        cur.execute("SELECT artist_type::text, gender::text FROM artists WHERE id = %s", (anderson,))
        assert cur.fetchone() == ("solo", "male")            # the node's own reading keeps it
        other = str(mbid())
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Someone Else')", (other,))

    def exported():
        out = psycopg2.connect(scratch_dsn)
        try:
            s = dict(seed_export.structural_sections(out, [album], [], [anderson]))
        finally:
            out.close()
        (artist,) = s["artists"]
        return ([(r["mbid"], r["confidence"]) for r in s["artist_mbids"]],
                [r["mbid"] for r in s["album_artists"]],
                (artist["artist_type"], artist["gender"], artist["mb_gender"]))

    assert exported() == ([], [None], ("unknown", "unknown", "unknown"))

    # another artist's plan never takes the AI's link, nor raises it
    content.apply_artist(other, "Someone Else", {"albums": [], "artist_mbids": [ANDERSON]})
    with conn.cursor() as cur:
        assert _bound(cur) == [("Jon Anderson", ANDERSON, "ai")]
    # the artist's own plan verifies the pair: the cascade's link now
    content.apply_artist(anderson, "Jon Anderson", {"albums": [], "artist_mbids": [ANDERSON]})
    with conn.cursor() as cur:
        assert _bound(cur) == [("Jon Anderson", ANDERSON, "overlap_verified")]
    assert exported() == ([(ANDERSON, "overlap_verified")], [ANDERSON], ("solo", "male", "male"))


@pytest.mark.parametrize("tier", ("ai", "phantom"))
def test_a_collision_merge_moves_a_namesakes_link_at_its_own_tier(node, tier):
    """B-433: a merge on an MBID collision carries the merged-away artist's
    other MBIDs to the row that stays at their own tier — a move verifies
    nothing. Until 2026-12-14 each came back 'overlap_verified': the AI
    canon's (or a phantom's) link laundered into one that travels."""
    from canon.content import merge_collisions
    from desktop.p2p import mb_asks
    from uuid_utils import artist_uuid
    conn, fake, ai_canon, monkeypatch = node
    band, namesake = mbid(), mbid()
    with conn.cursor() as cur:
        cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, '\"1\"') ON CONFLICT DO NOTHING",
                    (mb_asks.DUMP_MARKER,))
        Slice(cur).artist(band, "The Wave Boys")
        held = Library(cur, "The Wave Boys")
        album = held.album("Surf Days", [("Tide", 180)])
        cur.execute("UPDATE album_artists SET mbid = %s WHERE album_id = %s", (band, album))
        stray = str(artist_uuid("Wave Boys"))
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Wave Boys')", (stray,))
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                    "VALUES (%s, %s, 'overlap_verified'), (%s, %s, %s)", (band, stray, namesake, stray, tier))
    merge_collisions(dry_run=False, waiting=set(), artist_ids=[stray, held.id])
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM artists WHERE id = %s", (stray,))
        assert cur.fetchone() == (0,)
        cur.execute("SELECT mbid::text, artist_id::text, confidence::text FROM artist_mbids "
                    "WHERE mbid IN (%s, %s)", (band, namesake))
        assert sorted(cur.fetchall()) == sorted([(band, held.id, "overlap_verified"), (namesake, held.id, tier)])


def test_a_dry_run_on_a_slice_fed_node_asks_musicbrainz_nothing_for_an_artist(node):
    """B-435: a dry run queues nothing on any tier. A name whose candidate
    MusicBrainz has not answered for is counted, never asked for — neither
    the reading's own asks (the artist) nor the context's (its groups and
    their release) — and waits under no subject; a run asks them."""
    import mb_answers
    from mb_fakes import credit
    conn, fake, ai_canon, monkeypatch = node
    vale, group, release, recording = mbid(), mbid(), mbid(), mbid()
    with conn.cursor() as cur:
        s = Slice(cur)
        own = s.credit((s.artist(vale, "Jon Vale", sort_name="Jon"), "Jon Vale"))
        rg = s.release_group(group, "The Friends of Mr. Cairo", own)
        s.release(release, "The Friends of Mr. Cairo", rg, own, [("State of Independence", 471000, recording)])
        cur.execute("SELECT id::text FROM artists WHERE name = 'Jon'")
        jon = cur.fetchone()[0]
    fake.artist(vale, "Jon Vale", sort_name="Jon")
    fake.release_group(group, "The Friends of Mr. Cairo", credit(("Jon Vale", vale)))
    fake.release(release, "The Friends of Mr. Cairo", group, credit(("Jon Vale", vale)),
                 [{"title": "State of Independence", "length": 471000, "recording": recording}])
    prompts = _answers(monkeypatch, ai_canon, "high", pick=vale)

    def asked():
        with conn.cursor() as cur:
            cur.execute("SELECT kind::text, mbid::text FROM mbws_queue WHERE mbid IN (%s, %s, %s)",
                        (vale, group, release))
            queued = sorted(cur.fetchall())
            cur.execute("SELECT count(*) FROM mbws_waiters WHERE subject_key = %s", (jon,))
            return queued, cur.fetchone()[0]

    assert ai_canon.ai_canonize(dry_run=True)["canonized"] == 0
    assert asked() == ([], 0) and prompts == []
    # the reading's own answers in (as a pass of the algorithmic canon asks
    # them): what is left to ask is the context's, under the subject ai_canon
    for _ in range(4):
        ai_canon._residue(None)
        drain()
    assert ai_canon.ai_canonize(dry_run=True)["waiting"] == 1
    assert asked() == ([], 0) and prompts == [] and not mb_answers.waiting("ai_canon", jon)

    assert ai_canon.ai_canonize()["waiting"] == 1 and prompts == []
    assert mb_answers.waiting("ai_canon", jon) and asked()[0]


# ── the "Not sure" list, as the master's five would show it ───────────────

def _guest(cur, name, album_id, title, n):
    """`name`'s one track on another artist's album (a guest, a compilation)."""
    from uuid_utils import track_uuid
    lib = mb_fakes.Library(cur, name)
    tid = str(track_uuid(title, name))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tid, title))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (tid, lib.id))
    cur.execute("""INSERT INTO media_files (track_id, album_variant_id, file_path, sample_rate, bit_depth,
                                            duration_seconds, track_number, disc_number)
                   SELECT %s, id, directory_path || '/' || %s || '.flac', 44100, 16, 200, %s, 1
                     FROM album_variants WHERE album_id = %s""", (tid, n, n, album_id))


def test_the_list_shows_the_masters_five_and_the_joint_note_on_its_two_joint_credits(node):
    """The master's five picks of 2026-12-17 (AI-CANON-UNSURE-1 § 4.4), each
    one track among other artists': MusicBrainz's caption (its comment, else
    type · area — no dates from its answers), the files the verdict would
    move, fairly sure first, and the joint-credit note on exactly the two
    credits whose pick is their first artist."""
    import mb_answers
    conn, fake, ai_canon, monkeypatch = node
    five = [("E-Mantra & XOA", "E‐Mantra", "Stapanii Timpului", "med", {"disambiguation":
             "Romanian goa trance, downtempo and ambient project"}),
            ("Ohashi Trio", "大橋トリオ", "ALL TIME SUPER GUEST", "med", {"type_": "Person", "area": "Japan"}),
            ("R. Goodwin", "Ron Goodwin", "5", "med", {"disambiguation": "English composer"}),
            ("Soil & ''Pimp'' Sessions with Tomoyasu Hotei", "SOIL&“PIMP”SESSIONS", "ALL TIME SUPER GUEST",
             "med", {"type_": "Group", "area": "Japan"}),
            ("B.Darin", "Bobby Darin", "5", "low", {"type_": "Person", "area": "United States"})]
    gids = {}
    with conn.cursor() as cur:
        hosts = {title: mb_fakes.Library(cur, f"Host of {title}").album(title, [("Opening", 200)])
                 for title in {f[2] for f in five}}
        for n, (name, mb_name, title, conf, about) in enumerate(five, start=2):
            gids[name] = fake.artist(mbid(), mb_name, **about)
            _guest(cur, name, hosts[title], f"Track {n}", n)
            cur.execute("""INSERT INTO ai_artist_abstentions (name, digest, kind, conf, mbid, why)
                           VALUES (%s, 'x', 'unsure', %s, %s, 'as stored')""", (name, conf, gids[name]))
    mb_answers.enqueue([("artist", g) for g in gids.values()], mb_answers.PRIORITY_OWNED)
    drain()

    picks = ai_canon.not_sure_picks()

    assert [(p["name"], p["to"], p["about"], p["files"], p["joint"], p["conf"]) for p in picks] == [
        ("E-Mantra & XOA", "E‐Mantra", "Romanian goa trance, downtempo and ambient project",
         [{"title": "Stapanii Timpului", "tracks": 1, "whole": False}], "first", "med"),
        ("Ohashi Trio", "大橋トリオ", "Person · Japan",
         [{"title": "ALL TIME SUPER GUEST", "tracks": 1, "whole": False}], None, "med"),
        ("R. Goodwin", "Ron Goodwin", "English composer",
         [{"title": "5", "tracks": 1, "whole": False}], None, "med"),
        ("Soil & ''Pimp'' Sessions with Tomoyasu Hotei", "SOIL&“PIMP”SESSIONS", "Group · Japan",
         [{"title": "ALL TIME SUPER GUEST", "tracks": 1, "whole": False}], "first", "med"),
        ("B.Darin", "Bobby Darin", "Person · United States",
         [{"title": "5", "tracks": 1, "whole": False}], None, "low")]
    # a credit whose pick is not its first artist; one MusicBrainz holds whole
    assert ai_canon._joint("XOA & E-Mantra", gids["E-Mantra & XOA"], "E‐Mantra", True) == "other"
    assert ai_canon._joint("E‐Mantra", gids["E-Mantra & XOA"], "E‐Mantra", True) is None


def test_on_a_dump_node_the_caption_carries_the_years():
    """The dump's rows: type · area · the years, "1936–1973" or "1978–"
    while it has no end; its comment where it has one."""
    from canon import ai_canon
    assert ai_canon._caption("", "Person", "United States", 1936, 1973) == "Person · United States · 1936–1973"
    assert ai_canon._caption(None, "Person", "Japan", 1978, None) == "Person · Japan · 1978–"
    assert ai_canon._caption("English composer", "Person", "United Kingdom", 1925, 2003) == "English composer"
    assert ai_canon._caption("", None, None, None, None) == ""
