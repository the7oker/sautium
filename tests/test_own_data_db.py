"""What a restore must not destroy unasked (OWNER-DATA-1, E10).

node_backup.has_own_data decides whether the database a restore replaces is
asked about and kept as `<db>__previous`, or dropped as a fresh node's. It
read a list of eight tables that nobody had to add to: comparisons by ear, an
HQPlayer's library, a photo he set, invites and unsent scrobbles were on no
list. Every table of the schema is on one side here: his (OWN_DATA_TABLES), or
named below with why a node can lose it — so a new table is decided, not
forgotten. On a database built from the migrations."""

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")

from desktop.node_backup import OWN_DATA_TABLES, has_own_data  # noqa: E402

NOT_HIS = {
    "a part of a row that is asked, gone and kept with it": """
        chat_messages session_tracks hqp_ab_duels hqp_ab_slips hqp_benchmark_points friend_rights friend_grants
        friend_grant_rights invite_token_rights pending_scrobble_artists support_bundles""",
    "the catalogue, made again by a scan, the canon, the dumps and the seed": """
        albums artists tracks album_variants album_artists album_tracks album_credits album_genres
        album_residue_asked artist_kin artist_kin_seeds artist_loose_candidates artist_mbids artist_members
        artist_name_aliases track_artists track_credits track_mbids track_rewrites genres tags covers credits_due
        ai_album_abstentions ai_artist_abstentions ai_artist_verdicts ai_slice_asks mb_refuted_bindings
        seed_picks seed_attempts library_pictures library_left_out""",
    "an analysis of a file or a stream, whose file or play is asked": """
        analysis_sources analysis_pace audio_features embeddings embedding_models embedding_seals
        embedding_segments text_embeddings lyrics_embeddings track_instruments track_lyrics signing_batches
        zero_shot_labels zero_shot_scores local_play_stats stream_refusals""",
    "fetched from outside, and fetched again": """
        album_descriptions artist_bios artist_bio_embeddings artist_tags similar_artists genre_descriptions
        genre_desc_embeddings external_metadata external_api_cooldown lastfm_calls lastfm_shares commons_licences
        commons_pictures artist_photo_bindings artist_photo_picks""",
    "MusicBrainz's and ListenBrainz's rows, their slices and answers": """
        lb_artist lb_recording lb_slice_blobs lb_slice_fetches lb_slice_requests mb_area mb_artist mb_artist_alias
        mb_artist_credit mb_artist_credit_name mb_artist_tag mb_genre mb_l_artist_artist mb_l_artist_recording
        mb_l_artist_url mb_l_release_url mb_link mb_link_attribute mb_link_attribute_type mb_medium
        mb_medium_format mb_recording mb_recording_gid_redirect mb_release mb_release_country mb_release_group
        mb_release_group_primary_type mb_release_group_secondary_type mb_release_group_secondary_type_join
        mb_release_group_tag mb_release_label mb_release_unknown_country mb_slice_blobs mb_slice_fetches mb_tag
        mb_track mb_url mbws_answers mbws_artist_aliases mbws_artist_genres mbws_artist_members
        mbws_artist_release_groups mbws_artist_urls mbws_artists mbws_credits mbws_queue mbws_recording_vocals
        mbws_recordings mbws_release_group_types mbws_release_groups mbws_release_urls mbws_releases mbws_tracks
        mbws_waiters slice_burned_mailboxes slice_check_plans slice_clash_wins slice_clashes slice_evidence
        slice_index slice_penalties slice_tally""",
    "what is known of gear at large; the gear he has is user_gear": """
        gear_brands gear_measured_caveats gear_model_technologies gear_models gear_pair_notes gear_registry_entries
        gear_sentiment_terms gear_spec_attributes gear_specs gear_technologies""",
    "measured or met on this machine by the node itself, again when it runs": """
        hqp_endpoints hqp_dsp_samples hqp_dsp_speed hqp_ab_slow_starts host_requests stream_providers""",
    "the network as the node met it": """
        p2p_action_costs p2p_contact_events p2p_dht_state p2p_gate_pool p2p_identities p2p_nodes_seen
        relay_vouchers mail_vouchers sync_refusals""",
    "a word on its way, a code of the moment, the node's own log": """
        pairing_codes sign_in_link_codes pending_key_rotations diag_events diag_warrants first_run_milestones""",
    "chosen in a minute, as on any new node: its folders, its settings, the terms": """
        library_folders library_roots user_settings user_profile terms_accepted""",
    "the schema's own ledger": "_schema_migrations",
}
NAMED = {table: why for why, tables in NOT_HIS.items() for table in tables.split()}


@pytest.fixture
def conn(scratch_dsn):
    conn = psycopg2.connect(scratch_dsn)
    yield conn
    conn.rollback()
    conn.close()


def test_every_table_is_his_or_named_with_why_a_node_can_lose_it(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        tables = {r[0] for r in cur.fetchall()}
    assert not set(OWN_DATA_TABLES) & set(NAMED)
    unsorted = tables - set(OWN_DATA_TABLES) - set(NAMED)
    assert not unsorted, (f"{sorted(unsorted)}: does a row hold what the owner made, chose or was given? "
                          "Then node_backup.OWN_DATA_TABLES; else NOT_HIS here, with why it can go.")
    assert not (set(OWN_DATA_TABLES) | set(NAMED)) - tables, "a table the schema no longer has"


def test_what_a_merge_carries_of_a_persons_life_is_his():
    """life_merge.LIFE_TABLES: what the owner of two nodes would miss."""
    from life_merge import LIFE_TABLES
    asked = set(OWN_DATA_TABLES) | {t for t, why in NAMED.items() if why.startswith("a part of a row")}
    # read to map a sitting or a grant, or kept as a machine's and a catalogue's
    beside = {"gear_brands", "gear_models", "gear_pair_notes", "user_profile", "user_settings", "p2p_identities",
              "hqp_endpoints"}
    assert set(LIFE_TABLES) - asked == beside


def test_a_fresh_node_holds_nothing_of_his(conn):
    assert not has_own_data(conn)


ARTIST = "INSERT INTO artists (id, name) VALUES ('00000000-0000-4000-8000-000000000001', 'A')"
COVER = ("INSERT INTO covers (id, content_hash, source_type, source_path, width, height, data, bytes) VALUES "
         "('00000000-0000-4000-8000-000000000002', 'x', (enum_range(NULL::cover_source_type))[1], '/x', 1, 1, 'x', 1)")


@pytest.mark.parametrize("rows, his", [
    ([ARTIST], False),
    ([ARTIST, COVER, "INSERT INTO artist_photos (artist_id, source, cover_id) VALUES "
      "('00000000-0000-4000-8000-000000000001', 'owner', '00000000-0000-4000-8000-000000000002')"], True),
    ([ARTIST, "INSERT INTO library_pictures (path, bytes, mtime_ns) VALUES ('/m/A/artist.jpg', 1, 1)",
      "INSERT INTO artist_photos (artist_id, source, path) VALUES "
      "('00000000-0000-4000-8000-000000000001', 'folder', '/m/A/artist.jpg')"], False),
    (["INSERT INTO hqp_endpoints (id, name, host, port) VALUES (1, 'Desk', '192.0.2.10', 4321)"], False),
    (["INSERT INTO hqp_endpoints (id, name, host, port) VALUES (1, 'Desk', '192.0.2.10', 4321)",
      "INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form, from_s, length_s, "
      "tolerance_s) SELECT 1, 'x', (enum_range(NULL::hqp_ab_mode))[1], (enum_range(NULL::hqp_ab_slot))[1], false, "
      "(enum_range(NULL::hqp_ab_form))[1], 0, 10, 0.15"], True),
    (["INSERT INTO sent_invites (to_email) VALUES ('a@example.org')"], True),
    (["INSERT INTO listenbrainz_import (username) VALUES ('me')"], True),
    (["INSERT INTO chat_sessions (title) VALUES ('Hello')"], True),
], ids=["a similar artist", "a photo he set", "a photo of a folder", "an HQPlayer met", "a comparison by ear",
        "an invite", "a connected account", "a chat"])
def test_one_row_of_his_is_enough(conn, rows, his):
    with conn.cursor() as cur:
        for row in rows:
            cur.execute(row)
    assert has_own_data(conn) is his


def test_every_condition_reads_on_the_schema(conn):
    with conn.cursor() as cur:
        for table, rows in OWN_DATA_TABLES.items():
            cur.execute(f"SELECT count(*) FROM {table} WHERE {rows}")
            assert cur.fetchone()[0] == 0, table
