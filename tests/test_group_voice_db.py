"""VOICE-BUILD (2026-12-10, the owner's word): a group's Gender is its
singer's voice — its OWN singers' (the group itself, the members MusicBrainz
names, past ones included; never a guest) as MusicBrainz credits them on its
recordings, lead credits first, at least five such recordings, else its
members' own vocal attributes, else none (mb_artist_voice). A Person keeps
MusicBrainz's gender; an Orchestra, an Other or a Character takes none. Until
the node holds a group's voice facts it keeps the bio's word, then changes
once and the bio's word goes (the window). F1: the Last.fm bio reads one
artist and she or he only (bio_gender_reading), and never a group.

The rows are shaped as MusicBrainz states them: link types 149 (vocal) and
103 (member of band), the vocal attribute tree under 3. The database is real
(conftest.scratch_dsn)."""

import itertools
import sys
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

PERSON, GROUP, ORCHESTRA, CHOIR = 1, 2, 5, 6
MALE, FEMALE = 1, 2
VOCAL, MEMBER = 149, 103
LEAD, SOPRANO, BACKGROUND, CHOIR_VOCALS, OTHER, SPOKEN, VOCALS = 4, 10, 12, 13, 461, 561, 3
GUITAR = 229

_ids = itertools.count(1000)


@pytest.fixture
def cur(scratch_dsn):
    import psycopg2
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("TRUNCATE artists, mb_artist, mb_artist_credit, mb_artist_credit_name, mb_recording, "
                  "mb_link, mb_link_attribute, mb_link_attribute_type, mb_l_artist_recording, "
                  "mb_l_artist_artist, mb_slice_fetches, slice_index, artist_bios CASCADE")
        c.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.db_version'")
        # The vocal attribute tree as the dump holds it (root 3)
        c.execute("""INSERT INTO mb_link_attribute_type (id, parent, root, child_order, gid, name) VALUES
                     (3, NULL, 3, 0, gen_random_uuid(), 'vocal'),
                     (4, 3, 3, 0, gen_random_uuid(), 'lead vocals'),
                     (10, 4, 3, 0, gen_random_uuid(), 'soprano vocals'),
                     (12, 3, 3, 0, gen_random_uuid(), 'background vocals'),
                     (13, 3, 3, 0, gen_random_uuid(), 'choir vocals'),
                     (461, 3, 3, 0, gen_random_uuid(), 'other vocals'),
                     (561, 461, 3, 0, gen_random_uuid(), 'spoken vocals')""")
        yield c
    conn.close()


def dump_node(cur) -> None:
    """A node with the dump loaded, its voice tables too: none is ever empty
    in a real dump, so each holds a row of nobody's here."""
    cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"20261205-002220\"')")
    cur.execute("INSERT INTO mb_link (id, link_type) VALUES (1, 149)")
    cur.execute("INSERT INTO mb_link_attribute (link, attribute_type) VALUES (1, 4)")
    cur.execute("INSERT INTO mb_l_artist_recording (id, link, entity0, entity1) VALUES (1, 1, 1, 1)")
    cur.execute("INSERT INTO mb_l_artist_artist (id, link, entity0, entity1) VALUES (1, 1, 1, 1)")


def mb_artist(cur, type_, gender=None, name="x") -> int:
    i = next(_ids)
    cur.execute("INSERT INTO mb_artist (id, gid, name, sort_name, type, gender) "
                "VALUES (%s, gen_random_uuid(), %s, %s, %s, %s)", (i, name, name, type_, gender))
    return i


def artist(cur, name: str, *mb_ids, bio=None) -> str:
    """An artist bound to the mb_artist rows `mb_ids`, the bio's word `bio`."""
    a = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name, bio_gender, gender) VALUES (%s, %s, %s::artist_gender, coalesce(%s, 'unknown')::artist_gender)",
                (a, name, bio, bio))
    for m in mb_ids:
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                    "SELECT gid, %s, 'name_exact' FROM mb_artist WHERE id = %s", (a, m))
    return a


def link(cur, link_type: int, *attributes) -> int:
    i = next(_ids)
    cur.execute("INSERT INTO mb_link (id, link_type, attribute_count, ended) VALUES (%s, %s, %s, FALSE)",
                (i, link_type, len(attributes)))
    for a in attributes:
        cur.execute("INSERT INTO mb_link_attribute (link, attribute_type) VALUES (%s, %s)", (i, a))
    return i


def member(cur, person: int, band: int, *attributes) -> None:
    cur.execute("INSERT INTO mb_l_artist_artist (id, link, entity0, entity1) VALUES (%s, %s, %s, %s)",
                (next(_ids), link(cur, MEMBER, *attributes), person, band))


def recording(cur, band: int, *singers) -> int:
    """A recording credited to `band`, sung by `singers` — (artist, *attributes)."""
    credit, rec = next(_ids), next(_ids)
    cur.execute("INSERT INTO mb_artist_credit (id, name, artist_count) VALUES (%s, 'x', 1)", (credit,))
    cur.execute("INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name, join_phrase) "
                "VALUES (%s, 0, %s, 'x', '')", (credit, band))
    cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit) VALUES (%s, gen_random_uuid(), 'r', %s)",
                (rec, credit))
    for singer, *attributes in singers:
        cur.execute("INSERT INTO mb_l_artist_recording (id, link, entity0, entity1) VALUES (%s, %s, %s, %s)",
                    (next(_ids), link(cur, VOCAL, *attributes), singer, rec))
    return rec


def recordings(cur, band: int, n: int, *singers) -> None:
    for _ in range(n):
        recording(cur, band, *singers)


def facts(cur, a: str) -> tuple:
    cur.execute("SELECT apply_mb_artist_facts(ARRAY[%s::uuid])", (a,))
    cur.execute("SELECT artist_type::text, gender::text, bio_gender::text FROM artists WHERE id = %s", (a,))
    return cur.fetchone()


def voice(cur, a: str):
    return facts(cur, a)[1]


# -- the group rule ---------------------------------------------------------------

def test_members_leading_abba_like_read_female(cur):
    dump_node(cur)
    band = mb_artist(cur, GROUP)
    agnetha, frida = mb_artist(cur, PERSON, FEMALE), mb_artist(cur, PERSON, FEMALE)
    bjorn, benny = mb_artist(cur, PERSON, MALE), mb_artist(cur, PERSON, MALE)
    for p in (agnetha, frida, bjorn, benny):
        member(cur, p, band)
    recordings(cur, band, 41, (agnetha, LEAD), (frida, LEAD), (bjorn, BACKGROUND))
    recordings(cur, band, 4, (bjorn, LEAD))
    recording(cur, band, (agnetha, LEAD), (bjorn, LEAD))
    abba = artist(cur, "ABBA", band, bio="mixed")

    assert facts(cur, abba) == ("band", "female", None)


def test_men_only_pink_floyd_like_read_male(cur):
    dump_node(cur)
    band = mb_artist(cur, GROUP)
    roger, david = mb_artist(cur, PERSON, MALE), mb_artist(cur, PERSON, MALE)
    member(cur, roger, band)
    member(cur, david, band, GUITAR)
    recordings(cur, band, 6, (roger,), (david, LEAD))
    floyd = artist(cur, "Pink Floyd", band, bio="mixed")

    assert voice(cur, floyd) == "male"


def test_both_on_most_recordings_roxette_like_read_mixed(cur):
    dump_node(cur)
    band = mb_artist(cur, GROUP)
    per, marie = mb_artist(cur, PERSON, MALE), mb_artist(cur, PERSON, FEMALE)
    member(cur, per, band)
    member(cur, marie, band)
    recordings(cur, band, 10, (per, LEAD), (marie, LEAD))
    recording(cur, band, (marie, LEAD))
    roxette = artist(cur, "Roxette", band)

    assert voice(cur, roxette) == "mixed"


def test_lead_credits_come_first_carpenters_like_read_female_not_mixed(cur):
    """Richard sings too, a plain "vocals" credit beside Karen's lead: counted
    alike, every recording would read both."""
    dump_node(cur)
    band = mb_artist(cur, GROUP)
    karen, richard = mb_artist(cur, PERSON, FEMALE), mb_artist(cur, PERSON, MALE)
    member(cur, karen, band)
    member(cur, richard, band)
    recordings(cur, band, 8, (karen, LEAD), (richard,))
    recordings(cur, band, 2, (karen,), (richard,))
    carpenters = artist(cur, "Carpenters", band)

    assert voice(cur, carpenters) == "female"


def test_both_counts_half_each_way_white_stripes_like_read_male(cur):
    dump_node(cur)
    band = mb_artist(cur, GROUP)
    jack, meg = mb_artist(cur, PERSON, MALE), mb_artist(cur, PERSON, FEMALE)
    member(cur, jack, band)
    member(cur, meg, band)
    recordings(cur, band, 3, (meg, LEAD))
    recordings(cur, band, 11, (jack, LEAD))
    recordings(cur, band, 3, (jack, LEAD), (meg, LEAD))
    stripes = artist(cur, "The White Stripes", band)

    assert voice(cur, stripes) == "male"


def test_guests_only_orbital_like_read_none(cur):
    dump_node(cur)
    band = mb_artist(cur, GROUP)
    paul, phil = mb_artist(cur, PERSON, MALE), mb_artist(cur, PERSON, MALE)
    member(cur, paul, band)
    member(cur, phil, band)
    guest = mb_artist(cur, PERSON, FEMALE)
    recordings(cur, band, 12, (guest, LEAD))
    orbital = artist(cur, "Orbital", band, bio="male")

    assert facts(cur, orbital) == ("band", "unknown", None)


def test_own_singers_on_three_recordings_tangerine_dream_like_read_none(cur):
    dump_node(cur)
    band = mb_artist(cur, GROUP)
    edgar = mb_artist(cur, PERSON, MALE)
    member(cur, edgar, band)
    recordings(cur, band, 3, (edgar,))
    recordings(cur, band, 30)
    td = artist(cur, "Tangerine Dream", band, bio="male")

    assert voice(cur, td) == "unknown"


def test_background_choir_and_spoken_credits_never_count(cur):
    dump_node(cur)
    band = mb_artist(cur, GROUP)
    her = mb_artist(cur, PERSON, FEMALE)
    member(cur, her, band)
    recordings(cur, band, 3, (her, BACKGROUND))
    recordings(cur, band, 3, (her, CHOIR_VOCALS))
    recordings(cur, band, 3, (her, SPOKEN))
    quiet = artist(cur, "Backing Band", band)

    assert voice(cur, quiet) == "unknown"


def test_a_voice_type_under_lead_vocals_is_a_lead_credit(cur):
    dump_node(cur)
    band = mb_artist(cur, GROUP)
    her, him = mb_artist(cur, PERSON, FEMALE), mb_artist(cur, PERSON, MALE)
    member(cur, her, band)
    member(cur, him, band)
    recordings(cur, band, 6, (her, SOPRANO), (him,))
    nightwish = artist(cur, "Nightwish", band)

    assert voice(cur, nightwish) == "female"


def test_members_attributes_alone_give_their_gender(cur):
    """No recording names a singer: the members MusicBrainz says lead, then
    the ones it says sing."""
    dump_node(cur)
    leads, sings = mb_artist(cur, GROUP), mb_artist(cur, GROUP)
    she, he1, he2 = (mb_artist(cur, PERSON, g) for g in (FEMALE, MALE, MALE))
    member(cur, she, leads, LEAD)
    member(cur, he1, leads, VOCALS)
    member(cur, he2, leads, GUITAR)
    member(cur, he1, sings, VOCALS)
    member(cur, he2, sings, VOCALS)
    member(cur, she, sings, BACKGROUND)
    a, b = artist(cur, "Lead Band", leads), artist(cur, "Singing Band", sings)

    assert (voice(cur, a), voice(cur, b)) == ("female", "male")


def test_a_choir_takes_its_voice_and_an_orchestra_none(cur):
    dump_node(cur)
    choir, orchestra = mb_artist(cur, CHOIR), mb_artist(cur, ORCHESTRA)
    women = [mb_artist(cur, PERSON, FEMALE) for _ in range(3)]
    for w in women:
        member(cur, w, choir, VOCALS)
    c, o = artist(cur, "Trio Mediaeval", choir), artist(cur, "Philharmonia", orchestra, bio="male")

    assert facts(cur, c)[:2] == ("other", "female")
    assert facts(cur, o) == ("orchestra", "unknown", "male")


def test_a_person_with_guest_singers_keeps_musicbrainzs_gender(cur):
    """Morricone-like: the recording rule never reaches a Person."""
    dump_node(cur)
    ennio = mb_artist(cur, PERSON, MALE)
    for _ in range(10):
        recording(cur, ennio, (mb_artist(cur, PERSON, FEMALE), LEAD))
    morricone = artist(cur, "Ennio Morricone", ennio, bio="female")

    assert facts(cur, morricone) == ("solo", "male", "female")


def test_a_group_bound_twice_counts_both_its_mbids(cur):
    dump_node(cur)
    one, two = mb_artist(cur, GROUP), mb_artist(cur, GROUP)
    she = mb_artist(cur, PERSON, FEMALE)
    member(cur, she, one)
    member(cur, she, two)
    recordings(cur, one, 3, (she, LEAD))
    recordings(cur, two, 2, (she, LEAD))
    twice = artist(cur, "Twice Bound", one, two)

    assert voice(cur, twice) == "female"


# -- the window -------------------------------------------------------------------

def test_a_dump_node_without_the_voice_tables_keeps_the_bios_word(cur):
    dump_node(cur)
    cur.execute("TRUNCATE mb_link_attribute_type")
    band = mb_artist(cur, GROUP)
    abba = artist(cur, "ABBA", band, bio="female")

    assert facts(cur, abba) == ("band", "female", "female")


def test_after_the_load_a_group_changes_once_and_its_bios_word_goes(cur):
    dump_node(cur)
    cur.execute("CREATE TEMP TABLE held AS SELECT * FROM mb_link_attribute_type")
    cur.execute("TRUNCATE mb_link_attribute_type")
    band = mb_artist(cur, GROUP)
    abba = artist(cur, "ABBA", band, bio="mixed")
    she = mb_artist(cur, PERSON, FEMALE)
    member(cur, she, band)
    recordings(cur, band, 5, (she, LEAD))
    assert facts(cur, abba) == ("band", "mixed", "mixed")

    cur.execute("INSERT INTO mb_link_attribute_type SELECT * FROM held")
    assert facts(cur, abba) == ("band", "female", None)
    cur.execute("SELECT apply_mb_artist_facts(ARRAY[%s::uuid])", (abba,))
    assert cur.fetchone() == (0,)


def test_a_dump_less_node_holds_a_groups_voice_once_a_v4_answer_covers_its_mbid(cur):
    band = mb_artist(cur, GROUP)
    she = mb_artist(cur, PERSON, FEMALE)
    member(cur, she, band)
    recordings(cur, band, 5, (she, LEAD))
    abba = artist(cur, "ABBA", band, bio="mixed")
    assert facts(cur, abba) == ("band", "mixed", "mixed")

    cur.execute("SELECT gid FROM mb_artist WHERE id = %s", (band,))
    gid = cur.fetchone()[0]
    payload = "a" * 64
    cur.execute("INSERT INTO slice_index (family, key, author, relay, payload_sha256, dump_version, "
                "subject_artists) VALUES ('mb', 'abba', %s, %s, %s, '20261205-002220', ARRAY[%s::uuid])",
                ("b" * 64, "b" * 64, payload, gid))
    assert facts(cur, abba)[1] == "mixed"            # indexed, but no answer in the ledger

    cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids, payload_sha256) "
                "VALUES ('abba', 1, %s)", (payload,))
    assert facts(cur, abba) == ("band", "female", None)


# -- F1: the bio reads one artist, she or he only -----------------------------------

def reading(cur, text: str):
    cur.execute("SELECT bio_gender_reading(%s)::text", (text,))
    return cur.fetchone()[0]


_FILL = " The records sold well and the tours went on for years." * 4


def test_the_bio_reads_she_or_he_and_nothing_else(cur):
    assert reading(cur, "Adele is a singer. She was born in London; her voice is known." + _FILL) == "female"
    assert reading(cur, "Jon Hopkins is a producer. He was born in Kingston; his records." + _FILL) == "male"
    assert reading(cur, "Led Zeppelin were a band. They formed; they toured; they split." + _FILL) == "unknown"
    assert reading(cur, "She sang. He played.") is None                     # under 200 characters


def test_a_page_about_several_artists_of_the_name_reads_nothing(cur):
    for page in ("There are at least eleven bands which go by the name of Argus. 1) He was born there; "
                 "he played, his records. He moved.",
                 "1) Vortex is a project. He made drones; his label. He lives in Germany.",
                 "Division is the name of at least three artists. He sings; he wrote his songs."):
        assert reading(cur, page + " He did; he was; his own." + _FILL) is None


def test_the_last_fm_writer_reads_by_the_one_rule_and_never_a_group(cur, scratch_dsn, monkeypatch):
    import psycopg2.pool
    import database
    import db_pool
    import lastfm
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(autocommit=False, autoflush=False, bind=engine))
    monkeypatch.setattr(db_pool, "_pool", psycopg2.pool.ThreadedConnectionPool(1, 2, dsn=scratch_dsn))
    dump_node(cur)
    band = mb_artist(cur, GROUP)
    group, unbound = artist(cur, "ABBA", band, bio="mixed"), artist(cur, "Somebody")
    story = "ABBA were a band. She sang; her voice; she wrote; her solo career; she toured." + _FILL
    try:
        with database.get_db_context() as db:
            for a in (group, unbound):
                lastfm.LastFmService._update_artist_gender(db, a, story)
            db.commit()
    finally:
        engine.dispose()

    assert facts(cur, unbound) == ("unknown", "female", "female")
    assert facts(cur, group) == ("band", "unknown", None)           # its voice, not the story


# -- the delta ----------------------------------------------------------------------

def test_the_delta_reads_every_bio_again_and_runs_twice_alike(cur):
    from desktop import db_init
    path = Path(db_init.__file__).resolve().parent / "migrations"
    delta = next(path.glob("*_group_voice.sql")).read_text(encoding="utf-8")
    dump_node(cur)
    cur.execute("TRUNCATE mb_link_attribute_type")            # a dump node before the voice tables load
    band, person = mb_artist(cur, GROUP), mb_artist(cur, PERSON)
    many = artist(cur, "Argus", bio="mixed")
    told = artist(cur, "Told", bio="unknown")
    group = artist(cur, "Group", band, bio="male")
    nobio = artist(cur, "No Bio", bio="mixed")
    kept = artist(cur, "Kept", person, bio="female")
    for a, text in ((many, "There are at least eleven bands named Argus. They play." + _FILL),
                    (told, "Told is a singer. She sang, her songs, she did." + _FILL),
                    (group, "Group is a band. He sang; his songs; he left; his solo." + _FILL)):
        cur.execute("INSERT INTO artist_bios (artist_id, source, content) VALUES (%s, 'lastfm', %s)", (a, text))
    cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids) VALUES ('x', 1)")

    def state():
        cur.execute("SELECT name, gender::text, bio_gender::text FROM artists ORDER BY name")
        rows = cur.fetchall()
        cur.execute("SELECT count(*) FROM mb_slice_fetches")
        return rows, cur.fetchone()[0]

    cur.execute(delta)
    first = state()
    cur.execute(delta)

    assert state() == first
    assert first == ([("Argus", "unknown", None), ("Group", "male", "male"), ("Kept", "female", "female"),
                      ("No Bio", "unknown", None), ("Told", "female", "female")], 0)


# -- slice v4: the voice subtree travels ----------------------------------------------

_SLICE_STATE = ("mb_slice_blobs", "mb_slice_fetches", "slice_index", "slice_evidence", "slice_tally",
                "slice_penalties", "slice_check_plans", "slice_clashes", "slice_clash_wins",
                "p2p_identities", "p2p_node_bans")


@pytest.fixture
def requester(cur, monkeypatch):
    """The node of `cur` turned into one without the dump after it built a
    slice: its catalogue and its slice record emptied."""
    from desktop.p2p import mb_slice_queries
    from tests.slice_certs import dump_version, trust
    trust(monkeypatch)
    version = dump_version(2)
    monkeypatch.setattr(mb_slice_queries, "dump_version_file", lambda: version)

    def turn():
        cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.db_version'")
        cur.execute("TRUNCATE " + ", ".join(tuple(mb_slice_queries.SLICE_TABLES) + _SLICE_STATE)
                    + " CASCADE")
    return turn


def _abba(cur) -> int:
    band = mb_artist(cur, GROUP, name="ABBA")
    agnetha, bjorn = mb_artist(cur, PERSON, FEMALE), mb_artist(cur, PERSON, MALE)
    guest = mb_artist(cur, PERSON, MALE)
    member(cur, agnetha, band, LEAD)
    member(cur, bjorn, band, GUITAR)
    recordings(cur, band, 5, (agnetha, LEAD), (bjorn, BACKGROUND), (guest, LEAD))
    recording(cur, band, (bjorn, LEAD))
    return band


def _built(dsn: str, band: int) -> dict:
    import psycopg2
    from desktop.p2p import mb_slice_queries
    conn = psycopg2.connect(dsn)
    try:
        return mb_slice_queries.get_slice_one(conn, "ABBA", [band])
    finally:
        conn.close()


def _take(dsn: str, entry: dict, relay: str) -> dict:
    from desktop.mb_slice_client import MBSliceClient
    from tests.slice_certs import Peer
    client = MBSliceClient(Peer({"ABBA": entry}, relay), db_dsn=dsn)
    try:
        return client.run(["ABBA"])
    finally:
        client.close()


def test_a_v4_slice_carries_a_groups_voice_and_a_dump_less_node_derives_the_same(cur, requester, scratch_dsn):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from desktop import mb_slice_client
    from desktop.p2p import mb_slice_queries, slice_trust, wire
    from tests.slice_certs import mb_entry, pub
    dump_node(cur)
    band = _abba(cur)
    on_the_dump = artist(cur, "ABBA", band, bio="mixed")
    assert voice(cur, on_the_dump) == "female"
    one = _built(scratch_dsn, band)
    rows = mb_slice_client._rows(wire.loads(mb_slice_queries.name_blob("ABBA", one)))
    assert slice_trust.subtree_ok(one, rows)
    assert len(rows["mb_l_artist_artist"]) == 2
    assert len(rows["mb_l_artist_recording"]) == 11        # own singers only: no guest's credit
    assert {r[2] for r in rows["mb_link_attribute_type"]} == {3}

    requester()
    key = Ed25519PrivateKey.generate()
    abba = on_the_dump                       # still bound; its bio's word as before the voice
    cur.execute("UPDATE artists SET bio_gender = 'mixed', gender = 'mixed' WHERE id = %s", (abba,))
    assert facts(cur, abba) == ("unknown", "mixed", "mixed")

    _take(scratch_dsn, mb_entry(key, "ABBA", one), pub(key))

    assert facts(cur, abba) == ("band", "female", None)


def test_a_slice_signed_under_v3_is_refused(cur, requester, scratch_dsn):
    import base64
    import gzip
    import hashlib
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from desktop.p2p import mb_slice_queries
    from tests.slice_certs import mb_entry, pub
    dump_node(cur)
    one = _built(scratch_dsn, _abba(cur))
    requester()
    key = Ed25519PrivateKey.generate()
    entry = mb_entry(key, "ABBA", one)
    blob = gzip.decompress(base64.b64decode(entry["blob_gz"]))
    entry["sig"] = key.sign(b"sautium-mb-slice-v3:" + hashlib.sha256(blob).digest()).hex()

    _take(scratch_dsn, entry, pub(key))

    cur.execute("SELECT count(*) FROM mb_artist")
    assert cur.fetchone() == (0,)


def test_a_guests_credit_in_a_groups_slice_is_outside_its_walk(cur, requester, scratch_dsn):
    from desktop import mb_slice_client
    from desktop.p2p import mb_slice_queries, slice_trust, wire
    dump_node(cur)
    band = _abba(cur)
    one = _built(scratch_dsn, band)
    rows = mb_slice_client._rows(wire.loads(mb_slice_queries.name_blob("ABBA", one)))
    sung = rows["mb_l_artist_recording"][0]
    guest = mb_artist(cur, PERSON, FEMALE)
    forged = dict(rows, mb_l_artist_recording=rows["mb_l_artist_recording"]
                  + [[next(_ids), sung[1], guest, sung[3], None, None, 0, "", ""]])

    assert not slice_trust.subtree_ok(one, forged)


# -- D5: only MusicBrainz's word travels ------------------------------------------------

def test_the_seed_and_the_share_carry_musicbrainzs_word_alone(cur, scratch_dsn):
    import psycopg2
    import seed_export
    dump_node(cur)
    she, band = mb_artist(cur, PERSON, FEMALE), mb_artist(cur, GROUP)
    member(cur, she, band)
    recordings(cur, band, 5, (she, LEAD))
    singer = artist(cur, "Singer", she, bio="male")
    group = artist(cur, "Group", band, bio="male")
    unbound = artist(cur, "Unbound", bio="female")
    conn = psycopg2.connect(scratch_dsn)
    try:
        sections = dict(seed_export.structural_sections(conn, [], [], [singer, group, unbound]))
    finally:
        conn.close()

    assert {r["name"]: r["gender"] for r in sections["artists"]} == {
        "Singer": "female", "Group": "female", "Unbound": "unknown"}


# -- D4: a dump node's Update loads the voice tables and its groups change once -------------

def test_the_update_that_adds_the_voice_tables_gives_each_group_its_voice(cur, scratch_dsn, monkeypatch, tmp_path):
    import db_pool
    import mb_dump_load as mb
    import psycopg2.pool
    monkeypatch.setattr(db_pool, "_pool", psycopg2.pool.ThreadedConnectionPool(1, 3, dsn=scratch_dsn))
    dump_node(cur)
    cur.execute("CREATE TEMP TABLE held AS SELECT * FROM mb_link_attribute_type")
    cur.execute("TRUNCATE mb_link_attribute_type")
    band = mb_artist(cur, GROUP)
    she = mb_artist(cur, PERSON, FEMALE)
    member(cur, she, band)
    recordings(cur, band, 5, (she, LEAD))
    abba = artist(cur, "ABBA", band, bio="mixed")
    voice_tables = [t for t, _ in mb.TABLES if t in ("mb_link", "mb_link_attribute", "mb_link_attribute_type",
                                                     "mb_l_artist_artist", "mb_l_artist_recording")]
    loaded = []

    def stream_load(archive, version, progress_cb, tables=None, **kw):
        loaded.extend(t for t, _ in tables)
        cur.execute("INSERT INTO mb_link_attribute_type SELECT * FROM held")

    monkeypatch.setattr(mb, "latest_version", lambda: "20261205-002220")
    monkeypatch.setattr(mb, "loaded_version", lambda: "20261205-002220")
    monkeypatch.setattr(mb, "stats", lambda: {"loaded": True, "missing_tables": voice_tables})
    monkeypatch.setattr(mb, "download", lambda version, archive, cb, hold: str(tmp_path / "gone"))
    monkeypatch.setattr(mb, "stream_load", stream_load)
    cur.execute("SELECT gender::text, bio_gender::text FROM artists WHERE id = %s", (abba,))
    assert cur.fetchone() == ("mixed", "mixed")

    assert mb.download_and_load()["added"] == voice_tables

    assert loaded == voice_tables
    cur.execute("SELECT gender::text, bio_gender::text FROM artists WHERE id = %s", (abba,))
    assert cur.fetchone() == ("female", None)
