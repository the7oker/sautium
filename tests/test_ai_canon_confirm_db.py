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

    def ask_now(items, priority=mb_answers.PRIORITY_PERSON, timeout=15.0):
        mb_answers.enqueue(items, priority)
        drain()
        return all((a := mb_answers.answer(*i)) and a.fresh for i in items)

    monkeypatch.setattr(mb_answers, "ask_now", ask_now)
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
        {"gid": OTHER_JON, "name": "Jon", "comment": "Danish rapper"},
        {"gid": JON, "name": "Jon", "comment": "Yes singer"}]
    assert item["evidence"]["albums"] == "The Friends of Mr. Cairo" and set(item["evidence"]) == {
        "albums", "genres", "folder"}

    # A pick whose name does not correspond to the library's: refused by the guard, and said so
    kitaro = mbid()
    with conn.cursor() as cur:
        Slice(cur).artist(kitaro, "Kitaro")
    fake.artist(kitaro, "Kitaro", disambiguation="Japanese composer")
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
    conn, fake, ai_canon, monkeypatch = node
    _model(monkeypatch, ai_canon, "PROPOSE: Jon Anderson")
    fake.artist(ANDERSON, "Jon Anderson of Yes")   # MusicBrainz does not carry the proposed name

    assert ai_canon.ai_canonize()["canonized"] == 0
    fake.artist(ANDERSON, "Jon Anderson")
    import mb_answers
    from db_pool import db_execute
    db_execute("DELETE FROM mbws_answers WHERE mbid = %s::uuid", (ANDERSON,))
    assert mb_answers.answer("artist", ANDERSON) is None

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
    # a SKIP leaves its name in the residue: asked again at the next run
    assert [r["name"] for r in ai_canon._residue(None)] == ["Jon"]
