"""The person's ListenBrainz account on this node: their user token, the name
ListenBrainz validated it as, and whether ListenBrainz has since refused it.

The token is typed in the Web UI and arrives only through the credential box
(routers/auth.boxed; the Web UI is plain HTTP on the LAN). It is kept in
`user_settings` beside Last.fm's session key, in the same class: the
account's, so a `.sbk` restore brings it and the life-data merge never takes
it (node_backup / life_merge name it in no class and no allowlist).
`user_settings` is not among the assistant's reads. No route serves it back,
no log line and no support bundle carries it: what leaves this module is the
name and a verdict (status()).

Connecting is the import's first trigger and wakes the outbox; both are
events (listenbrainz_history.start, listenbrainz_submit.wake).

Whether a token is kept at all is also the process's own fact (held()),
read once at the backend's start (load_from_db) and moved by this module's
writers alone: the play tracker asks it on every track it begins, and a node
with no account connected reads nothing more — as a node with no Last.fm
session reads no scrobbling switch. Only a restore changes the token from
outside, and a restore restarts the backend.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from db_pool import db_execute, db_query_one

logger = logging.getLogger(__name__)

TOKEN_KEY = "listenbrainz.token"
USER_KEY = "listenbrainz.user"
# When ListenBrainz last answered 401 to the token (an ISO time), until a
# token validates again
REFUSED_KEY = "listenbrainz.refused"
SUBMIT_KEY = "listenbrainz.submit"

_held = False


def _get(key: str) -> Any:
    row = db_query_one("SELECT value FROM user_settings WHERE key = %(k)s", {"k": key})
    return row["value"] if row else None


def _put(key: str, value: Any) -> None:
    db_execute("""INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb)
                  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value,
                                                  updated_at = CURRENT_TIMESTAMP""",
               (key, json.dumps(value)))


def load_from_db() -> None:
    """At the backend's start: whether a token is kept (held())."""
    global _held
    _held = token() is not None


def held() -> bool:
    """Whether an account is connected — this process's own fact, no
    database read."""
    return _held


def token() -> Optional[str]:
    """The token, for this module's callers that send it to ListenBrainz."""
    return _get(TOKEN_KEY) or None


def user() -> Optional[str]:
    """The ListenBrainz user name of the connected account, None when none."""
    return (_get(USER_KEY) or None) if token() else None


def refused() -> bool:
    return bool(_get(REFUSED_KEY))


def submitting() -> bool:
    """Whether Sautium's listens go to the account: the person's switch, a
    connected account, and a token ListenBrainz has not refused since."""
    return bool(_get(SUBMIT_KEY)) and user() is not None and not refused()


def connect(new_token: str, name: str, submit: bool) -> None:
    """Keep a token ListenBrainz has just validated as `name`, with the
    person's choice of submitting. Another account's token starts afresh:
    the outbox held listens for the account before."""
    global _held
    previous = user()
    if previous is not None and previous.lower() != name.lower():
        disconnect()
    _put(TOKEN_KEY, new_token)
    _put(USER_KEY, name)
    _put(SUBMIT_KEY, bool(submit))
    db_execute("DELETE FROM user_settings WHERE key = %s", (REFUSED_KEY,))
    _held = True
    logger.info("ListenBrainz connected as %s", name)


def disconnect() -> None:
    """Forget the account: its token and name, the listens waiting to be
    sent to it (they would go to whatever account comes next), the import's
    cursor and its export. Imported listens stay — their removal is the
    person's own, separate act."""
    global _held
    _held = False
    db_execute("DELETE FROM user_settings WHERE key = ANY(%s)", ([TOKEN_KEY, USER_KEY, REFUSED_KEY],))
    db_execute("DELETE FROM listenbrainz_outbox")
    db_execute("DELETE FROM listenbrainz_import")
    logger.info("ListenBrainz disconnected")


def token_refused() -> None:
    """ListenBrainz answered 401: the account was revoked or the token
    regenerated. Kept as a verdict — the page says so and asks for a new
    token; listens wait for it."""
    _put(REFUSED_KEY, datetime.now(timezone.utc).isoformat())
    logger.warning("ListenBrainz refused the token — listens wait for a new one")
    from routers.settings import notify_library_subscribers
    notify_library_subscribers()


def set_submit(enabled: bool) -> None:
    _put(SUBMIT_KEY, bool(enabled))


def status() -> Dict[str, Any]:
    """What a page may know: the name, the verdict, the switch. Never the
    token."""
    name = user()
    return {"connected": name is not None, "user": name, "refused": name is not None and refused(),
            "submit": bool(_get(SUBMIT_KEY))}
