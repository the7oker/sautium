"""What a page may ask of the host agent, and the agent's answers
(backend/host_channel.py says the channel's form and its threats).

- POST /api/host/{verb} — any signed-in device: leaves the request. The
  confirm before an update is the page's (PI-NODE-2B); a node an attacker
  controls skips it, which is why every verb's cost is bounded (PI-NODE-1
  F2): a check or diagnostics minutes and megabytes, an update at most once
  a day and only to a verified release — its image pulled by the digest
  the release names, or built where none is named or served (Python
  compiled once per pin, most of an hour on a small board); a machine that
  cannot build is refused at the cost of the check, and one whose pull no
  registry served is asked again no sooner than ten minutes later.
- POST /api/host/answer — the agent alone: the middleware admits the
  channel's key on this path and nowhere else, and this route takes no other
  signer. The answer is kept per verb, the page woken (a Library wake's
  pattern) and whoever waits on this process woken (host_channel.answered:
  the support worker); an update that failed or was taken back is recorded
  for support as `update.failed`, the launcher's kind. Every answer says the
  checkout the agent runs from (`root`, B-303); one that says another is
  told to the pages (the Library's word `console`, with what the node is:
  console_place, B-318).
  The same path takes an update's STAGE as the agent enters it, while the
  node still runs (UPDATE-STAGES-1, B-412): kept on the update's row, the
  pages woken; it is no answer. An update's answer carries what the update
  measured here (the database's copy, the rest of the node's time away),
  kept for the next one's expected length (update_plan); the notices say an
  update under way (update_running) with it.
- GET /api/host — whether this node has an agent, and every verb's last
  request and answer; with a release offered, the update's expected length
  on this node (update_plan), which the question before it says.
- GET /api/host/diagnostics/report — the last report as text for the page,
  and when it was made.
- POST /api/host/reboot, /api/host/poweroff, /api/host/stop — the machine
  restarted or turned off, or Sautium alone stopped with the machine left on
  for a person to power by hand (PI-POWER-1, B-361): refused while a backup
  is made or an update runs, or where the agent's last power read says the
  machine does not let it (Stop Sautium asks only the lingering that starts
  the node at the machine's next start); else the backups' making lock is held from then on (no
  backup starts to be cut), the request left and the act said as a report
  (`change.machine`). The agent's `done` answer stops what sounds where
  its stop is kept before it is taken; the agent then stops the node
  within each container's grace and asks logind for the act (Stop Sautium:
  nothing more); its refusal
  lets the lock go. GET /api/host carries `machine` (machine_state).
- HQPlayer on this machine (HQP-SERVICE-1): POST /api/host/hqplayer (a look),
  /hqplayer-start, /hqplayer-stop, /hqplayer-restart — the one unit the host
  recorded, never one a request names — and POST /api/host/hqplayer-set
  with the settings (one `hqplayer-set.<key>.<value>[.<key>.<value>…]` name
  a batch, the agent's allowlist the bound); POST /api/host/hqplayer-start-settings
  — what HQPlayer plays with, read off it, as its start settings; GET /api/host/hqplayer — the HQPlayer screen's
  block (hqp_here.summary), `?look=1` asking HQPlayer itself once. Every
  answer of theirs carries what the host sees, and wakes the screen by
  name (the Library's word `hqplayer_here`).
"""

import asyncio
import logging
import math
import secrets
import threading
from datetime import datetime, timezone
from typing import Dict, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

import host_channel
from db_pool import db_execute, db_query
from desktop.console_command import AGENT, BY_HAND, LAUNCHER, LAUNCHER_COPY, LINUX, Place, console_command
from routers.auth import act_as_signer

logger = logging.getLogger(__name__)

# This run of the node, to a page that drew the node's state before it
_RUN = secrets.token_hex(8)
# When this run began: a machine's act asked or answered before it is
# history — the machine went down and came back since (machine_state)
_STARTED = datetime.now(timezone.utc)

router = APIRouter(prefix="/api/host", tags=["host"])


class UpdateTimes(BaseModel):
    """What the agent's last update measured on this machine
    (scripts/host_agent.UPDATE_TIMES)."""
    copied_bytes: Optional[int] = Field(None, ge=0, lt=1 << 50)
    copy_seconds: Optional[float] = Field(None, ge=0, le=7 * 86400)
    restart_seconds: Optional[float] = Field(None, ge=0, le=7 * 86400)


class Answer(BaseModel):
    verb: str
    # None in an update's stage, which is no answer (scripts/host_agent.tell_stage)
    outcome: Optional[str] = None
    stage: Optional[str] = None
    # A stage's bytes: a download's size at most
    size: Optional[int] = Field(None, gt=0, lt=1 << 50)
    times: Optional[UpdateTimes] = None
    detail: str = Field("", max_length=host_channel.DETAIL_MAX)
    release: Optional[str] = Field(None, max_length=host_channel.RELEASE_MAX)
    report: Optional[str] = Field(None, max_length=host_channel.REPORT_MAX)
    # An earlier run's answer the node missed, said again (scripts/host_agent.py)
    replayed: bool = False
    # The checkout the agent runs from (B-303): absolute, one line
    root: Optional[str] = Field(None, max_length=4096, pattern=r"^/[^\x00-\x1f\x7f-\x9f" "\u2028\u2029" r"]*$")


@router.get("")
def host_state() -> dict:
    rows = db_query("SELECT verb::text, asked_at, outcome::text, detail, release, report IS NOT NULL AS has_report, "
                    "answered_at FROM host_requests ORDER BY verb")
    offered = offered_release()
    return {"available": host_channel.available(),
            # Which run of the node answers: another after a restart or an
            # update, and what a page drew of the node before is then old
            "run": _RUN,
            "requests": {row.pop("verb"): row for row in rows},
            # The release a check offered while this node still runs an older one
            "offered": offered and offered["release"],
            # How long the update offered keeps the node away: its question says it
            "update_plan": update_plan() if offered else None,
            "machine": machine_state()}


def host_folder() -> Optional[str]:
    """The checkout the host agent said with its newest answer: the folder
    the page's words say a console command in (desktop/console_command.py,
    B-303). None with no agent, or before an answer of one that says it."""
    if not host_channel.available():
        return None
    row = db_query("SELECT root FROM host_requests WHERE root IS NOT NULL AND answered_at IS NOT NULL "
                   "ORDER BY answered_at DESC LIMIT 1")
    return row[0]["root"] if row else None


def console_place() -> Place:
    """What this node is, as its console steps are said
    (desktop/console_command.py, B-318), from what it knows of itself: no
    container — a launcher's node, a packaged copy where its tree carries
    the build stamp (updater.installed_build: no code update has reached
    origin's releases from it yet); a container — the host agent's node with the folder
    it said, else the Linux file's node (the host's network, which only
    that file gives) or one set up by hand elsewhere. Told to a paired page
    as the Library's word `console`, never before pairing."""
    from claude_code_runner import IN_DOCKER
    if not IN_DOCKER:
        from desktop import updater
        return Place(LAUNCHER_COPY if updater.installed_build() else LAUNCHER)
    if host_channel.available():
        return Place(AGENT, host_folder())
    from config import settings
    return Place(LINUX if settings.sautium_host_network else BY_HAND)


def offered_release() -> Optional[dict]:
    """The release the agent's last check offered, while this node still
    runs an older one: {release, since}. None once the tree states that
    version (an update that moved the node leaves the check's row as it
    was until the next check)."""
    if not host_channel.available():
        return None
    row = db_query("SELECT release, answered_at FROM host_requests "
                   "WHERE verb = 'check' AND outcome = 'offered' AND release IS NOT NULL")
    if not row:
        return None
    from desktop import release_verify, updater
    offered = release_verify.parse_version(row[0]["release"])
    if offered is None or offered <= updater.installer_version():
        return None
    # The offer's onset is the first answer that offered this release: the
    # daily check that offers it again is no news (its toast lasts)
    first = db_query("SELECT value FROM user_settings WHERE key = 'update.offered_since'")
    since = (first[0]["value"]["since"] if first and first[0]["value"].get("release") == row[0]["release"]
             else row[0]["answered_at"].isoformat())
    return {"release": row[0]["release"], "since": since}


def update_report() -> Optional[dict]:
    """How the last update asked from here ended, where it moved the node
    or was taken back: a report for the notices (said once, then dropped) —
    the page that asked lost its stream when the node stopped."""
    row = db_query("SELECT outcome::text, release, answered_at FROM host_requests "
                   "WHERE verb = 'update' AND outcome IN ('updated', 'undone') "
                   "AND answered_at IS NOT NULL")
    if not row:
        return None
    return {"outcome": row[0]["outcome"], "release": row[0]["release"],
            "since": row[0]["answered_at"].isoformat()}


# The database's copy before this machine has measured one: a rate a slow
# disk keeps (an SD card's), so a first estimate errs long, never short. The
# master's Pi 5 copied ~32 GB in 3 min 05 s (UPDATE-TIMES-1, 2026-12-12)
COPY_BYTES_PER_S = 50_000_000
# The node's stop and start around the copy before one was measured: the
# master's 0.3.9 took about 70 s of each with a 59 s delta
RESTART_S = 150


def update_plan() -> dict:
    """The expected length of the node's time away in an update on this
    machine: `copy_s`, this database's size at the rate the agent's last copy
    here measured (COPY_BYTES_PER_S before one), `restart_s`, its stop and
    start as the last update measured them (RESTART_S before one) — a
    release's own delta can make its start longer, which no estimate knows.
    `database_bytes`, `measured`: whether a copy here gave the rate."""
    return db_query("""
        SELECT pg_database_size(current_database()) AS database_bytes,
               ceil(pg_database_size(current_database()) / coalesce(
                   nullif(h.copied_bytes / nullif(h.copy_seconds, 0), 0), %(rate)s))::bigint AS copy_s,
               ceil(coalesce(h.restart_seconds, %(restart)s))::int AS restart_s,
               coalesce(h.copied_bytes / nullif(h.copy_seconds, 0) > 0, false) AS measured
          FROM (SELECT 1) AS one LEFT JOIN host_requests h ON h.verb = 'update'""",
                    {"rate": COPY_BYTES_PER_S, "restart": RESTART_S})[0]


def update_running() -> Optional[dict]:
    """The update under way, as the notices say it (`update.running`,
    B-412): asked in this run and not yet answered, from the first stage
    the agent told (an agent that tells none — one older than the stages —
    leaves the words the page always had), with the last one —
    or, in the run the update's own start began, `finishing` until the
    agent's answer: the stop it told came before this run. An update asked
    before this run with no stop told is none this node knows to be under
    way. `since`: the ask, the condition's onset; every `_s` is seconds at
    this moment, which a page counts on from by its own clock."""
    if not host_channel.available():
        return None
    row = db_query("""
        SELECT asked_at, CASE WHEN stage_at < %(started)s THEN 'finishing' ELSE stage::text END AS stage,
               stage_bytes, floor(extract(epoch FROM now() - asked_at))::int AS since_s,
               floor(extract(epoch FROM now() - stage_at))::int AS stage_s
          FROM host_requests
         WHERE verb = 'update' AND stage IS NOT NULL
           AND asked_at IS NOT NULL AND (answered_at IS NULL OR answered_at < asked_at)
           AND (asked_at >= %(started)s OR stage = 'stop')""", {"started": _STARTED})
    if not row:
        return None
    row = row[0]
    from routers.settings import _software
    return {"since": row["asked_at"].isoformat(), "release": (offered_release() or {}).get("release"),
            "running": _software()["version"], "stage": row["stage"], "stage_s": row["stage_s"],
            "size": row["stage_bytes"], "since_s": row["since_s"], "plan": update_plan()}


# The node asks for a check itself when nobody looks: at its start and once
# a day (the agent's own floor is hourly). No timer of the host's.
CHECK_EVERY_S = 24 * 3600


def check_if_due() -> bool:
    """Ask the agent for a check unless one was asked within a day: called
    at the node's start and by the background pass it already runs."""
    if not host_channel.available():
        return False
    import serving
    if not serving.WEB_LISTENING.is_set():
        # Its answer would come before the server takes it, and be lost: the
        # start asks once it listens (main._ask_the_host)
        return False
    row = db_query("SELECT 1 FROM host_requests WHERE verb = 'check' "
                   "AND asked_at > now() - make_interval(secs => %s)", (CHECK_EVERY_S,))
    if row:
        return False
    try:
        leave_request("check")
    except (host_channel.NoChannel, OSError) as e:
        # The request's own name unusable (a folder there, a link, a
        # read-only mount): this check is not asked, and neither the node's
        # start nor the background pass that calls this is the worse for it
        logger.warning("the daily check for updates was not asked: %s", e)
        return False
    return True


@router.get("/diagnostics/report")
def diagnostics_report() -> dict:
    row = db_query("SELECT report, answered_at FROM host_requests WHERE verb = 'diagnostics'")
    if not row or row[0]["report"] is None:
        raise HTTPException(status_code=404, detail="no diagnostics from the host yet")
    page = host_channel.report_page(row[0]["report"])
    # A floor's answer moves answered_at and keeps the report: its age is its own
    return {"report": page["report"], "answered_at": page["made_at"] or row[0]["answered_at"]}


# The supply's read asked at this start (MORE-BUILD-1): its answer is this
# start's, and a kept answer of an earlier start is never said as this one's
def ask_power() -> bool:
    """Ask the agent to read the power supply, once a start (the read has no
    floor: three small files); its answer lands in hardware_profile's supply
    state (answer below). False where no agent is."""
    if not host_channel.available():
        return False
    try:
        leave_request("power")
    except (host_channel.NoChannel, OSError) as e:
        logger.warning("the power supply's read was not asked: %s", e)
        return False
    return True


def leave_request(verb: str) -> None:
    """The request left for the agent and on record, the page woken — a
    page's ask and the support worker's (backend/diag_node.py)."""
    at = datetime.now(timezone.utc)
    host_channel.ask(verb)
    _asked(verb, at)


def _asked(verb: str, at: datetime) -> None:
    """On record as asked `at`, the moment before the request was left: an
    answer that came before this write is newer than its question still."""
    # A new ask: the stages an update before it told are no longer its —
    # but one asked again while it waits (another page's press) is the same
    # update, its stage kept
    kept = "CASE WHEN host_requests.answered_at >= host_requests.asked_at THEN NULL ELSE host_requests.{0} END"
    db_execute("INSERT INTO host_requests (verb, asked_at) VALUES (%s, %s) "
               "ON CONFLICT (verb) DO UPDATE SET asked_at = EXCLUDED.asked_at, "
               + ", ".join(f"{c} = {kept.format(c)}" for c in ("stage", "stage_at", "stage_bytes")), (verb, at))
    from routers.settings import _tell_library_streams, notify_library_subscribers
    notify_library_subscribers()
    _tell_library_streams("host")
    if verb == "update":
        # The update under way, on every page (update.running)
        db_execute("NOTIFY sautium_notices")
    if verb in host_channel.HQP_VERBS:
        _tell_library_streams("hqplayer_here")


@router.post("/answer")
async def answer(body: Answer, request: Request) -> dict:
    if getattr(request.state, "signer", None) != "host-agent":
        raise HTTPException(status_code=403, detail="the host agent's own")
    await asyncio.to_thread(_answer_taken, body, asyncio.get_running_loop())
    return {"ok": True}


def _answer_taken(body: Answer, loop: asyncio.AbstractEventLoop) -> None:
    """The agent's word written, and said to who waits for it (on `loop`,
    host_channel.expect) and to the pages."""
    if body.stage is not None:
        if body.verb != "update" or body.outcome is not None or body.stage not in host_channel.UPDATE_STAGES:
            raise HTTPException(status_code=422, detail=f"no stage {body.stage!r} for {body.verb!r}")
        _stage_told(body.stage, body.size)
        return
    if body.outcome not in host_channel.OUTCOMES.get(body.verb, ()):
        raise HTTPException(status_code=422, detail=f"no outcome {body.outcome!r} for {body.verb!r}")
    folder_before = host_folder()
    times = body.times.model_dump() if body.times and body.verb == "update" else {}
    db_execute(
        "INSERT INTO host_requests (verb, outcome, detail, release, report, answered_at, root, "
        "copied_bytes, copy_seconds, restart_seconds) "
        "VALUES (%(verb)s, %(outcome)s, %(detail)s, %(release)s, %(report)s, now(), %(root)s, "
        "%(copied_bytes)s, %(copy_seconds)s, %(restart_seconds)s) "
        "ON CONFLICT (verb) DO UPDATE SET outcome = EXCLUDED.outcome, detail = EXCLUDED.detail, "
        "release = EXCLUDED.release, answered_at = EXCLUDED.answered_at, root = EXCLUDED.root, "
        # What an update measured here, kept until one measures it again
        "copied_bytes = coalesce(EXCLUDED.copied_bytes, host_requests.copied_bytes), "
        "copy_seconds = coalesce(EXCLUDED.copy_seconds, host_requests.copy_seconds), "
        "restart_seconds = coalesce(EXCLUDED.restart_seconds, host_requests.restart_seconds), "
        # An answer the agent sends again after the node missed it carries no
        # report: the one kept stays
        "report = CASE WHEN EXCLUDED.verb = 'diagnostics' AND EXCLUDED.outcome = 'done' "
        "AND EXCLUDED.report IS NOT NULL THEN EXCLUDED.report "
        # What the host sees of HQPlayer, said by every answer of its verbs
        "WHEN EXCLUDED.verb::text LIKE 'hqplayer%%' AND EXCLUDED.report IS NOT NULL THEN EXCLUDED.report "
        # The supply's read, as the agent found it
        "WHEN EXCLUDED.verb = 'power' AND EXCLUDED.outcome = 'done' "
        "AND EXCLUDED.report IS NOT NULL THEN EXCLUDED.report "
        "ELSE host_requests.report END",
        {**body.model_dump(include={"verb", "outcome", "detail", "release", "report", "root"}),
         "copied_bytes": None, "copy_seconds": None, "restart_seconds": None, **times})
    if body.verb == "check" and body.outcome in ("current", "rewrite", "refused"):
        # An offer that stopped (a check that did not run, or ran within the
        # hour, says nothing of it): one made again later is a new onset
        db_execute("DELETE FROM user_settings WHERE key = 'update.offered_since'")
    elif body.verb == "check" and body.outcome == "offered" and body.release:
        db_execute("""
            INSERT INTO user_settings (key, value)
            VALUES ('update.offered_since', jsonb_build_object('release', %(r)s::text,
                                                               'since', to_jsonb(now())))
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP
                WHERE user_settings.value ->> 'release' IS DISTINCT FROM %(r)s::text""",
                   {"r": body.release})
    logger.info("the host agent answered %s: %s", body.verb, body.outcome)
    if body.verb == "update" and body.outcome in ("failed", "undone"):
        from db_pool import get_conn
        from desktop.p2p import diag_events
        with get_conn() as conn:
            diag_events.record(conn, "update.failed", {
                "step": "host agent", "outcome": body.outcome, "error": body.detail[:500]})
    if body.verb in host_channel.MACHINE_ACTS and not body.replayed:
        if body.outcome == "done":
            # The agent stops the backend once this answer is taken: what
            # sounds is stopped first, its stop settled (machine_stop)
            machine_stop()
        else:
            _let_the_making_go()
    if body.verb == "power" and body.outcome == "done" and body.report is not None:
        # The supply as this start read it: a weak one narrows the
        # background's share from its next model pass (B-302 (a))
        import hardware_profile
        view = host_channel.read_power(body.report)
        if view is not None:
            hardware_profile.note_supply_read(view["max_current_ma"], usb_high=view["usb_high"],
                                              read_at=datetime.now(timezone.utc))
    from routers.settings import _tell_library_streams, notify_library_subscribers, tell_console
    notify_library_subscribers()
    # This machine reads the host's side at this word, not at every wake (a
    # scan's progress wakes several times a second)
    _tell_library_streams("host")
    if body.root is not None and body.root != folder_before:
        tell_console(Place(AGENT, body.root))
    if body.verb in host_channel.HQP_VERBS:
        import hqp_here
        view = host_channel.read_hqplayer(body.report)
        if view is not None and view.get("answering") is True:
            # HQPlayer answered the host's agent after its start: the breaker
            # the node's refused dials opened meanwhile closes, or the screen's
            # next look reads it stopped for six seconds more
            hqp_here.answered_on_the_host()
        _tell_library_streams("hqplayer_here")
    if body.verb in ("hqplayer-restart", "hqplayer-set") and not body.replayed:

        def put_back() -> None:
            try:
                hqp_here.after_restart(body.outcome, view)
            except Exception:
                logger.exception("HQPlayer's DSP was not put back after its restart")
        threading.Thread(target=put_back, name="hqplayer-put-back", daemon=True).start()
    if not body.replayed:
        loop.call_soon_threadsafe(host_channel.answered, body.verb, body.outcome)
    if body.verb in ("check", "update") or body.verb in host_channel.HQP_VERBS:
        # A release offered, or no longer; an update's end: the notices
        # update.available and update.result. An HQPlayer verb's answer
        # carries the host's view: whether HQPlayer's unit runs, which the
        # DAC's notice stands by, and whether the node can restart it, which
        # it says (hqplayer.dac_gone)
        db_execute("NOTIFY sautium_notices")


def _stage_told(stage: str, size: Optional[int]) -> None:
    """An update's stage, kept on its row as the agent told it; every page
    hears it (update.running), This machine reads it at `host`."""
    db_execute("UPDATE host_requests SET stage = %s, stage_at = now(), stage_bytes = %s WHERE verb = 'update'",
               (stage, size if stage == "download" else None))
    logger.info("the host agent's update: %s", stage)
    from routers.settings import _tell_library_streams
    _tell_library_streams("host")
    db_execute("NOTIFY sautium_notices")


@router.get("/hqplayer")
async def hqplayer_here(look: bool = False) -> dict:
    import hqp_here
    return await asyncio.to_thread(hqp_here.summary, look)


class HqpSettings(BaseModel):
    settings: Dict[str, str] = Field(..., min_length=1, max_length=len(host_channel.HQP_SETTINGS))


@router.post("/hqplayer-set")
def hqplayer_set(body: HqpSettings) -> dict:
    import hqp_here
    try:
        name = host_channel.settings_name(body.settings)
        hqp_here.remember_dsp()
        at = datetime.now(timezone.utc)
        host_channel.ask_settings(name)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except host_channel.NoChannel as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    _asked("hqplayer-set", at)
    return {"asked": "hqplayer-set"}


@router.post("/hqplayer-start-settings")
def hqplayer_start_settings() -> dict:
    """B-305 item 1: what HQPlayer plays with now made its start settings — read off HQPlayer's own lists here
    (hqp_here.start_settings), written by hqplayer-set's file road (HQPlayer restarted to take them)."""
    import hqp_here
    try:
        settings = hqp_here.start_settings()
        name = host_channel.settings_name(settings, start=True)
        hqp_here.remember_dsp()
        at = datetime.now(timezone.utc)
        host_channel.ask_settings(name)
    except (hqp_here.NotRead, host_channel.NoChannel) as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        # a value of HQPlayer's own lists outside the form the agent takes: said, never written
        raise HTTPException(status_code=409, detail=f"HQPlayer's selection cannot be its start settings: {e}") from e
    _asked("hqplayer-set", at)
    return {"asked": "hqplayer-set", "settings": settings}


# -- the machine restarted or turned off (PI-POWER-1, B-361) ---------------------

# How long the agent's `done` waits for what sounds to say it stopped: an
# output that answers says so in well under a second; one gone out of reach
# never does, and the act goes on with the stop last heard. Under the
# agent's 10 s for the answer's read (host_agent.answer)
MACHINE_STOP_WAIT = 8.0


def machine_state() -> Optional[dict]:
    """Restart, Turn off and Stop Sautium as This machine draws them, from
    the agent's last power read (asked at every start, and by the page's
    Check again): `acts` — whether each would go; `missing` — why not:
    `linger` (the node would not come back after the machine's start: none
    goes), else for Restart and Turn off alone — the one rule ./sautium
    power prints grants both, and Stop Sautium needs no right of logind's —
    `right` (logind does not let this user), `held` (another user's program
    holds the shutdown, `held` naming it); `going` — an act asked in this run and not refused,
    `asked` until the agent answers, `stopping` once it took it; `said` — the
    agent's refusal or failure, answered in this run; `busy` — what else
    keeps the three from going now: an update asked in this run and not yet
    answered (`update`), else a backup being made by any maker (`backup`,
    the making's lock held by another session; its taking and letting go
    are said on backup.MAKING_CHANNEL, the pages' word `backup`);
    `floor_left` — the seconds until Restart and Turn off may go (the
    agent's floor after the machine's start). Every `since_s` (of `going`:
    since the ask, or since the agent took it; of `busy`: since the update's
    ask, or since the maker's session began) and `floor_left` are seconds at
    this answer's moment: the page counts from them by its own clock,
    whatever its time of day. None where the node has no agent; `acts` all
    False until a read that carries the machine comes."""
    if not host_channel.available():
        return None
    rows = {row["verb"]: row for row in db_query(
        "SELECT verb::text, asked_at, outcome::text, detail, answered_at, report, "
        "floor(extract(epoch FROM now() - asked_at))::int AS since_asked, "
        "floor(extract(epoch FROM now() - answered_at))::int AS since_answered FROM host_requests "
        "WHERE verb IN ('power', 'update', 'stop', 'reboot', 'poweroff')")}
    read = host_channel.read_power((rows.get("power") or {}).get("report"))
    machine = (read or {}).get("machine")
    held = machine["held"] if machine else []
    acts = {"stop": bool(machine and machine["linger"]),
            **{verb: bool(machine and machine[verb] == "yes" and machine["linger"])
               for verb in host_channel.POWER_VERBS}}
    missing = None
    if machine and not all(acts.values()):
        missing = ("linger" if not machine["linger"] else "held" if held else "right")
    going = said = None
    latest = max((rows[v] for v in host_channel.MACHINE_ACTS if v in rows and rows[v]["asked_at"]),
                 key=lambda row: row["asked_at"], default=None)
    if latest is not None:
        answered = latest["answered_at"] is not None and latest["answered_at"] >= latest["asked_at"]
        if not answered and latest["asked_at"] >= _STARTED:
            going = {"act": latest["verb"], "stage": "asked", "since_s": latest["since_asked"]}
        elif answered and latest["answered_at"] >= _STARTED:
            if latest["outcome"] == "done":
                going = {"act": latest["verb"], "stage": "stopping", "since_s": latest["since_answered"]}
            else:
                said = {"act": latest["verb"], "outcome": latest["outcome"], "detail": latest["detail"]}
    update = rows.get("update")
    busy = None
    # An update the console ran was never asked here: its row has an answer and no ask
    if update and update["asked_at"] is not None and update["asked_at"] >= _STARTED and (
            update["answered_at"] is None or update["answered_at"] < update["asked_at"]):
        busy = {"why": "update", "since_s": update["since_asked"]}
    else:
        from backup import MAKING_LOCK_KEY
        making = db_query(_MAKER_SQL, {"making": MAKING_LOCK_KEY, "own": _MAKING_HOLD_NAME})
        if making:
            busy = {"why": "backup", "since_s": making[0]["since_s"]}
    up = float(host_channel.UPTIME.read_text().split()[0])
    return {"read": machine is not None, "acts": acts, "missing": missing, "held": held,
            "going": going, "said": said, "busy": busy,
            "floor_left": max(0, math.ceil(host_channel.POWER_FLOOR - up))}


# A backup's maker holding the making's lock — never the act's own hold,
# known by its session's name — and how long its session has been: the
# time its maker began, near enough to say "so far" by
_MAKER_SQL = """
    SELECT floor(extract(epoch FROM now() - a.backend_start))::int AS since_s
      FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
     WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1
       AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
       AND ((l.classid::bigint << 32) | l.objid::bigint) = %(making)s
       AND a.application_name IS DISTINCT FROM %(own)s
     LIMIT 1"""


# The owner's words, 2026-12-12 (PI-POWER-1)
MACHINE_WORDS = {"stop": "stop Sautium", "reboot": "restart this machine", "poweroff": "turn off this machine"}
MACHINE_GOING = {"stop": "Sautium is already stopping.", "reboot": "This machine is already restarting.",
                 "poweroff": "This machine is already turning off."}

# The backups' making lock (backup.MAKING_LOCK_KEY), held on a session of its
# own from the machine's act until the agent refuses it or this process ends
# with the node's stop: a backup that starts after the act's check — the
# weekly task, a console's — is refused at its start (backup.sole_maker)
# rather than cut by the stop. One act at a time is this lock's too.
_making_hold = None
_MAKING_HOLD_NAME = "sautium-machine-act"
_machine_lock = threading.Lock()


def _hold_the_making() -> bool:
    """The making's lock taken for the act: False where a backup holds it."""
    global _making_hold
    import psycopg2

    from backup import MAKING_LOCK_KEY
    from config import settings
    conn = psycopg2.connect(settings.database_url, application_name=_MAKING_HOLD_NAME)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (MAKING_LOCK_KEY,))
        if cur.fetchone()[0]:
            _making_hold = conn
            return True
    conn.close()
    return False


def _release_the_making() -> None:
    global _making_hold
    if _making_hold is not None:
        _making_hold.close()
        _making_hold = None


def _let_the_making_go() -> None:
    """The agent refused the act, or failed it and started the node again."""
    with _machine_lock:
        _release_the_making()


def machine_refusal(verb: str) -> Optional[str]:
    """Why the machine's act is refused, in the words the page says; None
    where it goes to the agent — the making's lock then held. An update
    asked in this run and not yet answered (the agent's update stops and
    starts the node itself; one asked before this run is the agent's to
    refuse) or a backup being made — by any maker — refuses it (the owner's
    word, 2026-12-11); so does a read that says the machine would not let
    it, and an act already under way. Under _machine_lock."""
    state = machine_state()
    if state["busy"] and state["busy"]["why"] == "update":
        return f"Sautium is updating. Wait until it is back, then {MACHINE_WORDS[verb]}."
    if state["going"] or _making_hold is not None:
        return MACHINE_GOING[state["going"]["act"] if state["going"] else verb]
    if not state["acts"][verb]:
        run = console_command("power", Place(AGENT, host_folder()))
        return {"linger": f"Sautium would not start again after this machine starts: on it, run {run}.",
                "held": "Another program on this machine holds its shutdown: "
                        + "; ".join(f"{h['who']} ({h['why']})" for h in state["held"]),
                }.get(state["missing"], f"This machine does not let Sautium "
                                        f"{MACHINE_WORDS[verb].removesuffix(' this machine')} it: on it, run {run}.")
    if not _hold_the_making():
        return f"A backup is being made. Wait until it has finished, or cancel it, then {MACHINE_WORDS[verb]}."
    return None


def _machine_ask(verb: str, request: Request) -> Optional[str]:
    """Refused (the reason), or the request left with the making held. The
    refusal's reads — the machine's state, the backups' lock on a connection
    of its own — come first; the request is left under the token that asked
    (act_as_signer), and a token that ended lets the making go."""
    with _machine_lock:
        why = machine_refusal(verb)
        if why:
            return why
        try:
            act_as_signer(request, leave_request, verb)
        except (host_channel.NoChannel, HTTPException):
            _release_the_making()
            raise
    return None


def machine_stop() -> None:
    """At the agent's `done`: what sounds stopped by the node's own Stop and
    its stop settled before the agent stops the backend, which lets the
    output go — an output let go while it sounded keeps the stop open
    (B-353)."""
    from playback.manager import manager
    manager.stop_for_the_machine(MACHINE_STOP_WAIT)


def _machine_act(verb: str, request: Request, act: str) -> dict:
    """Refused with the reason before anything is touched; else the request
    left and the act said. Nothing stops here: the agent may still refuse
    (a restart's or turn-off's floor, logind's word now), and the music
    stops at its `done`. Left only under the token of now (act_as_signer):
    a stop or a turn-off holds the node down until someone at the machine
    starts it, and a restart is the same act."""
    if not host_channel.available():
        raise HTTPException(status_code=409, detail="This node has no host agent")
    try:
        why = _machine_ask(verb, request)
    except host_channel.NoChannel as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    if why:
        raise HTTPException(status_code=409, detail=why)
    from routers.settings import _said_address, report_change
    report_change("change.machine", _said_address(request), act=act[:64], change=verb)
    logger.info("the machine's %s asked from the Web UI", verb)
    return {"asked": verb}


@router.post("/stop")
def machine_stop_sautium(request: Request, act: str = Query("", max_length=64)) -> dict:
    return _machine_act("stop", request, act)


@router.post("/reboot")
def machine_reboot(request: Request, act: str = Query("", max_length=64)) -> dict:
    return _machine_act("reboot", request, act)


@router.post("/poweroff")
def machine_poweroff(request: Request, act: str = Query("", max_length=64)) -> dict:
    return _machine_act("poweroff", request, act)


@router.post("/{verb}")
def ask(verb: str) -> dict:
    # The machine's acts are their own routes above: they park the node first
    if verb not in host_channel.VERBS or verb == "hqplayer-set" or verb in host_channel.MACHINE_ACTS:
        raise HTTPException(status_code=404, detail="no such request")
    try:
        if verb == "hqplayer-restart":
            import hqp_here
            hqp_here.ask_restart(False)
        else:
            leave_request(verb)
    except host_channel.NoChannel as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    return {"asked": verb}
