"""
Catalog queries + result formatting shared by the two assistant tool surfaces.

The MCP server (`mcp/assistant_server.py`, driving Claude Code / Codex) and the
API-provider tool registry (`backend/tools/definitions.py`, driving Anthropic /
OpenAI) expose the SAME tools to the model and used to carry two copies of every
query — which is how one surface could drift owned-only while the other learned
about streaming. They now share this module; each passes its own query executor
(the MCP server has a psycopg2 connection of its own, the backend has db_pool).

Everything here speaks the CANONICAL identity: `tracks.id` / `albums.id` UUIDs,
which owned rows and not-owned (streamable) rows both carry. `media_files.id` is
the id of a FILE and appears only where a file is the subject.
"""

import json
import re
import uuid as _uuid

import psycopg2.errors

import outside_text
from ensemble_instruments import present_instruments
from hqplayer_client import format_time
from sql_queries import ARTIST_OWNED, OWNED_IDS, Match, SearchTooLong, Typed, TypedAlbum, best_rip_order, owned_rank

# Lexical candidate sources, each behind its trigram GIN index (`%` — a bare
# `similarity(col, q) > x` cannot use one and seq-scans 3M rows). A name and a
# title match as in Discovery (sql_queries.Typed), and in its order: what the
# person owns and what is named so by whole words (`mine`) before anything he
# does not own, then the score, ownership breaking its ties (CREDITS-1 Q13).
# Asked for his own alone (`owned_only`), the cut is made among his own.
def _matched(m: Match, table: str, row: str, name: str, owned: str, limit: int, join: str = "") -> str:
    # The score is read of the few kept (of a common word's titles it is a third
    # of the time), and once: a match that joins its tracks is MATERIALIZED, or
    # the score is read again for every track of a matched artist
    return f"""
    SELECT {row}.id, {m.score} AS s, {row}.mine
    FROM (SELECT {row}.*, (NOT %(owned_only)s AND {m.whole} AND {owned}) IS TRUE AS mine
          FROM {table} {row} {join}
          WHERE {m.retrieve} AND (NOT %(owned_only)s OR {owned})
          ORDER BY mine DESC, {m.order} DESC, ({owned}) DESC, {row}.{name}, {row}.id
          LIMIT {limit}) {row}"""


def _titled(m: Match, kind: str, row: str, limit: int) -> str:
    return _matched(m, f"{kind}s", row, "title", "own.id IS NOT NULL", limit,
                    f"LEFT JOIN ({OWNED_IDS[kind]}) own ON own.id = {row}.id")


def _artist_match(typed: Typed) -> str:
    # Who is owned is asked once a row (the fence): of a composer it is a
    # millisecond and more. Beside that price the planner took one process for
    # as good as three to read the names (2.5 s for 0.3), so they are found first
    named = typed.name("a.name_latin", "a.name")
    return f"""
    WITH named AS MATERIALIZED (SELECT a.id, a.name, a.name_latin FROM artists a WHERE {named.retrieve})
    {_matched(named._replace(retrieve="true"), "named", "a", "name", "own.has", 25,
              f"CROSS JOIN LATERAL (SELECT {ARTIST_OWNED} AS has OFFSET 0) own")}"""


def _album_match(typed: TypedAlbum) -> str:
    return _titled(typed.album("al"), "album", "al", 25)


def _track_match(typed: Typed) -> str:
    return _titled(typed.title("t.title_latin", "t.title"), "track", "t", 300)


def _halves_match(typed: Typed) -> str | None:
    """The tracks whose title and artist hold the words between them. A few
    hundred, so whether one is owned is asked of each (the fence): joined, the
    planner could read all the owned tracks again for each of them."""
    halves = typed.halves("tracks", "t")
    return halves and _matched(halves, "tracks", "t", "title", "own.has", 100,
                               "CROSS JOIN LATERAL (SELECT EXISTS (SELECT 1 FROM owned_files f "
                               "WHERE f.track_id = t.id) AS has OFFSET 0) own")


# Tracks OF a matched album, both layers: an owned album reaches them through its
# files (here or at the HQPlayer — owned_files), a not-owned one through its
# MusicBrainz tracklist.
_ALB_TRACKS = """
    SELECT atr.track_id, alb.s, alb.mine, false AS titled FROM alb JOIN album_tracks atr ON atr.album_id = alb.id
    UNION ALL
    SELECT f.track_id, alb.s, alb.mine, false FROM alb
      JOIN album_variants av ON av.album_id = alb.id
      JOIN owned_files f ON f.album_variant_id = av.id"""

# The albums a found track (`best`) is on, by the same two layers. A term that
# only narrows starts from them: asked the other way round, every album a word
# names (26 000 of "the") was gone through for every track found.
_ITS_ALBUMS = """
    SELECT atr.album_id FROM album_tracks atr WHERE atr.track_id = best.track_id
    UNION ALL
    SELECT av.album_id FROM owned_files f JOIN album_variants av ON av.id = f.album_variant_id
     WHERE f.track_id = best.track_id"""

# One row per track with both layers resolved: the owned file that would play
# (if any — a local rip or a copy in the HQPlayer's library, the one the active
# output opens natively first: param hqp_id) and the tracklist
# row that carries a not-owned track's album, length and cover. `here` is the
# file's and its copy's rows alone (not away): the MCP server is a process of its own and
# holds no record of which folders answer (scanner.gone_prefixes) — the play
# routes its tools call read each slot's way in themselves.
_OWN_LATERAL = f"""
    LEFT JOIN LATERAL (
        SELECT f.id, f.location::text AS location, f.cover_id, f.duration_seconds,
               f.is_lossless, f.track_number, f.disc_number, f.sample_rate, f.bit_depth,
               f.file_path, al.id AS album_id, al.title AS album, al.release_year
        FROM (
            SELECT mf.id, av.location, av.hqp_endpoint_id,
                   (av.absent_since IS NULL AND mf.absent_since IS NULL) AS here,
                   mf.album_variant_id, mf.cover_id, mf.duration_seconds, mf.is_lossless,
                   mf.track_number, mf.disc_number, mf.sample_rate, mf.bit_depth, mf.file_path
            FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
            WHERE mf.track_id = t.id
            UNION ALL
            SELECT hf.id, av.location, av.hqp_endpoint_id, true,
                   hf.album_variant_id, NULL::uuid, hf.duration_seconds, hf.is_lossless,
                   hf.track_number, hf.disc_number, hf.sample_rate, hf.bit_depth, hf.hqp_path
            FROM hqp_library_files hf JOIN album_variants av ON av.id = hf.album_variant_id
            WHERE hf.track_id = t.id
        ) f
        JOIN album_variants av ON av.id = f.album_variant_id
        JOIN albums al ON al.id = av.album_id
        ORDER BY {owned_rank('f')}, {best_rip_order('f')} LIMIT 1) own ON true"""


def active_hqp_endpoint(q):
    """The hqp_endpoints id of the HQPlayer that is the active output, else
    None — from the saved settings, so the MCP server (its own process, no
    playback manager) ranks copies the way the backend does. The view holds
    these three rows and no other: the MCP server reads as the assistant's
    login, which never sees user_settings itself."""
    rows = q("SELECT key, value FROM assistant_settings")
    kv = {r["key"]: r["value"] for r in rows}
    if kv.get("output.type") != "hqplayer":
        return None
    host = kv.get("hqplayer.host")
    if not host:
        return None
    port = int(kv.get("hqplayer.port") or 4321)
    rows = q("SELECT id FROM hqp_endpoints WHERE host = %(h)s AND port = %(p)s", {"h": host, "p": port})
    return rows[0]["id"] if rows else None


def hqp_list(lines: list, title: str, items, why: str, line) -> None:
    """One of HQPlayer's lists (`HQPlayerClient.get_filters` and its kin)
    as the assistant reads it — and when HQPlayer did not give it (None),
    that and `why`, its refusal: read as "none", an absent list has the
    assistant tell the owner HQPlayer offers nothing."""
    if items is None:
        lines.append(f"{title}: HQPlayer did not list them ({why}).")
    elif not items:
        lines.append(f"{title}: none.")
    else:
        lines.append(f"{title} ({len(items)}):")
        lines.extend(line(x) for x in items)


_HQP_LISTS = {"filter": ("filters", "Filter", "Available filters"),
              "shaper": ("dithers/shapers", "Shaper", "Available shapers"),
              "profile": ("matrix profiles", "Profile", "Available")}


def hqp_pick(kind: str, items, name: str, why: str, key=lambda x: x) -> tuple:
    """A filter, a shaper or a matrix profile picked by name off HQPlayer's
    list, as both assistant surfaces pick it: the name exactly as written —
    two can differ in case alone — else in any case, else the first that
    contains it. (match, None), or (None, what the assistant says: HQPlayer
    did not list them — `why`, its refusal — lists none, or none by that
    name). An empty profile list lets the name through — HQPlayer's own
    answer to it decides (match: the name itself)."""
    plural, label, available = _HQP_LISTS[kind]
    if items is None:
        return None, f"HQPlayer did not list its {plural} ({why}) — nothing was changed."
    if not items:
        return ((name, None) if kind == "profile"
                else (None, f"HQPlayer lists no {plural} in its current mode."))
    wanted = name.lower()
    match = (next((x for x in items if key(x) == name), None)
             or next((x for x in items if key(x).lower() == wanted), None)
             or next((x for x in items if wanted in key(x).lower()), None))
    if match is None:
        return None, f"{label} '{name}' not found. {available}: {', '.join(key(x) for x in items)}"
    return match, None


def hqp_change_text(outcome: dict, what: str, done: str) -> str:
    """A DSP change's outcome (playback.hqp_backend.change_dsp, the one path
    behind /api/hqplayer/config and /filter) as the assistant tells it: refused in
    HQPlayer's words; taken and still building — HQPlayer answers nothing
    until a build is done —; building before it answered at all (the knob
    still `pending`: whether it took it shows once it does); or `done`,
    taken at once."""
    if outcome.get("failed"):
        return f"HQPlayer did not take {what}: {'; '.join(outcome['failed'].values())}"
    if outcome.get("building") and outcome.get("pending"):
        return (f"HQPlayer is building {what} — it answers nothing until the build is done, "
                "and whether it took it shows then.")
    if outcome.get("building"):
        return (f"HQPlayer took {what} and is building it — it answers nothing until the "
                "build is done, then plays on with it.")
    return done


# HQPlayer's two filter slots as the assistant names them — by the sources
# each runs, the HQPlayer screen's own hint lines — and why a filter it was
# not told the slot of went where it went (routers.hqplayer.set_filter's `by`);
# hqp_assistant's rate check names the slot it checks in with them
HQP_SLOTS = {"1x": "the 1x slot (44.1 and 48 kHz sources)",
             "nx": "the Nx slot (88.2 kHz and above)",
             "both": "both slots, 1x and Nx"}
HQP_SLOT_BY = {"playing": "the one this track uses",
               "next": "the one the next track uses",
               "nothing": "nothing plays or waits in the queue",
               "unknown": "the track's rate is known only once HQPlayer plays it"}


def hqp_slot(slot: str) -> tuple:
    """The slot hqplayer_set_filter was asked for, on both surfaces:
    ("1x" | "nx" | "both" | None — the slot in use —, None), or (None, what
    the assistant says: not one of HQPlayer's)."""
    wanted = (slot or "").strip().lower()
    if wanted in ("", *HQP_SLOTS):
        return wanted or None, None
    return None, f"Slot '{slot}' is not one of HQPlayer's: 1x, nx or both — nothing was changed."


def hqp_filter_text(outcome: dict, name: str, desc: str) -> str:
    """hqplayer_set_filter's answer on both surfaces: the change's outcome
    (hqp_change_text) and, unless HQPlayer refused it, the slot it went to,
    with why that one when the assistant named none (routers.hqplayer.
    set_filter's `slot` and `by`). Nothing of slots for an HQPlayer that
    reports none."""
    said = hqp_change_text(outcome, f"the filter {name}",
                           f"Filter set to: {name}" + (f" — {desc}" if desc else ""))
    if outcome.get("failed") or outcome["by"] == "unreported":
        return said
    why = HQP_SLOT_BY.get(outcome["by"])
    return f"{said}\nIn {HQP_SLOTS[outcome['slot']]}" + (f" — {why}" if why else "") + "."


# The assistant's HQPlayer transport (/api/player/<command>): what failed,
# and what it says when HQPlayer took it.
_HQP_TRANSPORT = {"play": ("start playback", "Playback started."),
                  "pause": ("pause", "Playback paused."),
                  "stop": ("stop", "Playback stopped."),
                  "next": ("skip", "Skipped to next track."),
                  "previous": ("go back", "Went back: past the first 3 seconds to the track's start, else to the track before."),
                  "volume/up": ("change volume", "Volume increased."),
                  "volume/down": ("change volume", "Volume decreased."),
                  "volume": ("set volume", "Volume set to {level}.")}


# A Next or Previous the output found at that end of the queue (`end`): nothing
# sent, what plays plays on (B-464)
_QUEUE_ENDS = {"next": "The queue ends here: there is no track after this one.",
               "previous": "The queue starts here: there is no track before this one."}


def hqp_transport_text(command: str, outcome: dict, **values) -> str:
    """A transport command's outcome as the assistant tells it: done — or,
    for a Next or Previous at that end of the queue, that it ends there
    (`end`) — or refused in the output's own words
    (routers.player._transport)."""
    failed, done = _HQP_TRANSPORT[command]
    if outcome.get("ok") and outcome.get("end"):
        return _QUEUE_ENDS[command]
    if outcome.get("ok"):
        return done.format(**values)
    return f"Failed to {failed}: {outcome.get('refusal') or 'HQPlayer did not confirm it'}"


# What the node says of its outputs and its player (playback backends' `id`,
# their PlayerStatus.state): its own words. Anything else is marked.
_OUTPUT_TYPES = frozenset({"hqplayer", "dlna", "local", "browser"})
_PLAYER_STATES = frozenset({"stopped", "paused", "playing", "stopping", "loading", "unknown",
                            "disconnected"})
QUEUE_PAGE_MAX = 100
# get_player_state's answer stays whole on both CLIs, each by its own measure
# (2026-11-19, 2.1.241-2.1.316 and codex 0.149): Claude Code stubs a tool
# answer whose JSON string — the answer stringified once more, a backslash in
# a title eight characters by then — passes ~46,000 characters; Codex cuts one
# past ~46,000 UTF-8 bytes in the middle. Each outside value is cut, and a
# queue page ends before either measure of the whole answer passes the budget.
OUTSIDE_CUT = 200
ANSWER_BUDGET = 32_000
PLAYER_STATE_DOC = (
    "What the user's player is doing: the selected audio output (and whether the hqplayer_* tools "
    "work on it), the track playing and its position, and a page of the queue with each slot's "
    "track UUID. Nothing else tells you what plays — call this whenever the answer depends on it "
    "('this track', 'the queue', why playback does not start). Names and titles come marked as "
    "data. queue_offset and queue_limit (1..100, default 50) page through a long queue; a page "
    "may end sooner, and next_offset then says where the next one starts.")


def _uuid_or_none(value) -> str | None:
    return next(iter(valid_uuids([value])), None)


def answer_fits(text: str) -> bool:
    """`text` within ANSWER_BUDGET by both CLIs' measures (above)."""
    return (len(json.dumps(text, ensure_ascii=False)) <= ANSWER_BUDGET
            and len(text.encode("utf-8")) <= ANSWER_BUDGET)


def player_state(status: dict, playlist: dict, offset: int = 0, limit: int = 50) -> str:
    """get_player_state's answer from /api/player/status and /api/player/playlist:
    the selected output, what plays and a page of the queue, as JSON — what the
    node makes or checks plain, every name and title from outside marked
    (outside_text). The output comes first because it decides which tools work
    at all: the hqplayer_* family commands the HQPlayer device and refuses while
    the sound goes elsewhere. The status names the selected output attached or
    not (PlaybackManager.output_info) — the model needs it precisely when a
    sleeping renderer or a stalled HQPlayer is why playback will not start. The
    queue is the node's own and is listed whether or not an output reports."""
    mark = outside_text.Answer(OUTSIDE_CUT)
    out = status.get("output") or {}
    otype = out.get("type")
    state = status.get("state") or "disconnected"
    reporting = state != "disconnected"
    label = mark(out.get("label"))
    answer = {
        "notice": outside_text.NOTICE,
        "output": {
            "type": otype if otype is None or otype in _OUTPUT_TYPES else mark(otype),
            "label": label,
            "attached": bool(out.get("attached", reporting)),
            "reporting": reporting,
            "tools": ("HQPlayer transport/DSP tools are available." if otype == "hqplayer" else
                      "hqplayer_* tools will refuse — use play_track / play_album / play_similar / "
                      "add_to_queue, which follow this output."),
        },
        "state": state if state in _PLAYER_STATES else mark(state),
        "now_playing": None,
    }
    slot = status.get("track_index")
    current = slot - 1 if reporting and isinstance(slot, int) and slot >= 1 else None
    if reporting and status.get("song"):
        answer["now_playing"] = {
            "track_id": _uuid_or_none(status.get("track_id")),
            "title": mark(status["song"]),
            "artist": mark(status.get("artist")),
            "album": mark(status.get("album")),
            "genre": mark(status.get("genre")),
            "position": format_time(status.get("position") or 0),
            "length": format_time(status.get("length") or 0),
            "queue_index": current,
        }

    rows = playlist.get("tracks") or []
    offset = max(0, int(offset))
    limit = min(max(1, int(limit)), QUEUE_PAGE_MAX)
    tracks = []
    answer["queue"] = {"count": len(rows), "offset": offset, "tracks": tracks, "next_offset": None}
    for row in rows[offset:offset + limit]:
        entry = {
            "index": row.get("index"),
            "track_id": _uuid_or_none(row.get("track_id")),
            "artist": mark(row.get("artist")),
            "title": mark(row.get("title")),
            "album": mark(row.get("album")),
            "duration_seconds": row.get("duration_seconds"),
            "playing": row.get("index") == current,
        }
        tracks.append(entry)
        following = offset + len(tracks)
        answer["queue"]["next_offset"] = following if following < len(rows) else None
        if len(tracks) > 1 and not answer_fits(mark.dumps(answer)):
            tracks.pop()
            answer["queue"]["next_offset"] = following - 1     # no more digits than the one measured
            break
    return mark.dumps(answer)


_PH_LATERAL = """
    LEFT JOIN LATERAL (
        SELECT atr.length_ms, al.id AS album_id, al.title AS album,
               al.release_year, al.cover_url
        FROM album_tracks atr JOIN albums al ON al.id = atr.album_id
        WHERE atr.track_id = t.id
        ORDER BY (al.cover_url IS NOT NULL) DESC, al.id LIMIT 1) ph ON true"""


def valid_uuids(ids: list) -> list[str]:
    """Keep the well-formed UUIDs — an id the model invented must not reach a
    ::uuid cast and blow up the whole call."""
    out = []
    for i in ids:
        try:
            out.append(str(_uuid.UUID(str(i))))
        except (ValueError, AttributeError, TypeError):
            continue
    return out


def entity_kinds(q, ids: list[str]) -> dict:
    """Classify canonical UUIDs as 'track' or 'album'. v5 ids are namespaced per
    entity type, so an id belongs to exactly one of the two tables."""
    if not ids:
        return {}
    rows = q("""
        SELECT id::text AS id, 'track' AS kind FROM tracks
         WHERE id = ANY(CAST(%(ids)s AS uuid[]))
        UNION ALL
        SELECT id::text, 'album' FROM albums
         WHERE id = ANY(CAST(%(ids)s AS uuid[]))
    """, {"ids": list(ids)})
    return {r["id"]: r["kind"] for r in rows}


# Who wrote track `t`'s music, in the order its files name them (each
# artist once whatever the credit's source) — the track line's "Composer";
# "; " between names, as a name may hold a comma of its own.
_COMPOSERS = """(SELECT string_agg(c.name, '; ' ORDER BY c.position, c.name)
                  FROM (SELECT a.name, min(tc.position) AS position
                          FROM track_credits tc JOIN artists a ON a.id = tc.artist_id
                         WHERE tc.track_id = t.id AND tc.role = 'composer'
                         GROUP BY a.id, a.name) c)"""


def search_tracks(q, query: str = "", artist: str = "", album: str = "",
                  genre: str = "", limit: int = 20, corpus: str = "owned",
                  composer: str = "") -> list[dict]:
    """Metadata search over the catalog. The first term given IS the candidate
    source (query > artist > composer > album > genre); the rest narrow it.
    `artist` is who performs, `composer` who wrote the music (track_credits —
    one name, one meaning per parameter: CREDITS-1 Q9). corpus='owned'
    keeps only tracks with a file, 'all' includes the streamable ones."""
    hqp_id = active_hqp_endpoint(q)
    params: dict = {"limit": min(limit, 50), "pool": max(limit * 4, 40),
                    "owned_only": corpus != "all", "hqp_id": hqp_id}
    ctes: list[str] = []
    cand: list[str] = []
    filters: list[str] = []
    seed = ("query" if query else "artist" if artist else "composer" if composer
            else "album" if album else "genre")

    if query:
        typed = _typed(query, "t_")
        params |= typed.params
        ctes += [f"art AS MATERIALIZED ({_artist_match(typed)})", f"alb AS MATERIALIZED ({_album_match(typed)})",
                 f"trk AS MATERIALIZED ({_track_match(typed)})"]
        # Among equals the one whose own title is the likelier goes first
        cand += ["SELECT id AS track_id, s, mine, true AS titled FROM trk",
                 "SELECT ta.track_id, art.s, art.mine, false FROM art "
                 "JOIN track_artists ta ON ta.artist_id = art.id AND ta.role = 'primary'",
                 _ALB_TRACKS]
        halves = _halves_match(typed)
        if halves:
            ctes.append(f"hlv AS MATERIALIZED ({halves})")
            cand.append("SELECT id, s, mine, true FROM hlv")

    if artist:
        typed = _typed(artist, "a_")
        params |= typed.params
        if seed == "artist":
            ctes.append(f"art AS MATERIALIZED ({_artist_match(typed)})")
            cand.append("SELECT ta.track_id, art.s, art.mine, false AS titled FROM art "
                        "JOIN track_artists ta ON ta.artist_id = art.id AND ta.role = 'primary'")
        else:
            filters.append(f"""EXISTS (SELECT 1 FROM track_artists ta JOIN artists a ON a.id = ta.artist_id
                WHERE ta.track_id = best.track_id AND ta.role = 'primary'
                  AND {typed.name("a.name_latin", "a.name").retrieve})""")

    if composer:
        typed = _typed(composer, "c_")
        params |= typed.params
        if seed == "composer":
            ctes.append(f"cmp AS MATERIALIZED ({_artist_match(typed)})")
            cand.append("SELECT tc.track_id, cmp.s, cmp.mine, false AS titled FROM cmp "
                        "JOIN track_credits tc ON tc.artist_id = cmp.id AND tc.role = 'composer'")
        else:
            filters.append(f"""EXISTS (SELECT 1 FROM track_credits tc
                WHERE tc.track_id = best.track_id AND tc.role = 'composer'
                  AND tc.artist_id = ANY(ARRAY(SELECT id FROM ({_artist_match(typed)}) cm)))""")

    if album:
        typed = _typed(album, "b_")
        params |= typed.params
        if seed == "album":
            ctes.append(f"alb AS MATERIALIZED ({_album_match(typed)})")
            cand.append(_ALB_TRACKS)
        else:
            filters.append(f"""EXISTS (SELECT 1 FROM ({_ITS_ALBUMS}) its JOIN albums al ON al.id = its.album_id
                WHERE {typed.album("al").retrieve})""")

    if genre:
        params["genre_like"] = f"%{genre}%"
        if seed == "genre":
            ctes.append("""alb AS (SELECT ag.album_id AS id, 0.5::float AS s, false AS mine
                FROM album_genres ag JOIN genres g ON g.id = ag.genre_id
                WHERE g.name ILIKE %(genre_like)s LIMIT 200)""")
            cand.append(_ALB_TRACKS)
        else:
            filters.append(f"""EXISTS (SELECT 1 FROM ({_ITS_ALBUMS}) its
                JOIN album_genres ag ON ag.album_id = its.album_id JOIN genres g ON g.id = ag.genre_id
                WHERE g.name ILIKE %(genre_like)s)""")

    where_extra = "".join(f" AND {f}" for f in filters)
    sql = f"""
        WITH {', '.join(ctes)},
        cand AS ({' UNION ALL '.join(cand)}),
        best AS (
            SELECT cand.track_id, MAX(cand.s) AS score, bool_or(cand.mine) AS mine,
                   MAX(cand.s) FILTER (WHERE cand.titled) AS titled,
                   EXISTS (SELECT 1 FROM owned_files f
                           WHERE f.track_id = cand.track_id) AS is_owned
            FROM cand GROUP BY cand.track_id
        ),
        top AS (
            SELECT * FROM best
            WHERE (NOT %(owned_only)s OR is_owned){where_extra}
            ORDER BY (mine AND is_owned) DESC, score DESC, is_owned DESC, titled DESC NULLS LAST, track_id
            LIMIT %(pool)s
        )
        SELECT t.id::text AS track_id, t.title, top.is_owned,
               (SELECT a.name FROM track_artists ta JOIN artists a ON a.id = ta.artist_id
                WHERE ta.track_id = t.id AND ta.role = 'primary' LIMIT 1) AS artist,
               COALESCE(own.album, ph.album) AS album,
               COALESCE(own.duration_seconds, ph.length_ms / 1000.0) AS duration_seconds,
               own.is_lossless,
               (SELECT g.name FROM album_genres ag JOIN genres g ON g.id = ag.genre_id
                WHERE ag.album_id = COALESCE(own.album_id, ph.album_id)
                ORDER BY ag.count DESC NULLS LAST LIMIT 1) AS genre,
               {_COMPOSERS} AS composers
        FROM top
        JOIN tracks t ON t.id = top.track_id
        {_OWN_LATERAL}
        {_PH_LATERAL}
        ORDER BY (top.mine AND top.is_owned) DESC, top.score DESC, top.is_owned DESC, top.titled DESC NULLS LAST,
                 artist, album, t.title, t.id
        LIMIT %(limit)s
    """
    try:
        return q(sql, params)
    except psycopg2.errors.QueryCanceled as e:      # the MCP server's own connection
        raise SearchTooLong from e


def track_info(q, track_uuid: str):
    """Everything the assistant shows for one track: identity, album context,
    file facts when a file exists, and the analysis (which is keyed on the
    track, so a not-owned track carried in over P2P has it too)."""
    rows = q(f"""
        SELECT t.id::text AS track_id, t.title,
               (own.id IS NOT NULL) AS is_owned, own.location,
               CASE WHEN own.location = 'local' THEN own.id END AS media_file_id,
               own.track_number, own.disc_number,
               own.sample_rate, own.bit_depth, own.is_lossless,
               COALESCE(own.duration_seconds, ph.length_ms / 1000.0) AS duration_seconds,
               COALESCE(own.album, ph.album) AS album,
               COALESCE(own.release_year, ph.release_year) AS release_year,
               art.name AS artist, art.is_vocalist AS artist_is_vocalist,
               (SELECT g.name FROM album_genres ag JOIN genres g ON g.id = ag.genre_id
                WHERE ag.album_id = COALESCE(own.album_id, ph.album_id)
                ORDER BY ag.count DESC NULLS LAST LIMIT 1) AS genre,
               {_COMPOSERS} AS composers
        FROM tracks t
        {_OWN_LATERAL}
        {_PH_LATERAL}
        -- the name of the first primary artist; whether they sing, of all of
        -- them, as the vocalist filter joins every one: vocal when any is,
        -- instrumental when every one that is known is
        LEFT JOIN LATERAL (
            SELECT (array_agg(a.name ORDER BY a.name, a.id))[1] AS name,
                   CASE WHEN bool_or(a.is_vocalist = 'vocal') THEN 'vocal'
                        WHEN bool_or(a.is_vocalist = 'instrumental') THEN 'instrumental'
                   END AS is_vocalist
            FROM track_artists ta JOIN artists a ON a.id = ta.artist_id
            WHERE ta.track_id = t.id AND ta.role = 'primary') art ON true
        WHERE t.id = %(track_id)s::uuid
    """, {"track_id": track_uuid,
          "hqp_id": active_hqp_endpoint(q)})
    return rows[0] if rows else None


def track_features(q, track_uuid: str):
    """The track's analysis for display: the features and the instruments
    records, with the danceability and the vocal score derived from its
    segments (zero_shot.py) — any of the three may be missing. The score is
    no vocal/instrumental verdict: whether the artist sings is the artist's
    own `is_vocalist`, which track_info gives."""
    rows = q("""
        SELECT af.bpm, af.key, af.mode, af.energy_db, ti.instruments,
               z.danceability, z.vocal_score
        FROM tracks t
        LEFT JOIN audio_features af ON af.track_id = t.id
        LEFT JOIN track_instruments ti ON ti.track_id = t.id
        LEFT JOIN track_zero_shot z ON z.track_id = t.id
        WHERE t.id = %(track_id)s::uuid
          AND (af.id IS NOT NULL OR ti.id IS NOT NULL OR z.track_id IS NOT NULL)
    """, {"track_id": track_uuid})
    return rows[0] if rows else None


def track_lyrics(q, track_uuid: str):
    rows = q("""
        SELECT t.title, a.name AS artist, tl.source, tl.plain_lyrics, tl.instrumental
        FROM tracks t
        JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
        JOIN artists a ON a.id = ta.artist_id
        LEFT JOIN track_lyrics tl ON tl.track_id = t.id
        WHERE t.id = %(track_id)s::uuid
        LIMIT 1
    """, {"track_id": track_uuid})
    return rows[0] if rows else None


def format_track(row: dict) -> str:
    """One track as the model reads it — always with the canonical ID, and with
    the not-owned rows marked so a reply can say how they will play."""
    parts = [p for p in (row.get("artist"), row.get("title")) if p]
    line = " - ".join(parts) if parts else "Track"

    extras = []
    if row.get("album"):
        extras.append(f"Album: {row['album']}")
    if row.get("composers"):
        extras.append(f"Composer: {row['composers']}")
    if row.get("genre"):
        extras.append(f"Genre: {row['genre']}")
    if row.get("duration_seconds"):
        extras.append(f"Duration: {format_time(float(row['duration_seconds']))}")
    if row.get("is_lossless") is not None:
        extras.append(f"Quality: {'Lossless' if row['is_lossless'] else 'Lossy'}")
    if row.get("similarity") is not None:
        extras.append(f"Similarity: {float(row['similarity']):.2%}")
    if row.get("is_owned") is False:
        extras.append("NOT in library (streams)")
    if row.get("track_id"):
        extras.append(f"ID: {row['track_id']}")

    return line + ("\n  " + " | ".join(extras) if extras else "")


def search_note(data: dict) -> str:
    """Why a model-backed search (sound, lyrics' meaning, biographies)
    answered what it did, for the agent to pass on — the engine's own state,
    which a bare "(0 results)" hid: '' when there is nothing to say."""
    if data.get("coming"):
        return ("This search needs AI models, and they are still being installed on this node: "
                "nothing can be matched by sound, by the meaning of lyrics or by biography here "
                "until they are in, which needs nothing from the person. Search by names, genres, "
                "instruments or tags meanwhile, and say why.")
    if data.get("unavailable"):
        return ("This search needs AI models, and none runs on this node (they are switched "
                "off or not installed): nothing can be matched by sound, by the meaning of "
                "lyrics or by biography here. Search by names, genres, instruments or tags "
                "instead, and say why.")
    if data.get("failed"):
        return "The AI model this search needs could not be loaded on this node now."
    if data.get("warming"):
        return ("The AI model this search needs was still loading: its results are not in "
                "this answer.")
    if data.get("limited"):
        return ("Limited on this node: a non-English sound query matches genre descriptions "
                "only. An English query searches the sound itself.")
    return ""


def with_note(text: str, note: str) -> str:
    return f"{text}\n\n{note}" if note else text


def format_track_list(rows: list[dict], header: str = "") -> str:
    if not rows:
        return (header + "\nNo tracks found.") if header else "No tracks found."
    lines = [header] if header else []
    lines += [f"{i}. {format_track(r)}" for i, r in enumerate(rows, 1)]
    return "\n".join(lines)


def format_artist_list(rows: list[dict], header: str) -> str:
    lines = [header]
    for r in rows:
        tags = [t for t in (r.get("gender"), r.get("is_vocalist")) if t and t != "unknown"]
        if r.get("is_owned") is False:
            tags.append("not in library")
        tag_str = f" [{'/'.join(tags)}]" if tags else ""
        sim = f"{r['similarity']:.2f}" if r.get("similarity") is not None else " —  "
        lines.append(f"  {sim} | {r['artist']}{tag_str} | ID: {r['artist_id']}")
    return "\n".join(lines) if rows else header.split(" (")[0] + " — nothing found"


def format_album_list(rows: list[dict], header: str) -> str:
    lines = [header]
    for r in rows:
        year = f" ({r['year']})" if r.get("year") else ""
        owned = "" if r.get("is_owned") is not False else " [NOT in library — streams]"
        sim = f"{r['similarity']:.2f}" if r.get("similarity") is not None else " —  "
        lines.append(f"  {sim} | {r.get('artist') or '?'} — {r['album']}{year}{owned}"
                     f" | ID: {r['album_id']}")
    return "\n".join(lines) if rows else header.split(" (")[0] + " — nothing found"


def format_genre_list(rows: list[dict], header: str) -> str:
    lines = [header]
    for r in rows:
        sim = f"{r['similarity']:.2f}" if r.get("similarity") is not None else " —  "
        lines.append(f"  {sim} | {r['genre']} ({r.get('album_count', 0)} albums)")
    return "\n".join(lines) if rows else header.split(" (")[0] + " — nothing found"


def format_track_info(row: dict, features: dict | None) -> str:
    """The get_track_info answer."""
    lines = [f"{row['artist']} - {row['title']}", f"Album: {row['album']}"]
    if row.get("composers"):
        lines.append(f"Composer: {row['composers']}")
    sings = {"vocal": "yes", "instrumental": "no"}.get(row.get("artist_is_vocalist"))
    if sings:
        lines.append(f"Artist sings: {sings} (from the artist's bio)")
    if row.get("release_year"):
        lines.append(f"Year: {row['release_year']}")
    if row.get("genre"):
        lines.append(f"Genre: {row['genre']}")
    if row.get("track_number"):
        disc = (f" (Disc {row['disc_number']})"
                if row.get("disc_number") and row["disc_number"] > 1 else "")
        lines.append(f"Track: #{row['track_number']}{disc}")
    if row.get("duration_seconds"):
        lines.append(f"Duration: {format_time(float(row['duration_seconds']))}")
    if row.get("is_owned"):
        lines.append(f"Quality: {'Lossless' if row.get('is_lossless') else 'Lossy'}")
        if row.get("sample_rate"):
            lines.append(f"Sample rate: {row['sample_rate']} Hz / {row.get('bit_depth', '?')}-bit")
    else:
        lines.append("NOT in the library — plays by streaming through the configured providers")
    lines.append(f"ID: {row['track_id']}")

    if features:
        lines += ["", "Audio Features:"]
        if features.get("bpm"):
            lines.append(f"  BPM: {float(features['bpm']):.1f}")
        if features.get("key"):
            lines.append(f"  Key: {features['key']} {features.get('mode', '')}")
        if features.get("energy_db") is not None:
            lines.append(f"  Energy: {float(features['energy_db']):.1f} dB")
        if features.get("danceability") is not None:
            lines.append(f"  Danceability: {float(features['danceability']):.2f}")
        if features.get("vocal_score") is not None:
            lines.append(f"  Vocal score: {float(features['vocal_score']):.2f} "
                         "(zero-shot, no vocal/instrumental verdict)")
        if features.get("instruments"):
            # storage is the raw top-20 score distribution — show only labels
            # above their read thresholds
            top = sorted(present_instruments(features["instruments"]).items(),
                         key=lambda x: -x[1])[:5]
            if top:
                lines.append("  Instruments: "
                             + ", ".join(f"{k} ({v:.2f})" for k, v in top))
    return "\n".join(lines)


def queue_outcome(r: dict, verb: str) -> str:
    """What a play / queue route of entities did, in a line for the
    assistant: the library's tracks, the streamed ones — each in its place
    from the tap — and what had nothing playable, had its one full listen
    (`heard`) or does not stream here."""
    parts = []
    if r.get("queued"):
        parts.append(f"{r['queued']} track(s) from the library")
    if r.get("streaming"):
        parts.append(f"{r['streaming']} streamed, each in its place")
    missing = len(r.get("not_found") or [])
    left = r.get("not_streamable") or []
    heard = sum(1 for t in left if t.get("reason") == "heard")
    unstreamable = len(left) - heard
    tail = "".join([f" ({missing} had nothing playable)" if missing else "",
                    f" ({heard} had their one full listen and do not stream again)" if heard else "",
                    f" ({unstreamable} do not stream here)" if unstreamable else ""])
    return f"{verb}: " + (", ".join(parts) or "nothing") + tail


def queued_not_playing(detail) -> str | None:
    """A play route's refusal whose new queue was made all the same — its
    output did not answer (503 `output_down`, `queued`: routers/player.py
    _output_error): the assistant's whole answer, the gate's words after
    it; None for any other refusal. Both tool surfaces say it so."""
    if isinstance(detail, dict) and detail.get("reason") == "output_down" and detail.get("queued"):
        return f"Queued, not playing: {detail.get('message')}"
    return None


def _typed(q: str, key: str) -> TypedAlbum:
    """`q` as Discovery reads it, its clauses' parameters beginning with
    `key`. The transliterator is imported lazily: the MCP surface can run in
    an environment without anyascii, where an ASCII query still matches and
    one in another script is looked for in its own (artists.name)."""
    q = q.strip()[:255]
    try:
        from transliterate import latinize
        ql = latinize(q)
    except ImportError:
        ql = " ".join(re.findall("[a-z0-9]+", q.lower().replace("'", "")))
    return TypedAlbum(q, (ql or "")[:255] or None, key, "psycopg")
