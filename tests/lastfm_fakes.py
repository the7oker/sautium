"""Last.fm's road for the node's tests, faked at its one door
(backend/lastfm._send): the network's Worker as the node reads it — its
answers by path in the shapes worker/lastfm.js gives them (SHAPES), this
node's share in each lane, its refusals. The node's pace, lanes, statistics
and every reader of the answers run as on a node; nothing leaves the
process. The Worker itself is held to the same answers in its harness
(tests/p2p/test_lastfm_worker.py) and, with the node's own client end to
end, in tests/test_lastfm_worker_client_db.py.

- `log`: (Last.fm's method, the artist or tag) of every request that reached
  Last.fm — the Worker charged it; `requests`: (path, request) of every one
  the node sent; `sizes`: each one's body in bytes, as it would go; `stamps`:
  the second each was signed at; `persons`: whether each said it is a
  person's (the Worker's X-Sautium-Ask header).
- `expires_at`: the instant a lookup's answer is kept until, as the Worker
  says it (an ISO time); None: the answer says none.
- `artists`, `tags`: what Last.fm knows, by name (artist_info, tag_info);
  any other name is its error 6.
- `mbids`: the page Last.fm answers an MBID with (artist_info); any other
  MBID is its error 6.
- `listens`: the account's history, newest first (listen()); `bound`;
  `page`, its page's size (a test of the walk shrinks it with the node's
  lastfm_history.PAGE_SIZE). A range is Last.fm's: from `from`, strictly
  before `to`.
- `shares`: this node's share in each lane, {"spent", "share"}: a lane
  spent is refused until `frees_at`, which is also when a word with
  anything spent renews (the Worker's `renews_at`: its count's end — the
  next day for a word with nothing spent) — or until `moves_at`, when a
  test sets it: the instant the others' 32 days ending would carry a word
  at the share further, which the Worker says in it and frees a refusal at.
- `next`: (status, body) answered before anything else, in order, as the
  test wrote it.
- `down`: the Worker cannot be reached.
- `scrobbled`: the plays Last.fm took, one list per batch.
- `clock_lead`: how far the Worker's clock is ahead of this machine's, in
  seconds: each answer of its own says its time by it (`now`), and the
  times it names (`frees_at`, `moves_at`) are on its clock.
"""

import json
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

# Last.fm's method behind each path (worker/lastfm.js ROUTES), and the lane
# the Worker counts it in
METHODS = {"/v1/artist/info": "artist.getInfo", "/v1/artist/tags": "artist.getTopTags",
           "/v1/artist/similar": "artist.getSimilar", "/v1/tag/info": "tag.getInfo",
           "/v1/history": "user.getRecentTracks", "/v1/auth/session": "auth.getSession",
           "/v1/scrobble": "track.scrobble", "/v1/nowplaying": "track.updateNowPlaying"}
LANES = {"/v1/artist/info": "lookup", "/v1/artist/tags": "lookup", "/v1/artist/similar": "lookup",
         "/v1/tag/info": "lookup", "/v1/history": "history", "/v1/auth/session": "connect",
         "/v1/scrobble": "scrobble", "/v1/nowplaying": "nowplaying"}
HISTORY_PAGE = 200

USER = "Alice-LFM"
# The key of the identity the fake installs: what the Worker counts this
# node's shares by, and the one its kept words are about
NODE_KEY = "00" * 32
SESSION = {"username": USER, "sk": "a-session-key", "ticket": "v1.a-ticket"}
GOOD_TOKEN = "token-granted"


def _iso(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


def artist_info(name: str, *, summary: Optional[str] = None, content: Optional[str] = None,
                mbid: str = "", listeners: int = 12, playcount: int = 40) -> dict:
    """artist.getInfo's answer as the Worker shapes it (SHAPES.artistInfo)."""
    return {"name": name, "mbid": mbid, "url": f"https://www.last.fm/music/{name.replace(' ', '+')}",
            "listeners": listeners, "playcount": playcount,
            "bio": {"summary": f"{name} is a band." if summary is None else summary,
                    "content": (f"{name} is a band from Oulu. They play long songs."
                                if content is None else content)}}


def tag_info(name: str) -> dict:
    """tag.getInfo's answer as the Worker shapes it (SHAPES.tagInfo)."""
    return {"name": name, "url": f"https://www.last.fm/tag/{name.replace(' ', '+')}",
            "wiki": {"summary": f"{name} is a genre.", "content": f"{name} is a genre of loud guitars."}}


def listen(played_at: datetime, artist: str, title: str, album: str = "", *,
           artist_mbid: str = "", mbid: str = "", album_mbid: str = "") -> dict:
    """One listen of the history as the Worker shapes it (SHAPES.history)."""
    return {"played_at": int(played_at.timestamp()), "artist": artist, "artist_mbid": artist_mbid,
            "title": title, "mbid": mbid, "album": album, "album_mbid": album_mbid}


class FakeWorker:
    def __init__(self, share: int = 5_000):
        self.log: list = []
        self.requests: list = []
        self.sizes: list = []
        self.stamps: list = []
        self.artists: dict = {}
        self.mbids: dict = {}
        self.tags: dict = {}
        self.top_tags = [{"name": "shoegaze", "count": 100, "url": "https://www.last.fm/tag/shoegaze"}]
        self.similar: list = []
        self.listens: list = []
        self.bound = 5_000
        self.page = HISTORY_PAGE
        self.shares = {lane: {"spent": 0, "share": share}
                       for lane in ("lookup", "history", "scrobble", "connect", "nowplaying")}
        self.frees_at = datetime.now(timezone.utc) + timedelta(days=3)
        self.moves_at: Optional[datetime] = None
        self.next: list = []
        self.down = False
        self.scrobbled: list = []
        self.clock_lead = 0.0
        self.persons: list = []
        self.expires_at: Optional[str] = None
        self.sent = threading.Semaphore(0)
        self._lock = threading.Lock()

    def install(self, monkeypatch):
        """Over the node's door to the Worker, with a born identity; the
        pace's gaps gone."""
        import lastfm
        monkeypatch.setattr(lastfm, "_send", self._send)
        monkeypatch.setattr(lastfm, "_identity",
                            lambda: ({"v": 4, "pubkey": NODE_KEY}, lambda message: bytes(64)))
        monkeypatch.setattr(lastfm, "_PACE_S", 0.0)
        monkeypatch.setattr(lastfm, "_busy_until", {})
        monkeypatch.setattr(lastfm, "_said_spent", set())
        monkeypatch.setattr(lastfm, "_skew", 0.0)
        return self

    def methods(self) -> list:
        return [method for method, _ in self.log]

    def _send(self, path: str, envelope: dict, person: bool):
        import lastfm
        req = json.loads(envelope["req"])
        with self._lock:
            self.requests.append((path, req))
            self.persons.append(person)
            self.sizes.append(len(lastfm._body(envelope)))
            self.stamps.append(envelope["ts"])
            try:
                if self.down:
                    raise lastfm._NotSent("ConnectError")
                if self.next:
                    return self.next.pop(0)
                status, body = self._answer(path, req)
                # this machine's clock as the node reads it, a test's own too
                return status, {**body, "now": lastfm.time.time() + self.clock_lead}
            finally:
                self.sent.release()

    def _word(self, lane: str) -> dict:
        share = self.shares[lane]
        tomorrow = (datetime.now(timezone.utc) + timedelta(days=1, seconds=self.clock_lead)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        moves = self.moves_at if share["spent"] and share["spent"] >= share["share"] else None
        return {"lane": lane, **share, "renews_at": _iso(self.frees_at if share["spent"] else tomorrow),
                "moves_at": _iso(moves) if moves else None}

    def _answer(self, path: str, req: dict):
        if path == "/v1/auth/url":
            return 200, {"ok": True, "url": f"https://www.last.fm/api/auth/?api_key=k&cb={req['cb']}"}
        lane = LANES[path]
        share = self.shares[lane]
        if share["spent"] >= share["share"]:
            return 403, {"error": "share_spent", "share": self._word(lane), "young": False,
                         "frees_at": _iso(self.moves_at or self.frees_at)}
        share["spent"] += 1
        self.log.append((METHODS[path], req.get("artist") or req.get("tag") or req.get("mbid")))
        said = {"charged": True, "share": self._word(lane)}
        if lane == "lookup" and self.expires_at is not None:
            said["expires_at"] = self.expires_at
        name = req.get("artist") or req.get("tag")
        if path == "/v1/artist/info" and "mbid" in req:
            if req["mbid"] not in self.mbids:
                return 200, {"ok": False, "lastfm": {"error": 6, "message":
                             "The artist you supplied could not be found"}, **said}
            return 200, {"ok": True, "data": self.mbids[req["mbid"]], **said}
        if path == "/v1/artist/info":
            if name not in self.artists:
                return 200, {"ok": False, "lastfm": {"error": 6, "message":
                             "The artist you supplied could not be found"}, **said}
            return 200, {"ok": True, "data": self.artists[name], **said}
        if path == "/v1/artist/tags":
            return 200, {"ok": True, "data": {"tags": self.top_tags}, **said}
        if path == "/v1/artist/similar":
            return 200, {"ok": True, "data": {"similar": self.similar}, **said}
        if path == "/v1/tag/info":
            if name not in self.tags:
                return 200, {"ok": False, "lastfm": {"error": 6, "message": "Tag not found"}, **said}
            return 200, {"ok": True, "data": self.tags[name], **said}
        if path == "/v1/history":
            to, since = req.get("to", float("inf")), req.get("from", float("-inf"))
            within = [x for x in self.listens if since <= x["played_at"] < to]
            return 200, {"ok": True, "data": {"total": len(within), "listens": within[:self.page]},
                         "bound": self.bound, **said}
        if path == "/v1/auth/session":
            if req["token"] != GOOD_TOKEN:
                return 200, {"ok": False, "lastfm": {"error": 14, "message":
                             "Unauthorized Token - This token has not been authorized"}, **said}
            return 200, {"ok": True, "data": dict(SESSION), **said}
        if path == "/v1/scrobble":
            self.scrobbled.append(req["scrobbles"])
            n = len(req["scrobbles"])
            return 200, {"ok": True, "data": {"accepted": n, "ignored": 0, "ignored_codes": [0] * n}, **said}
        if path == "/v1/nowplaying":
            return 200, {"ok": True, "data": {}, **said}
        raise AssertionError(f"the Worker has no route {path}")
