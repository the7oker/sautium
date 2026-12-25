"""The network's Last.fm proxy (worker/lastfm.js, LASTFM-WORKER-1), driven in
Node by tests/p2p/lastfm_worker_harness.mjs: its desk on node:sqlite, Last.fm
faked at `fetch` with a throwaway key — no request leaves the process. Each
test names the box of LASTFM-PROXY-LEGAL-1 § 10 it holds the Worker to."""

import functools
import json
import os
import re
import shutil
import subprocess
import tomllib
from collections import Counter
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).parent
WORKER = HERE.parents[1] / "worker"
DAY_MS = 86_400_000

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

LOOKUP = "lookup: { cap: 20_000, min: 60, max: 5_000, waitMs: 10_000 },"
CACHE_CAP = "const CACHE_CAP_BYTES = 50_000_000;"
# A lane's bucket holds a day of its pace, ~cap/33: a test of the caps or the
# shares on a lane of 100 makes its buckets 40 days long, so none binds first.
LONG_BUCKETS = {"const BUCKET_MS = DAY;": "const BUCKET_MS = 40 * DAY;"}


@functools.cache
def _run(scenario: str, *flags: str) -> dict:
    out = subprocess.run(
        ["node", str(HERE / "lastfm_worker_harness.mjs"), os.urandom(32).hex(), "--scenario", scenario, *flags],
        capture_output=True, text=True, timeout=120, check=True,
    ).stdout
    return json.loads(out)


def _patched(scenario: str, patches: dict, *flags: str) -> dict:
    return _run(scenario, "--patch", json.dumps(patches), *flags)


# --- Shape: only the app's few endpoints, one item each, reshaped, no image --

def test_an_artist_is_asked_by_name_or_mbid_and_answered_with_the_fields_the_app_uses():
    r = _run("shape")
    data = r["info"]["data"]
    assert data == {
        "name": "ABBA", "mbid": "d87e52c5-bb8d-4da8-b941-9f4928627dc8", "url": "https://www.last.fm/music/Abba",
        "listeners": 123456, "playcount": 7890123,
        "bio": {"summary": data["bio"]["summary"], "content": data["bio"]["content"]},
    }
    assert r["infoParams"] == {"artist": "Abba", "method": "artist.getInfo", "api_key": "<the worker's>", "format": "json"}
    assert r["mbidParams"]["mbid"] == "d87e52c5-bb8d-4da8-b941-9f4928627dc8" and "artist" not in r["mbidParams"]
    assert r["keyIsTheWorkers"] is True


def test_the_bios_licence_notices_and_lastfms_urls_are_kept():
    r = _run("shape")
    bio = r["info"]["data"]["bio"]
    assert 'Read more on Last.fm</a>' in bio["summary"]
    assert "Creative Commons By-SA License" in bio["content"]
    assert all(t["url"].startswith("https://www.last.fm/tag/") for t in r["tags"]["data"]["tags"])
    assert all(a["url"].startswith("https://www.last.fm/music/") for a in r["similar"]["data"]["similar"])


def test_every_image_and_image_url_is_removed():
    assert _run("shape")["images"] == []
    assert _run("history")["first"]["images"] == []


def test_tags_similar_and_tag_info_are_cut_to_what_the_app_keeps():
    r = _run("shape")
    tags = r["tags"]["data"]["tags"]
    assert len(tags) == 30 and tags[0] == {"name": "tag 0", "count": 100, "url": "https://www.last.fm/tag/tag+0"}
    similar = r["similar"]["data"]["similar"]
    assert len(similar) == 20 and set(similar[0]) == {"name", "mbid", "match", "url"}
    assert r["similarParams"]["limit"] == "20"
    assert r["tag"]["data"]["wiki"]["summary"].startswith("dream pop is a genre")
    assert set(r["tag"]["data"]) == {"name", "url", "wiki"}


def test_no_search_batch_list_or_raw_passthrough():
    r = _run("shape")
    assert (r["both"], r["neither"], r["list"], r["extraField"], r["badMbid"]) == (400, 400, 400, 400, 400)
    assert (r["search"], r["raw"]) == (404, 404)
    assert r["upstreamCalls"] == 6         # the six good asks; none of the refused reached Last.fm


def test_contents_go_in_post_bodies_both_ways_and_no_address_goes_upstream():
    r = _run("shape")
    assert r["get"] == 405
    assert r["infoMethod"] == "POST"
    headers = r["infoHeaders"]
    assert "sautium" in headers["user-agent"].lower()
    assert not {"x-forwarded-for", "cf-connecting-ip", "x-real-ip", "forwarded"} & set(headers)


def test_health_says_nothing_but_that_it_answers():
    """...and its time, as every answer does (and any HTTP Date header)."""
    health = _run("shape")["health"]
    assert health["status"] == 200 and health["body"].keys() == {"ok", "now"} and health["body"]["ok"] is True


def test_not_found_is_lastfms_verdict_passed_on():
    missing = _run("shape")["missing"]
    assert missing["ok"] is False and missing["lastfm"]["error"] == 6


# --- Who may ask: a birth certificate, a signed request bound to its time ----

def test_asking_needs_a_birth_certificate_from_the_authority():
    r = _run("admission")
    assert r["noCert"] == 401
    assert r["foreignAuthority"] == 401
    assert r["tamperedCert"] == 401


def test_every_request_is_signed_by_the_certified_key_over_its_path_time_nonce_and_bytes():
    r = _run("admission")
    assert r["otherKeysSignature"] == 401
    assert r["otherRequestSigned"] == 401
    assert r["otherPathSigned"] == 401
    assert r["otherNonceSigned"] == 401
    assert r["noNonce"] == 400


def test_a_request_is_good_for_a_minute_either_side_and_answered_once():
    """Its signature is kept a whole window past the last instant the front
    takes it: a copy sent at that edge meets it at the desk, however long its
    way there or however far the desk's clock is ahead (under a minute)."""
    r = _run("admission")
    assert (r["stale"], r["ahead"]) == (401, 401)
    assert (r["first"], r["replayed"]) == (200, 409)
    assert r["seen"] == [(r["goodTs"] + 2 * 60 + 1) * 1000]


def test_a_request_out_of_its_minute_hears_the_workers_time_to_sign_by():
    error, off_by = _run("admission")["staleSays"]
    assert error == "stale" and abs(off_by) <= 2


def test_every_answer_says_the_workers_time():
    """A node keeps the times the Worker names on its own clock, and signs
    by the Worker's: every answer says it — a refusal at the door, the
    brake's, the desk's answer and Last.fm's verdict."""
    said = _run("clock")
    assert {k: status for k, (status, _) in said.items()} == {
        "health": 200, "notFound": 404, "invalid": 400, "stale": 401, "badRequest": 400,
        "answered": 200, "verdict": 200, "braked": 429}
    assert all(abs(off_by) < 2 for _, off_by in said.values())


def test_malformed_bodies_are_refused_before_anything_is_verified():
    r = _run("admission")
    assert (r["notJson"], r["wrongType"], r["tooLarge"]) == (400, 415, 413)
    assert r["upstreamBeforeGood"] == 0


def test_a_denied_key_is_refused_by_the_owners_variable_and_no_other():
    r = _run("admission")
    assert r["denied"] == 403
    assert r["otherStillServed"] == 200
    assert r["upstreamCalls"] == 1


def test_an_address_over_its_brake_is_told_to_wait_and_others_are_not():
    r = _run("admission")
    assert r["underBrake"] == 200
    assert r["braked"] == [429, 60, "60"]
    assert r["otherAddress"] == 200


def test_an_ipv6_address_is_braked_by_its_48():
    r = _run("admission")
    assert r["v6Bucket"] == [200, 200]
    assert [k for k in r["brakeKeys"] if ":" in k] == ["2001:db8:1::/48"]


# --- Storage: one countable cache, 30 days at most, 14 unasked, 40 MB --------

def test_a_lookup_is_kept_and_served_to_every_node_however_the_name_is_padded():
    r = _run("cache")
    assert r["first"]["charged"] is True and "cached" not in r["first"]
    assert r["second"]["cached"] is True and r["second"]["charged"] is False
    assert r["second"]["data"] == r["first"]["data"]
    assert r["callsAfterTwo"] == 1


def test_an_answer_is_kept_under_exactly_what_lastfm_was_asked():
    """A spelling a node chooses never stands in for another's answer: a
    padded or decomposed name is asked composed and trimmed — the very string
    the cache keys — and another case is a question of its own."""
    r = _run("spellings")
    assert r["asked"] == ["Sigur R\u00f3s", "Abba", "shoegaze"]
    assert r["answers"] == [True, True, True]
    assert r["cached"] == [True, True, True, False]
    assert (r["composedData"], r["plainData"]) == ("Sigur R\u00f3s", "ABBA")
    assert r["upperAsked"] == "ABBA"
    assert r["keys"] == ["artist.getInfo|name:ABBA", "artist.getInfo|name:Abba",
                         "artist.getInfo|name:Sigur R\u00f3s", "tag.getInfo|name:shoegaze"]


def test_an_answer_lives_at_most_30_days_from_its_fetch_however_often_asked():
    r = _run("cache")
    assert (r["day10"], r["day20"], r["day29"]) == (True, True, True)
    assert r["day30"] is False and r["callsAfterMonth"] == 2


def test_an_answer_unasked_for_14_days_is_dropped():
    r = _run("cache")
    assert r["tagDay13"] is True
    assert r["tagAfterIdle"] is False and r["idleRefetched"] == 1


def test_the_sweep_drops_what_expired_or_idled_and_asks_lastfm_nothing():
    r = _run("cache")
    assert r["keysAfterSweep"] == []
    assert r["sweepCalls"] == 0
    assert r["alarmAgain"] is True


def test_a_shorter_cache_control_from_lastfm_wins_and_no_store_keeps_nothing():
    """In whole days from the start of the fetch day, as many as Last.fm's
    word allows: three days and five hours, fetched at 21:00, keep three —
    never a fourth day's midnight its life would cross; an hour keeps
    nothing."""
    r = _run("cache")
    assert r["threeDaysEnd"] == 3 * 86_400_000
    assert r["shortKept"] is False
    assert r["noStoreKept"] is False


def test_an_answer_lives_to_the_midnight_its_expiry_names_so_a_probe_learns_the_day_alone():
    """A hit is free, so a node could ask an item until its first miss: the
    answer ends exactly at the midnight `expires_at` names, so the miss tells
    the day it was fetched — which `fetched_at` already says — never the
    instant."""
    r = _run("probe")
    day0 = r["day"] // 86_400_000
    for fetched, expires in r["stamps"]:                # fetched at 03:10 and at 21:50 the same day
        assert fetched.endswith("T00:00:00.000Z") and expires.endswith("T00:00:00.000Z")
        assert (_day(fetched), _day(expires)) == (day0, day0 + 30)
    assert r["before"] == [True, True] and r["atEnd"] == [False, False]


def test_an_answer_carries_its_fetch_day_and_expiry_day_and_the_cache_keeps_no_instant_of_an_ask():
    """The days, never the instants: a hit costs nothing, so an instant would
    tell any node when one person asked. The cache keeps the day each item
    was last asked, not its moment."""
    r = _run("cache")
    fetched, expires = (datetime.fromisoformat(r["first"][k].replace("Z", "+00:00"))
                        for k in ("fetched_at", "expires_at"))
    assert fetched.time() == expires.time() == time(0) and expires - fetched == timedelta(days=30)
    assert r["usedAreDays"] is True


def test_not_found_is_kept_like_an_answer_and_a_failure_is_not():
    r = _run("cache")
    assert r["missingAgain"]["cached"] is True and r["missingAgain"]["lastfm"]["error"] == 6
    assert r["transient"] == 502 and r["transientKept"] is False and r["flakyNext"] is False


def test_two_nodes_asking_the_same_item_at_once_cost_one_call():
    together = _run("cache")["together"]
    assert together["calls"] == 1 and together["charged"] == [False, True] and together["same"]


def test_a_second_asker_takes_the_first_ones_answer_never_its_refusal():
    """A, a call under its share, asks two items at once: both wait, the
    first takes A's last call, the second is refused at its turn — A's share
    spent. B asks the second's item while it waits: A's refusal, its share,
    its week and when it frees, are A's alone; B asks as itself, and is
    answered, its own share's word with it."""
    r = _patched("joinShare", {LOOKUP: "lookup: { cap: 100, min: 5, max: 60, waitMs: 10_000 },", **LONG_BUCKETS},
                 "--real-pace")
    first, second = r["a"]
    assert first["status"] == 200 and second["status"] == 403 and second["error"] == "share_spent"
    b = r["b"]
    assert b["status"] == 200 and b["charged"] is True and b["spent"] == 1
    assert not {"frees_at", "young", "error"} & set(b["keys"])
    assert r["calls"] == ["tag.getInfo", "tag.getInfo", "artist.getInfo"]


def test_a_persons_ask_lifts_the_background_wait_it_joins_on_its_own_claim():
    """A's background lookup waits for a token over the persons' reserve;
    B's person's lookup of the same item joins the wait and lifts it to the
    persons' turns — B's claim pays — so it is served below the reserve, at
    once, and both are answered by its one call; C's person's lookup after
    it is served too. Neither is told to come back when C's token would have
    pushed A's past its patience."""
    r = _run("joinBulk", "--real-pace")
    assert r["a"] == [200, None, True] and r["b"] == [200, None, False] and r["c"] == [200, None, True]
    # B's answer, joined to A's call, is said as a hit is: it tells no one
    # that another key asks the item now
    assert r["joined"] == r["hit"] and r["hit"]["cached"] is True
    assert r["upstream"] == ["Shared", "Other"]
    assert r["classes"] == ["background", "person", "person"]       # A's class; B's claim; C's


def test_a_lifted_wait_refused_at_its_turn_gives_the_joiners_claim_back():
    """B's person's lookup lifts A's background wait for the same item, on
    B's claim; at its turn the lifted wait is refused, A's share spent, and
    Last.fm asked nothing: B's claim comes back, and B, asking as itself,
    spends one claim for its one call."""
    r = _patched("joinRefund", {LOOKUP: "lookup: { cap: 100, min: 5, max: 60, waitMs: 10_000 },", **LONG_BUCKETS},
                 "--real-pace")
    assert r["a"] == [200, 403, "share_spent"] and r["b"] == [200, True]
    assert r["calls"] == ["tag.getInfo", "tag.getInfo", "artist.getInfo"]
    assert r["claim"] == pytest.approx(29, abs=0.01)


def _gdsf() -> dict:
    return _patched("gdsf", {CACHE_CAP: "const CACHE_CAP_BYTES = 4000;"}, "--cache-cap", "4000")


def test_the_cache_counts_its_bytes_and_never_holds_more_than_its_cap():
    assert _run("cache")["bytesOk"] is True
    r = _gdsf()
    assert all(step["total"] <= 4000 for step in r["snapshots"])
    assert len(r["snapshots"][-1]["held"]) < 16
    # a hit writes its day, never its instant
    assert all(row["used"] % DAY_MS == 0 for row in r["afterTwo"].values())


def test_a_full_cache_lets_go_of_the_least_asked_for_its_bytes_aged_never_the_least_recently_asked():
    """GDSF: what goes first when the cache is full is the answer with the
    least priority H = L + popularity / bytes. Heavy, one key's, its answer
    some times another's, goes first — asked after Popular, three keys'
    and the least recently asked of all, which stays (LRU would have dropped
    it first). L, the age, is the priority of the last answer pushed out:
    what enters after it starts above it."""
    r = _gdsf()
    held = [step["held"] for step in r["snapshots"]]
    single = r["afterTwo"]["Single 07"]["bytes"]
    assert all("Popular" in h for h in held)
    pushed = next(i for i, h in enumerate(held) if r["heavy"] in held[i - 1] and r["heavy"] not in h)
    assert held[pushed - 1][2:] == held[pushed][1:-1]           # Heavy alone went, every Single stayed
    assert r["snapshots"][pushed - 1]["total"] + single > 4000  # pushed out because the newcomer had no room
    # the age moved: what entered after Heavy went starts at its priority
    entered = held[pushed][-1]
    assert r["before"][entered]["h"] == pytest.approx(1 / _heavy_bytes(r) + 1 / single)


def _heavy_bytes(r: dict) -> int:
    # Heavy's bytes, read off the cache's running total when it entered
    totals = [step["total"] for step in r["snapshots"]]
    at = next(i for i, step in enumerate(r["snapshots"]) if step["asked"] == r["heavy"])
    return totals[at] - totals[at - 1]


def test_a_newcomer_enters_a_full_cache_only_if_asked_more_for_its_bytes_than_what_it_would_push_out():
    """TinyLFU's admission: once the cache is full, a one-key Single is not
    let in against answers as popular for their bytes — its asker answered
    all the same, the refusal counted. Double, at its first key, is refused
    too; at its second, it pushes out the least of them, and L becomes that
    one's priority."""
    r = _gdsf()
    last = r["snapshots"][-3]["held"]                              # before Double
    refused = [s["asked"] for s in r["snapshots"] if s["asked"].startswith("Single") and s["asked"] not in s["held"]]
    assert refused and "Single 11" in refused and all(name not in last for name in refused)
    assert list(r["afterOne"]) == list(r["before"])                # one key: refused
    gone = min(r["before"], key=lambda k: (r["before"][k]["h"], list(r["before"]).index(k)))
    assert gone.startswith("Single")
    assert set(r["afterTwo"]) == set(r["before"]) - {gone} | {"Double 00"}
    assert r["doubleCalls"] == 2                                   # asked twice, answered twice
    assert r["aging"] == pytest.approx(r["before"][gone]["h"])
    double = r["afterTwo"]["Double 00"]
    assert double["h"] == pytest.approx(r["aging"] + 2 / double["bytes"])
    assert r["counts"] == {"evicted": 2, "refused": len(refused) + 1}


def test_an_answer_whose_votes_outran_its_priority_neither_blocks_nor_goes():
    """An answer's priority is written when it is kept and at most once a
    day after; thirty keys asking it the same day raise its votes, not its
    priority, which stays the least in the cache. A newcomer's walk meets
    it first: its votes beat the newcomer's, so it is not pushed out — and
    does not refuse the newcomer either: its priority is brought up to what
    its votes give it, and the walk goes on. Each new tag is refused at its
    first key, kept at its second, as against any answer one key asked; the
    cap holds."""
    r = _patched("blocker", {CACHE_CAP: "const CACHE_CAP_BYTES = 5000;"}, "--sybils", "30")
    assert all(p["kept"] and p["calls"] == 2 for p in r["per"]), r["per"]
    assert r["counts"] == {"evicted": 6, "refused": 6} and r["total"] <= 5000
    long = r["long"]
    assert long["popularity"] == 31 and long["hBefore"] == pytest.approx(1 / long["bytes"])
    assert long["hAfter"] >= 31 / long["bytes"] - 1e-12


def test_a_desk_of_before_takes_its_cache_into_the_new_order_at_its_first_start():
    """A desk of LASTFM-WORKER-1's: its cache gains its priority column, its
    answers the priority of an answer one key asked (L is 0 then), the index
    of the least recently asked gives way to the priority's — once, by the
    desk's stamp, never by reading its tables' columns back: the runtime's
    SQL may refuse a pragma. A new desk comes to the same."""
    r = _run("upgrade")
    for state in (r["first"], r["again"], r["fresh"]["first"], r["fresh"]["again"]):
        assert state["columns"] == ["k", "body", "bytes", "used", "expires", "h"]
        assert state["indexes"] == ["cache_h"]
        assert state["schema"] == 2
    for state in (r["first"], r["again"]):
        assert state["rows"] == [{"k": "tag.getInfo|name:Old", "h": pytest.approx(1 / 400)}]
    assert "pragma" not in (WORKER / "lastfm.js").read_text().lower().replace("may refuse a pragma", "")


def test_the_cap_is_fifty_megabytes():
    assert CACHE_CAP in (WORKER / "lastfm.js").read_text()


def test_a_key_votes_for_an_item_once_a_utc_day_hit_or_miss():
    """An item's popularity is the keys that ask it: the same key twice in a
    day is one vote, a second key a second, the first key the next day a
    third — a miss and a hit alike."""
    r = _run("sketch")
    assert (r["once"], r["sameKeySameDay"], r["twoKeys"], r["nextDay"]) == (1, 1, 2, 3)


def test_only_an_answered_ask_votes_and_a_key_of_this_week_never():
    """A vote is an ask answered: from the cache, from the call it was
    admitted to, or from another asker's call. A key whose share is spent
    is refused, and its ask casts no vote; a key born this week is answered
    and casts none either — neither a refusal flood nor a wave of fresh keys
    moves what the cache keeps."""
    r = _run("votes")
    assert (r["refusedStatus"], r["youngStatus"], r["waitedStatus"]) == (403, 200, 429)
    assert (r["refused"], r["young"], r["old"], r["waited"]) == (0, 0, 1, 0)


def test_askers_at_once_count_as_many_when_the_cache_decides():
    """Three keys ask a new item a moment apart: one call, the other two
    joining it. Their votes are in before the cache's admission reads the
    item's popularity — three, never the first asker's one, or a popular
    item asked at once would be refused and asked of Last.fm again."""
    r = _run("joinVotes", "--real-pace")
    assert r["statuses"] == [200, 200, 200] and r["calls"] == 2       # Warm, Together
    assert r["read"] == [3]


def test_the_sketch_is_written_once_a_while_after_its_first_vote_never_per_ask():
    """A dozen votes change many blocks of the sketch; none is written as
    it comes. One timer, armed by the first, writes them together — each
    block once — a while later (a minute; a second and a half here)."""
    assert "const SKETCH_WRITE_MS = MINUTE;" in (WORKER / "lastfm.js").read_text()
    r = _patched("votes", {"const SKETCH_WRITE_MS = MINUTE;": "const SKETCH_WRITE_MS = 1500;"}, "--wait", "2000")
    assert r["writesBefore"] == 0
    assert r["writesAfter"] == r["blocksAfter"] == r["stored"] > 0


def test_the_sketch_is_kept_in_blocks_and_halves_every_seven_days():
    """4 × 65 536 counters of 16 bits, stored as 2 KiB blocks (only those
    voted in), its seeds and the halving's clock in desk_meta: no vote is
    written as it comes — the blocks it changed are, a minute on or at the
    sweep — the votes written outlive a restart, and the sweep halves them
    once seven days have passed since the last halving, not before."""
    r = _run("sketch")
    assert r["cells"] == 4 * 65_536 and r["blockBytes"] == [2048] and 1 <= r["blocks"] <= 8
    assert r["storedBeforeSweep"] == 0
    assert r["afterRestart"] == 3 and r["beforeAWeek"] == 3 and r["afterAWeek"] == 1
    assert r["metaKeys"] == ["halved_at", "schema", "sketch_seeds"]


def test_the_caches_figures_are_kept_by_day_method_and_how_asked_and_name_no_one():
    """cache_days: per UTC day, Last.fm method and how the item was asked
    (mbid, name, tag), the hits, misses, not-founds, evictions, refusals and
    expiries, counted with the events; what the cache holds written at the
    sweep. No key, no address, no name of an item."""
    r = _run("counts")
    assert r["columns"] == ["asked", "day", "evicted", "expired", "held_bytes", "hits", "method", "misses",
                            "not_found", "refused"]
    rows, day = r["rows"], r["day"]
    zero = {"evicted": 0, "refused": 0, "expired": 0}
    by_name = rows[f"artist.getInfo|name|{day}"]
    assert {k: by_name[k] for k in ("hits", "misses", "not_found")} == {"hits": 2, "misses": 2, "not_found": 2}
    assert {k: rows[f"artist.getInfo|mbid|{day}"][k] for k in ("hits", "misses", "not_found")} == \
        {"hits": 1, "misses": 1, "not_found": 0}
    assert rows[f"tag.getInfo|tag|{day}"]["misses"] == 1 and rows[f"artist.getTopTags|name|{day}"]["misses"] == 1
    assert all({k: row[k] for k in zero} == zero for row in rows.values())
    assert sum(row["held_bytes"] for row in rows.values()) == r["held"]
    assert set(rows) == {f"{m}|{day}" for m in ("artist.getInfo|name", "artist.getInfo|mbid", "tag.getInfo|tag",
                                                 "artist.getTopTags|name")}


def test_a_hit_spends_no_share_no_token_and_no_claim():
    r = _run("hits")
    assert r["cached"] == [True] * 5 and r["spentWord"] == [1] * 5
    assert r["before"] == r["after"]


# --- Volume: one exact counter, 49 000 in any 32 days, lanes, shares ---------

def test_every_call_is_counted_errors_failures_and_retries_too():
    r = _patched("counter", {"const NETWORK_CAP = 49_000;": "const NETWORK_CAP = 12;"})
    assert r["statuses"][:3] == [502, 502, 502]      # Last.fm's 8, a 502 page, no connection at all
    assert r["counted"] == 12 and r["upstreamAtCap"] == 12
    assert r["statuses"][3:] == [200] * 9 + [503, 503]


def test_the_network_cap_refuses_every_lane_and_says_when_it_frees():
    r = _patched("counter", {"const NETWORK_CAP = 49_000;": "const NETWORK_CAP = 12;"})
    assert r["refusedStatus"] == 503 and r["refused"]["error"] == "spent" and r["refused"]["frees_at"]
    assert r["scrobbleAtCap"] == 503
    assert r["cachedStill"] is True          # a kept answer costs nothing


def test_no_variable_raises_the_network_cap():
    r = _patched("counter", {"const NETWORK_CAP = 49_000;": "const NETWORK_CAP = 12;"})
    assert r["raisedByVariable"] == 503
    assert "const NETWORK_CAP = 49_000;" in (WORKER / "lastfm.js").read_text()


def test_the_window_is_32_days_and_lets_the_old_calls_go():
    """Counted by day, never by hour: a call counts for the day under way and
    the 32 after it — still a minute before the midnight that ends them, the
    sweep run and the desk started again from its tables, and gone at it,
    which the refusal names."""
    r = _patched("counter", {"const NETWORK_CAP = 49_000;": "const NETWORK_CAP = 12;"})
    assert r["refused"]["frees_at"].endswith("T00:00:00.000Z") and _day(r["refused"]["frees_at"]) == r["day0"] + 33
    assert r["lastMinute"] == 503 and r["afterWindow"] == 200


def test_the_lanes_add_up_to_the_network_cap():
    src = (WORKER / "lastfm.js").read_text()
    caps = [int(c.replace("_", "")) for c in re.findall(r"^\s+\w+: \{ cap: ([\d_]+),", src, re.M)]
    assert len(caps) == 5 and sum(caps) == 49_000


def test_no_key_may_take_more_of_a_lane_than_the_lane_holds():
    src = (WORKER / "lastfm.js").read_text()
    lanes = {name: [int(n.replace("_", "")) for n in numbers] for name, *numbers in re.findall(
        r"^  (\w+): \{ cap: ([\d_]+), min: ([\d_]+), max: ([\d_]+),", src, re.M)}
    assert set(lanes) == {"lookup", "scrobble", "connect", "nowplaying"}       # the history's follow its bound
    assert all(least <= most <= cap for cap, least, most in lanes.values()), lanes


def _lanes() -> dict:
    return _patched("lanes", {LOOKUP: "lookup: { cap: 5, min: 2, max: 5, waitMs: 10_000 },", **LONG_BUCKETS})


def test_a_full_lane_leaves_the_others_theirs():
    """A lane at its cap is spent once no other lane's bucket is full to lend
    it a token; the others go on with theirs."""
    r = _lanes()
    assert r["lookups"][-1] == [503, "spent", None]
    assert r["history"] == 200 and r["scrobble"] == 200
    assert r["lanes"]["lookup"] == 5


def test_a_lane_at_its_cap_borrows_a_token_a_full_bucket_lends_charged_to_that_lane():
    """Flowing lanes: past its cap, a lookup is served on a token from a lane
    whose bucket is full — a token its next refill would throw away —
    counted in that lane's number, never the lookups'; the asking key's count
    stays in the lookups. One loan a full bucket: a lender is full no more."""
    r = _lanes()
    assert [s[0] for s in r["lookups"]] == [200] * 9 + [503]
    assert r["lanes"] == {"lookup": 5, "history": 2, "scrobble": 2, "connect": 2, "nowplaying": 1}
    assert sorted(r["flows"]) == [["lookup", lane, 1] for lane in ("connect", "history", "nowplaying", "scrobble")]
    assert r["flowColumns"] == ["charged", "day", "n", "served"]
    assert sorted(n for lane, n in r["spends"] if lane == "lookup") == [2, 2, 5]


def _caps_patches(caps: dict, network: int) -> dict:
    return {
        LOOKUP: f"lookup: {{ cap: {caps['lookup']}, min: 2, max: {caps['lookup']}, waitMs: 10_000 }},",
        "history: { cap: 12_000, waitMs: 10_000 },": f"history: {{ cap: {caps['history']}, waitMs: 10_000 }},",
        "scrobble: { cap: 13_500, min: 60, max: 600, waitMs: 20_000 },":
            f"scrobble: {{ cap: {caps['scrobble']}, min: 2, max: {caps['scrobble']}, waitMs: 20_000 }},",
        "connect: { cap: 2_500, min: 10, max: 20, waitMs: 20_000 },":
            f"connect: {{ cap: {caps['connect']}, min: 2, max: {caps['connect']}, waitMs: 20_000 }},",
        "nowplaying: { cap: 1_000, min: 0, max: 1_000, waitMs: 2_000 },":
            f"nowplaying: {{ cap: {caps['nowplaying']}, min: 2, max: {caps['nowplaying']}, waitMs: 2_000 }},",
        "const NETWORK_CAP = 49_000;": f"const NETWORK_CAP = {network};",
        "const BUCKET_MS = DAY;": "const BUCKET_MS = 10 * DAY;",
    }


def test_no_lane_and_not_the_network_ever_passes_its_number():
    """600 asks of every lane by three keys over some 75 days, a seeded draw,
    lanes lending and borrowing: after every answer, and in every window of
    33 days counted again from the store, no lane's count passes its cap and
    the network's total passes NETWORK_CAP never."""
    caps = {"lookup": 40, "history": 15, "scrobble": 15, "connect": 8, "nowplaying": 15}
    r = _patched("invariants", _caps_patches(caps, 60), "--caps", json.dumps(caps), "--network", "60")
    assert r["violations"] == []
    assert r["calls"] == r["counted"]
    # the run pressed every bound: lanes spent, buckets empty, tokens lent
    assert r["statuses"].get("503", 0) > 50 and r["statuses"].get("429", 0) > 10 and r["lent"] >= 1
    assert r["days"] > 60


def _day(iso: str) -> int:
    return (datetime.fromisoformat(iso.replace("Z", "+00:00")) - datetime(1970, 1, 1, tzinfo=timezone.utc)).days


def test_a_keys_share_is_what_is_left_over_the_live_keys():
    r = _patched("shares", {LOOKUP: "lookup: { cap: 100, min: 5, max: 60, waitMs: 10_000 },", **LONG_BUCKETS})
    a, b = r["aStop"][1]["share"], r["bStop"][1]["share"]
    assert r["aStop"][0] == 403 and (a["lane"], a["spent"], a["share"]) == ("lookup", 60, 60)
    # with C live, B's share is (100 - 60) / 2
    assert r["bStop"][0] == 403 and (b["lane"], b["spent"], b["share"]) == ("lookup", 20, 20)
    # its count began today: it frees when its 32 days end
    assert r["bStop"][1]["frees_at"] == b["renews_at"] and _day(b["renews_at"]) == r["day0"] + 32
    # C fills the lane; a full bucket would lend the lane a token, but C's
    # share is what was left of it
    c = r["cStop"][1]["share"]
    assert r["cStop"][0] == 403 and (c["spent"], c["share"]) == (20, 20)
    assert r["spent"] == {"a": 60, "b": 20, "c": 20}
    assert r["cachedForSpent"] is True


def test_a_keys_word_holds_until_its_own_32_days_end_and_its_count_then_starts_over():
    """Every answer's share names when the key's count starts over: a node
    keeping the word asks again from then — never before, and never stuck on
    a word its own spending left at the share. The store holds one count per
    key and lane for its 32 days, never which day it asked (§ 7, "per key
    for the month")."""
    r = _run("renews")
    day0 = r["day0"]
    assert r["first"]["spent"] == 1 and _day(r["first"]["renews_at"]) == day0 + 32
    assert r["later"]["spent"] == 2 and r["later"]["renews_at"] == r["first"]["renews_at"]
    assert [(row["lane"], row["started"], row["n"]) for row in r["rowsAt10"]] == [("lookup", day0, 2)]
    # past its 32 days, the next call begins a new count: the old one is gone
    assert r["renewed"]["spent"] == 1 and _day(r["renewed"]["renews_at"]) == r["dayRenewed"] + 32
    assert [(row["lane"], row["started"], row["n"]) for row in r["rowsAt33"]] == [("lookup", r["dayRenewed"], 1)]


def test_a_key_with_no_count_hears_its_word_again_the_next_day():
    """The level a quiet key's share is read from moves with the others'
    spends: its word holds a day, a refused one's too — even a share of none."""
    other = _run("renews")["otherCached"]
    assert other["spent"] == 0 and _day(other["renews_at"]) == _run("renews")["day0"] + 1
    r = _patched("zero", {"nowplaying: { cap: 1_000, min: 0, max: 1_000, waitMs: 2_000 },":
                          "nowplaying: { cap: 1_000, min: 0, max: 0, waitMs: 2_000 },"})
    assert r["status"] == 403 and r["body"]["error"] == "share_spent"
    assert (r["body"]["share"]["spent"], r["body"]["share"]["share"]) == (0, 0)
    assert r["body"]["frees_at"] == r["body"]["share"]["renews_at"]
    assert _day(r["body"]["frees_at"]) == r["day0"] + 1


def test_keys_born_this_week_share_half_the_lookups_between_them():
    r = _patched("young", {LOOKUP: "lookup: { cap: 100, min: 5, max: 40, waitMs: 10_000 },", **LONG_BUCKETS})
    assert (r["young1"], r["young2"]) == (40, 10)
    assert r["refusal"]["young"] is True
    assert r["refusalFreesAfterBirthDays"] == 7       # its first week's end, not its window's
    assert r["old"] == 30


def test_a_cache_hit_or_a_refusal_reads_no_table_whole():
    """With 2 000 keys counting, an answer from the cache and an ask past
    the key's share each read by key alone: the lane's level is computed again
    only once a call in it was counted (or time moved it: the test below),
    the window's totals once a day."""
    r = _patched("reads", {LOOKUP: "lookup: { cap: 20_000, min: 1, max: 1, waitMs: 10_000 },"})
    assert r["called"]["statuses"] == [200] and r["firstHit"]["statuses"] == [200]
    assert r["hits"]["statuses"] == [200] * 5 and r["refused"]["statuses"] == [403] * 5
    level = "SEARCH node_spend USING PRIMARY KEY (lane=?)"          # every key's count in the lane
    assert level in r["called"]["plans"]
    whole = re.compile(r"^SCAN (TABLE )?(node_spend|lane_calls|nodes|seen|cache)\b")
    for step in ("firstHit", "hits", "refused"):
        plans = r[step]["plans"]
        assert level not in plans and [p for p in plans if whole.match(p)] == []


def test_a_lanes_level_is_kept_until_time_moves_it_and_not_an_instant_longer():
    """Between counted calls a refusal sums nothing — but the level is kept
    only until the first instant time moves it: a key's 32 days ending, a
    key turning 7 days old. At that instant the next ask is answered by the
    moved level, though no call was counted since: a refusal is never
    answered from a level time has moved."""
    r = _patched("boundaries", {LOOKUP: "lookup: { cap: 100, min: 5, max: 60, waitMs: 10_000 },"})
    first, before, after = r["first"], r["before"], r["after"]
    # A's 70 and B's 30 fill the lane of 100: B's share is 30, spent
    assert first["status"] == 403 and (first["word"]["spent"], first["word"]["share"]) == (30, 30)
    assert first["summed"]
    assert before["status"] == 403 and before["word"]["share"] == 30 and not before["summed"]
    # A's 32 days over: B alone counts, its share the ceiling
    assert after["status"] == 200 and (after["word"]["spent"], after["word"]["share"]) == (31, 60)
    assert after["summed"]

    young_first, young_before, young_after = r["youngFirst"], r["youngBefore"], r["youngAfter"]
    assert young_first["status"] == 403 and young_first["young"] is True and young_first["summed"]
    assert young_before["status"] == 403 and young_before["young"] is True and not young_before["summed"]
    assert young_after["status"] == 200 and young_after["summed"]


def test_a_key_at_its_share_hears_the_first_instant_the_level_would_carry_it_and_no_other():
    """A key at its share hears, beside its own renewal, the first instant
    the others' 32 days ending would raise its share past what it spent
    (`moves_at`), and its refusal frees then: it asks at that instant, not a
    month on. An end that raises the level but not past the floor holding
    the key is not said; with no end before its own that would carry it,
    nothing is — the refusal frees at its renewal. A young key the young
    keys' half holds as well is freed at the later of the two. A key the
    ceiling holds hears nothing either: an end that lifts the level past the
    ceiling carries it nowhere."""
    r = _patched("moves", {LOOKUP: "lookup: { cap: 100, min: 20, max: 60, waitMs: 10_000 },"})
    day0, refused = r["day0"], r["refused"]
    # 40 + 20 + 5 × 10 over a lane of 100: the level is 0, F's share the floor's 20, all spent
    assert refused["status"] == 403 and (refused["word"]["spent"], refused["word"]["share"]) == (20, 20)
    # tomorrow X leaves and the level is 16, under the floor: not said; the crowd's end carries F
    assert _day(refused["word"]["moves_at"]) == day0 + 2 and refused["frees"] == refused["word"]["moves_at"]
    assert _day(refused["word"]["renews_at"]) == day0 + 32
    assert r["dayBefore"]["status"] == 403
    served = r["served"]
    assert served["status"] == 200 and (served["word"]["spent"], served["word"]["share"]) == (21, 60)
    assert served["word"]["moves_at"] is None
    never = r["never"]
    assert never["status"] == 403 and (never["word"]["spent"], never["word"]["share"]) == (20, 20)
    assert never["word"]["moves_at"] is None and never["frees"] == never["word"]["renews_at"]
    assert _day(never["frees"]) == r["day2"] + 32
    # at the ceiling: tomorrow's level is the whole lane, the share still the ceiling's 60 — not said
    ceiling = r["ceiling"]
    assert ceiling["status"] == 403 and (ceiling["word"]["spent"], ceiling["word"]["share"]) == (60, 40)
    assert ceiling["word"]["moves_at"] is None and ceiling["frees"] == ceiling["word"]["renews_at"]
    # a young key the young keys' half holds too: freed at the later of the two, its week's end
    held = r["youngHeld"]
    assert held["status"] == 403 and _day(held["word"]["moves_at"]) == r["day3"] + 2
    assert r["youngFreesAfterBirthDays"] == pytest.approx(7, abs=1e-6)


def test_starts_are_a_full_pace_apart():
    """The desk's starts, by its clock, are the pace apart; Last.fm receives
    them as far apart, give or take the signing of each request."""
    r = _run("pace", "--real-pace")
    assert len(r["gaps"]) == 3 and min(r["gaps"]) >= 600
    assert min(r["receiptGaps"]) >= 600


def test_a_turn_further_than_the_lane_waits_is_refused_with_its_wait_and_costs_nothing():
    r = _run("busy", "--real-pace")
    # 2 s of turns at 0.6 s, the first a pace after the session's exchange
    assert r["statuses"].count(200) == 3 and r["statuses"].count(429) == 9
    assert all(b["retry_after"] >= 1 for b in r["busy"])
    assert r["counted"] == r["nowPlayingCalls"] == 3


def test_a_wait_is_told_in_whole_minutes_and_a_random_half_minute_never_the_tokens_second():
    """The lookups' bucket two and a half minutes short of a background
    token, then two hours: twenty asks are each told to come back at one
    whole minute of the clock — the one where a token's time at the lane's
    pace from the ask ends — and up to thirty seconds more, at random. Never
    the second the bucket's token comes, nor anything of its level, which
    as it moves would date another key's turn to a run of asks."""
    r = _run("retry")
    answers = r["shallow"] + r["deep"]
    assert all(a[:2] == [429, "busy"] for a in answers)
    for _, _, told, at in answers:
        minute = -(-(at + r["tokenMs"]) // 60_000) * 60_000
        assert minute - 1_000 <= at + told * 1_000 <= minute + 31_000, (minute - at, told)
    assert len({a[2] for a in answers}) > 1


def test_a_lanes_bucket_fills_by_the_instant_at_the_pace_its_32_days_allow():
    """Each lane's bucket fills at the fastest even pace that would carry it
    past its number in none of the windows to come — on an empty window
    about cap / 33 a day (cap / 32.5 at noon by today's days alone, the
    33 whole days to come binding) — holds a day of it, and fills by the
    instant: an hour, an hour's worth. Across a midnight, the window's oldest
    day leaving it, the pace does not jump. What a take leaves is stored
    (test_a_lanes_tokens_are_stored_without_an_instant), and a new instance
    reads it back (test_a_new_instance_keeps_the_refill_the_idle_time_gave)."""
    r = _run("buckets")
    caps = {"lookup": 20_000, "history": 12_000, "scrobble": 13_500, "connect": 2_500, "nowplaying": 1_000}
    for lane, cap in caps.items():
        assert cap / 33 - 1e-9 <= r["fresh"][lane] <= cap / 32.5 + 1e-9
    before, after = r["around"]["before"], r["around"]["after"]
    assert after["even"] == pytest.approx(before["even"], rel=1e-4)
    assert after["fill"] == pytest.approx(before["fill"], rel=1e-4)
    assert r["capacity"] == pytest.approx(r["around"]["after"]["even"] * DAY_MS, rel=1e-3)
    hour = r["hourLater"]
    assert hour["tokens"] == pytest.approx(hour["rate"] * 3_600_000, rel=1e-6) and 0 < hour["tokens"] < 50
    assert r["asked"] == 200 and r["stored"]["lane"] == "lookup"


def test_a_lanes_tokens_are_stored_without_an_instant():
    """What a take leaves is stored as a whole number of tokens — the level
    the bucket would reach by the end of the take's UTC hour, held to a full
    bucket — and that hour: never the instant of the take, which would be
    the lane's last call to the millisecond, nor a fraction that would date
    it. A full bucket's take stores the same number at the hour's fifth
    minute as at its fortieth: a full bucket fills no more, so a level
    projected without that hold would grow with the minute of the take."""
    r = _run("buckets")
    assert set(r["stored"]) == {"lane", "tokens", "hour"}
    assert r["stored"]["tokens"] == int(r["stored"]["tokens"]) and r["stored"]["hour"] == r["takeHour"]
    early, late = r["full"]
    assert early["hour"] == late["hour"] == r["takeHour"]
    assert early["tokens"] == late["tokens"] and abs(early["tokens"] - r["fullCapacity"]) < 1


def test_a_new_instance_keeps_the_refill_the_idle_time_gave():
    """The runtime starts a new instance whenever the desk has sat idle: at a
    quiet hour, nearly every ask meets one. A bucket read back is its stored
    level less what is left of the day at the even pace — no refill lost, so
    no bucket empties for want of traffic: a token over the reserve taken,
    none over it at once after a restart, ten minutes' refill there ten
    minutes on."""
    r = _run("idle")
    assert (r["first"], r["second"], r["third"]) == (200, 429, 200)
    assert r["upstream"] == ["Idle 0", "Idle 2"]
    refill = r["even"] * 600_000
    assert r["left"] + refill - 1 < r["tenLater"] <= r["left"] + refill + 1e-6


def test_keys_waiting_take_the_turns_in_alternation_and_a_lone_key_takes_them_all():
    """Turns, not first come first served: two keys' lookups waiting at once
    alternate — the key served goes behind every key waiting, and a key
    that comes to wait joins at the back (the first key's second ask may
    reach the desk before the other's first: it is then ahead) — until one
    has none left; one key alone takes every turn, a pace apart. A person's
    lookup goes at the first turn it waits at, before the background's."""
    r = _run("turns", "--real-pace")
    assert r["statuses"] == [200] * 8 and Counter(r["order"]) == {"A": 4, "B": 4}
    order = r["order"]
    start = order.index("B" if order[0] == "A" else "A") - 1
    end = min(len(order) - 1 - order[::-1].index(k) for k in "AB")
    assert start <= 1 and end - start >= 4 and all(x != y for x, y in zip(order[start:end], order[start + 1:end + 1]))
    assert r["loneStatuses"] == [200] * 4 and min(r["loneGaps"]) >= 600
    assert r["mixedStatuses"] == [200] * 4 and r["mixedOrder"].index("Person") <= 1


def test_a_key_served_goes_to_the_back_so_keys_with_one_ask_waiting_take_their_turns():
    """One key keeps eight lookups waiting, six keys one each, asked again
    as each is answered. The key served goes to the back of the turns — the
    one whose only ask was answered too, when it asks again — so the heavy
    key takes one turn in seven, not every other."""
    r = _patched("manyKeys", {"const PACE_MS = 600;": "const PACE_MS = 100;"}, "--real-pace",
                 "--lights", "6", "--rounds", "3")
    assert r["lightStatuses"] == [[200] * 3] * 6
    # from the light keys' first turn on, the heavy key takes one in seven
    tail = r["order"][next(i for i, k in enumerate(r["order"]) if k != "H"):]
    assert tail.count("H") <= len(tail) // 7 + 1, r["order"]


def test_a_background_lookup_stops_at_the_persons_reserve_and_a_persons_goes_below_it():
    """A quarter of the lookups' bucket is the persons': a background lookup
    takes a token only above it, and is told when one over it comes; a
    person's lookup takes one below it. No lane lends here."""
    r = _run("reserve")
    steps = {name: (status, error, retry) for name, status, error, retry, _ in r["steps"]}
    assert r["reserve"] == r["capacity"] / 4
    assert steps["Background 0"][0] == 200
    assert steps["Background 1"][:2] == (429, "busy") and steps["Background 1"][2] >= 1
    assert steps["Person 0"][0] == 200 and steps["Person 1"][0] == 200
    assert steps["Background 2"][:2] == (429, "busy")
    assert r["steps"][3][4] < 0                                    # the persons went below the reserve
    assert r["classes"] == ["background", "background", "person", "person", "background"]
    assert r["upstream"] == ["Background 0", "Person 0", "Person 1"] and r["lent"] == 0


def test_a_key_claiming_a_person_past_its_bound_is_served_as_background_never_refused():
    """X-Sautium-Ask: person is the node's word, unsigned: a key may claim
    it 30 times at once and 120 a day. Past that its lookups are the
    background's — served, never refused for the claim; the claim refills
    by the instant (one each 12 minutes)."""
    r = _run("abuse")
    assert r["statuses"] == [[200, None]] * 31
    assert r["first"] == ["person"] * 30 + ["background"]
    assert r["refilled"] == [200, 200] and r["second"] == ["person", "background"]


def test_a_new_instance_and_a_key_of_this_week_grant_no_persons_claim():
    """A restart grants no claim: a key the instance has not seen starts
    empty and refills from the instance's start, one each 12 minutes — a
    crowd of keys, or an eviction, takes the persons' reserve no faster
    than the claims' pace. A key born this week claims none: served, as the
    background's."""
    r = _run("abuse")
    assert r["afterRestart"] == 200 and r["third"] == ["background"]
    assert r["later"] == 200 and r["fourth"] == ["person"]
    assert r["youngStatuses"] == [200] * 3 and r["youngClasses"] == ["background"] * 3


# --- The session exchange: a day's bound for each network -------------------

def test_one_network_makes_five_session_exchanges_a_day():
    """Nine at once from one address, each of a key of its own: five reach
    Last.fm, whatever Last.fm says of them, and are counted as they are given
    their turns. The next is told the UTC day's end — with the lane's own
    tokens gone and other lanes' to lend, and by a desk started again — and
    asks nothing."""
    r = _run("networks")
    assert Counter(r["burst"]) == {200: 5, 429: 4} and r["burstCalls"] == 5
    assert (r["sixth"]["status"], r["sixth"]["error"], r["sixth"]["why"]) == (429, "busy", "network")
    assert r["sixth"]["frees_at"] == r["midnight"] and 0 < r["sixth"]["retry_after"] <= 3600
    assert r["afterRestart"] == [429, None, "network"]
    assert r["calls"][0] == r["calls"][1]                # what was asked is what is counted


def test_a_network_at_its_bound_holds_nobody_else_back():
    r = _run("networks")
    assert r["elsewhere"] == [200, True, None] and r["lent"] == [["connect", 1]]
    assert r["lookup"] == 200
    assert r["v6"] == [None] * 5 + ["network"] and r["otherV6"] == [200, True, None]
    assert r["networks"] == [1, 1, 5, 5]


def test_the_days_exchanges_are_counted_by_how_they_ended_and_name_no_one():
    r = _run("networks")
    assert dict(r["days"]) == {"connected": 7, "denied": 5, "network": 7}
    assert r["columns"] == [["asks", "day", "n", "network"], ["day", "ended", "n"]]


def test_a_new_day_gives_a_network_its_exchanges_again_and_forgets_the_last():
    r = _run("networks")
    assert r["nextDay"] == [200, True, None] and r["sameToken"] is False
    assert r["swept"] == [1, 2]


def test_newcomers_connect_as_well_with_a_stranger_at_work_as_without_one():
    quiet, busy = _run("newcomers"), _run("newcomers", "--stranger")
    assert quiet["connected"] == busy["connected"] == 10
    assert busy["asked"] == 600 and busy["calls"] == 15
    assert busy["days"] == {"connected": 10, "denied": 5, "network": 595}


def test_an_exchange_given_back_is_not_its_networks():
    r = _run("networkGivenBack")
    assert r["answer"] == [503, "stopped"] and r["calls"] == 0
    assert r["networks"] == [0] and r["days"] == [["stopped", 1]]


def test_an_exchange_lastfm_failed_is_none_of_its_networks_five():
    """Last.fm down, or its 29: once it is back the network connects. The
    asks themselves have a bound, so a network that asks on through an outage
    does not take the lane."""
    r = _run("networkFailures")
    assert r["failed"] == [[502, None]] * 5 and r["limited"] == [429, None] and r["after"] == [[0, 6]]
    assert r["up"] == [200, None] and r["upRow"] == [[1, 7]]
    assert r["atTheAsks"] == [[1, 10]]
    assert r["eleventh"] == [429, "network"] and r["eleventhCalls"] == 0


# --- Stops: fail closed at 33, 26, 10 or the owner's word; back off at 29 ----

def test_a_rate_limit_backs_the_pace_off_and_the_backoff_outlives_a_restart():
    r = _run("stops")
    # told the whole minute of the clock the backoff ends in, and up to half
    # a minute more: never sooner than the backoff (30 s)
    assert r["limited"]["first"][0] == 429 and 30 <= r["limited"]["first"][1] <= 120
    assert r["limited"]["next"][0] == 429 and r["limited"]["next"][1] >= 29
    assert r["limited"]["afterRestart"] == 429 and r["limited"]["calls"] == 0
    assert r["limited"]["kept"][0]["ms"] == 30_000


def test_turns_waiting_when_lastfm_backs_off_or_stops_go_back_unasked_and_uncounted():
    """Five asks hold turns 0.6 s apart. A 29 on the first: the turns still
    waiting ask Last.fm nothing. The backoff over, five more, and Last.fm
    takes a second to give the first its 26: the second has left by then
    and is answered; the three still waiting meet the stop at their start
    and ask nothing. Only the calls Last.fm received are counted."""
    r = _run("queued", "--real-pace")
    assert r["limited"] == [[429, "busy"]] * 5 and r["limitedCalls"] == 1
    assert r["limitedCounted"] == [1, 1]
    assert Counter(map(tuple, r["stopped"])) == {(503, "stopped"): 4, (200, None): 1}
    assert r["stoppedCalls"] == 2 and r["stoppedCounted"] == [3, 3]


def test_a_turn_given_back_returns_its_claim_its_stored_token_and_its_days_miss():
    """A person's lookup is given its turn before a UTC midnight, and a stop
    comes between its turn and its call, after it: Last.fm is asked nothing,
    and the turn goes back whole — its count, the miss on the day the turn
    counted it (not the next), the person's claim, and the token, in the
    store as in memory."""
    r = _run("release")
    assert r["answer"] == [503, "stopped", False] and r["classes"] == ["person"]
    assert r["calls"] == 0 and r["counted"] == 0
    assert r["days"] == [[r["day"], 0]]
    assert r["claim"] == pytest.approx(30)
    assert 0 <= r["tokens"] - r["readBack"] < 1          # stored as a whole number, under the level


def test_a_call_on_its_way_when_a_29_came_answers_within_that_backoff():
    """Last.fm slow to answer one call while the next draws a 29: the slow
    call's success, a call that left before the backoff, does not end it —
    the turns still waiting go back unasked, uncounted and uncharged — and
    its 29 is the same episode's, doubling nothing. A call after the
    backoff that draws a 29 doubles it; one after that answered ends it."""
    r = _run("overlap", "--real-pace")
    # (status, error, charged) — the asks reach the desk in no set order
    answers = lambda key: Counter(map(tuple, r[key]))
    assert answers("slow") == {(200, None, True): 1, (429, "busy", True): 1, (429, "busy", False): 3}
    assert r["slowCalls"] == 2 and r["slowCounted"] == 2 and r["slowKept"] == [30_000]
    # the backoff over: a fresh 29 doubles it, the slow call's own 29 does not
    assert answers("both") == {(429, "busy", True): 2, (429, "busy", False): 3}
    assert r["bothCalls"] == 2 and r["bothKept"] == [60_000]
    assert r["again"] == 429 and r["againKept"] == [120_000]
    assert r["after"] == 200 and r["afterKept"] == []


def test_one_ask_lastfm_answers_oddly_is_held_back_alone():
    """A page that is not the API's: the item is held, for every asker, under
    a word that ends the node's ask and not its lane; nobody else's ask
    waits. Odd again, held twice as long; answered well, held no more."""
    r = _run("oddPage")
    odd = [200, False, 0]
    assert r["first"] == odd and r["held"] == odd and r["heldCalls"] == 0
    assert r["others"] == [[200, True, None], [200, True, None], 200] and r["backoff"] == []
    assert r["again"] == odd and r["stillHeld"] == odd and r["stillHeldCalls"] == 0
    assert r["wellAtLast"] == [200, True, None]


def test_a_persons_own_ask_lastfm_answers_oddly_waits_and_only_that_one():
    r = _run("oddPage")
    assert r["ownExchange"] is None and r["ownStillHeld"] == [429, None, "busy"] and r["ownStillHeldCalls"] == 0
    assert r["othersGoOn"] == 200


def test_a_second_different_ask_answered_oddly_backs_everyone_off():
    """Two asks in a row that Last.fm answers with no API answer: a block, not
    what they hold. The whole desk waits, and twice as long while it lasts."""
    r = _run("oddPage")
    assert r["one"] == [200, False, 0] and r["two"] == [429, None, "busy"] and 30 <= r["wait"] <= 120
    assert r["everyone"] == [429, None, "busy"] and r["everyoneCalls"] == 0 and r["kept"] == [30_000]
    assert r["three"] == [429, None, "busy"] and r["keptThen"] == [60_000]
    assert r["over"] == [200, True, None] and r["backoffAfter"] == []


def test_a_nodes_second_odd_name_does_not_begin_everyones_wait_again():
    r = _run("oddPage")
    assert r["twice"] == [[200, False, 0], [429, None, "busy"]]
    assert r["afterTheWait"] == [200, False, 0] and r["afterTheWaitCalls"] == 0
    assert r["goesOn"] == [200, True, None] and r["backoffAtLast"] == []


def test_a_refusal_after_a_refusal_doubles_the_backoff_and_an_answer_ends_it():
    r = _run("stops")
    # the backoff doubled to 60 s: told the whole minute it ends in, and up
    # to half a minute more
    assert r["challenge"][0] == 429 and 60 <= r["challenge"][1] <= 150
    assert r["answered"] == 200 and r["backoffAfterAnswer"] == []


def test_error_33_stops_every_read_and_the_scrobbling_methods_go_on():
    r = _run("stops")
    assert r["pro"]["error"] == "stopped"
    assert r["afterPro"] == {"lookup": 503, "history": 503, "scrobble": 200, "nowplaying": 200, "session": 200}
    assert r["afterProCalls"] == 3


def test_a_stop_holds_until_the_owner_names_a_time_after_it():
    r = _run("stops")
    assert r["resumedBefore"] == 503
    assert r["resumedAfter"] == 200
    assert r["stillResumed"] == 200          # the variable gone, the lifted stop stays lifted


def test_error_26_and_error_10_stop_everything():
    r = _run("stops")
    assert r["suspended"] == 503
    assert r["afterSuspended"] == {"lookup": 503, "scrobble": 503, "session": 503}
    assert r["afterSuspendedCalls"] == 0
    assert r["stopRows"] == [["all", 26]]
    assert r["liftedFrom26"] == 200
    assert (r["invalidKey"], r["afterInvalidKey"]) == (503, 503)


def test_the_owners_pause_refuses_every_route_and_asks_nothing():
    r = _run("stops")
    assert r["paused"] == [503, 503, 503] and r["pausedCalls"] == 0
    assert r["unpaused"] == 200


def test_a_deploy_without_its_secret_asks_nothing_and_records_no_stop():
    r = _run("stops")
    assert r["noSecret"] == 503 and r["noSecretCalls"] == 0
    assert r["stopsAfterNoSecret"] == 0


# --- Scrobbling: signed for the asking node's own session, batched ------------

def test_the_authorisation_page_carries_the_workers_key_and_the_nodes_callback_and_costs_no_call():
    r = _run("account")
    assert r["url"]["url"].startswith("https://www.last.fm/api/auth/?api_key=")
    assert r["url"]["url"].endswith("&cb=http%3A%2F%2F192.0.2.10%3A8800%2Flastfm%2Fauth%2Fcallback%2Fabc")
    assert r["urlCarriesWorkerKey"] is True and r["urlCalls"] == 0
    assert r["badCb"] == 400


def test_the_session_exchange_hands_back_the_session_and_its_ticket():
    r = _run("account")
    data = r["session"]["data"]
    assert data["username"] == "Alice-LFM" and data["sk"] and data["ticket"].startswith("1.")
    assert r["badToken"]["ok"] is False and r["badToken"]["lastfm"]["error"] == 14


def test_the_worker_signs_only_the_exempt_methods_and_never_a_read():
    r = _run("account")
    assert r["signedMethods"] == ["auth.getSession", "track.scrobble", "track.updateNowPlaying"]
    assert r["unsignedWithSk"] == 0
    assert _run("history")["firstParams"].keys() >= {"user", "limit"}
    assert not {"sk", "api_sig"} & set(_run("history")["firstParams"])


def test_a_batch_carries_at_most_fifty_scrobbles_each_as_lastfm_takes_it():
    r = _run("account")
    assert r["scrobbled"]["data"] == {"accepted": 2, "ignored": 1, "ignored_codes": [0, 1, 0]}
    p = r["scrobbleParams"]
    assert p["method"] == "track.scrobble" and p["api_sig"] and p["sk"]
    assert (p["artist[0]"], p["track[0]"], p["album[0]"], p["duration[0]"]) == ("Artist 0", "Track 0", "Album", "245")
    assert "album[1]" not in p and p["timestamp[2]"].isdigit()
    assert (r["fifty"], r["fiftyOne"], r["empty"], r["extraPlayField"]) == (200, 400, 400, 400)


def test_now_playing_goes_signed_in_its_own_lane():
    r = _run("account")
    assert r["nowPlaying"]["ok"] is True and r["nowPlaying"]["share"]["lane"] == "nowplaying"
    assert r["nowPlayingParams"]["method"] == "track.updateNowPlaying" and r["nowPlayingParams"]["api_sig"]
    assert r["lanes"] == {"lookup": 1, "nowplaying": 1, "connect": 2, "scrobble": 3}   # sessions: their own lane


def test_the_ticket_is_the_asking_keys_own_session_and_nothing_else():
    r = _run("account")
    assert r["otherKey"].keys() == {"error", "now"} and r["otherKey"]["error"] == "ticket"
    assert (r["otherSk"], r["otherName"], r["forged"], r["oldVersion"]) == (403, 403, 403, 403)
    assert r["historyOtherKey"] == 403
    assert r["refusedCalls"] == 0


def test_a_session_lastfm_no_longer_honours_is_its_verdict_and_stops_nothing():
    r = _run("account")
    assert r["revoked"]["ok"] is False and r["revoked"]["lastfm"]["error"] == 9
    assert r["stopsAfterRevoked"] == 0


# --- The history: the account's own newest listens, never kept ---------------

def test_a_history_page_is_the_accounts_own_newest_listens_reshaped():
    r = _run("history")
    first = r["first"]
    assert first["status"] == 200 and first["total"] == 1200 and first["count"] == 200
    assert set(first["top"]) == {"played_at", "artist", "artist_mbid", "title", "mbid", "album", "album_mbid"}
    assert first["top"]["title"] == "Song 0"          # the one playing now is no listen
    assert r["firstParams"]["user"] == "Alice-LFM" and r["firstParams"]["limit"] == "200"
    assert r["nextParams"]["to"] and r["nextParams"]["from"]
    assert r["next"]["count"] == 200
    assert r["single"] == 1                            # a one-listen page, as Last.fm answers it
    assert r["badBound"] == 400


def test_every_history_answer_carries_the_bound_the_owner_sets():
    r = _run("history")
    assert r["first"]["bound"] == 5000
    assert r["boundFromVariable"] == 3000
    assert r["boundTooSmall"] == 5000


def test_no_user_scoped_answer_is_cached_or_served_to_another_node():
    r = _run("history")
    assert r["notCached"] == 1 and r["cacheRows"] == 0
    assert r["first"]["stamps"] == [None, None]
    assert r["otherAccount"] == 403


# --- Privacy: counts only, contents forwarded and forgotten, no logs ---------

def test_nothing_a_node_sent_is_kept_anywhere_in_the_workers_store():
    r = _run("privacy")
    assert r["leakedInStore"] == []
    assert r["connects"] == [[1], [["connected", 1]]]    # the network's row is there, its address is not
    assert r["nodeRow"][0] == ["lane", "n", "pubkey", "started"]


def test_the_worker_logs_nothing():
    r = _run("privacy")
    assert r["consoleLines"] == []
    assert r["source"]["consoleCalls"] == 0


def test_workers_logs_are_off_and_the_desk_is_one_sqlite_object():
    config = tomllib.loads((WORKER / "lastfm.toml").read_text())
    assert config["name"] == "sautium-lastfm" and config["main"] == "lastfm.js"
    assert config["observability"]["enabled"] is False
    assert config["observability"]["logs"] == {"enabled": False, "invocation_logs": False}
    assert config["keep_vars"] is True
    assert config["durable_objects"]["bindings"] == [{"name": "DESK", "class_name": "LastfmDesk"}]
    assert config["exports"]["LastfmDesk"] == {"type": "durable-object", "storage": "sqlite"}
    assert [b["name"] for b in config["ratelimits"]] == ["BRAKE_ADDRESS"]
    assert "vars" not in config            # the owner's variables live in Cloudflare's dashboard


def test_neither_the_key_nor_the_secret_is_in_the_workers_files():
    for name in ("lastfm.js", "lastfm.toml", "birth.js"):
        text = (WORKER / name).read_text()
        assert not re.search(r"\b[0-9a-f]{32}\b", text), name
