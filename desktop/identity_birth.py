"""The account's key, derived once, in the background (SEC-S5).

The key costs minutes (node_identity.ARGON2_TIME_COST: 5–11 on a desktop,
12 on a 16 GB Pi 5, 26 on a 1 GB board), and nothing else the node does waits
for it: the account exists from its first second (node_identity's account
file), and only what speaks for the node — P2P, the notary's seals, the
email's code — waits for the key. One worker makes it, on every road: the Web
UI's setup, a sign-in that finds its making stopped and a change of identity
(backend/device_auth), the launcher's wizard and its window (desktop/wizard,
desktop/launcher).

One at a time in a process: a start while one runs is refused (False). A
thread, not a process — argon2-cffi releases the GIL, so the event loop and
Tk keep running beside it, and the password never crosses a pipe; a stop of
the process ends it, and the account file says so (no `pubkey`): the next
sign-in, its password checked by the hash, starts it again.

Nor can the one C call be stopped: a derivation whose account was begun anew
(node_identity.begin_account_anew, since 2026-12-27) is let go (`let_go`) and
runs to its end for nobody; the next one waits for that end — the thread's,
joined — so two never hold the memory of two, and its estimate counts both.

Its progress is one estimate said at the start and one event at its end —
Argon2 has no callback in between, and a tick would be a timer: the page says
the estimate and the start's time, once.
"""

import contextlib
import datetime
import logging
import threading
import time
from typing import Callable, Optional

from desktop import node_identity

logger = logging.getLogger(__name__)

# The calibration's passes: one short derivation at the key's memory, whose
# time a pass gives the whole one's (linear in t, measured: SECURITY §9.4)
CALIBRATION_TIME_COST = 8


def expected_seconds(cost: Optional[tuple] = None) -> float:
    """About how long the key's derivation takes on this machine now: a
    short one at the same memory, scaled by the passes. Measured, not a
    constant: the same board was 1.9× slower under a memory cap (PI-NODE-2B
    §8.15). `cost`: another derivation's (time, memory, parallelism) — an
    identity file's, whose header keeps the cost it was locked at."""
    from argon2.low_level import Type, hash_secret_raw
    time_cost, memory_cost, parallelism = cost or (
        node_identity.ARGON2_TIME_COST, node_identity.ARGON2_MEMORY_COST,
        node_identity.ARGON2_PARALLELISM)
    t0 = time.monotonic()
    hash_secret_raw(secret=b"calibration", salt=b"sautium-calibration",
                    time_cost=CALIBRATION_TIME_COST, memory_cost=memory_cost,
                    parallelism=parallelism, hash_len=node_identity.ARGON2_HASH_LEN, type=Type.ID)
    took = time.monotonic() - t0
    return took * time_cost / CALIBRATION_TIME_COST


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(
        microsecond=0).isoformat().replace("+00:00", "Z")


class Birth:
    """This process's one derivation of an account's key."""

    def __init__(self):
        self._lock = threading.Lock()
        self._state: Optional[dict] = None
        self._thread: Optional[threading.Thread] = None
        # A run let go that may still be in its C call: the next one waits for it
        self._left: Optional[threading.Thread] = None
        self._call: Optional[tuple] = None           # the C call running now: (its end, its seconds)
        # A state is said while it is still the state: a run let go never
        # says its own over the next one's
        self._saying = threading.Lock()

    def state(self) -> Optional[dict]:
        """The derivation running now ({"status": "deriving", "purpose",
        "username", "started_at", "expected_s"}), or None."""
        with self._lock:
            return dict(self._state) if self._state else None

    def let_go(self) -> None:
        """The account the running derivation is for is gone: its seed is
        dropped at its end, nothing more is said of it, and another may
        start."""
        with self._lock:
            if self._state is not None:
                self._state, self._left = None, self._thread

    def start(self, username: str, password: str, *, purpose: str,
              done: Callable[[bytes], None], said: Callable[[dict], None],
              failed: Callable[[BaseException], None],
              slot: Optional[threading.Semaphore] = None) -> bool:
        """Derive (username, password)'s seed in a thread of its own. `said`
        hears the derivation's state once, at its start; `done(seed)` runs in
        that thread at its end; `failed(error)` for a derivation that failed
        (logged). `slot`, held for the whole derivation: the memory bound the
        caller shares with its other Argon2 calls. False when one runs."""
        mine = {"status": "deriving", "purpose": purpose, "username": username}

        def current() -> bool:
            with self._lock:
                return self._state is mine

        def say(expected: float) -> None:
            with self._saying:
                with self._lock:
                    if self._state is not mine:
                        return
                    mine.update(started_at=_now(), expected_s=round(expected))
                    state = dict(mine)
                logger.info("The account's key is being derived (%s, %s): about %d s",
                            purpose, username, expected)
                said(state)

        def derived() -> Optional[bytes]:
            takes = None
            if left is not None:
                if call is not None:
                    # The same derivation on the same machine: its measure is this one's
                    ends, takes = call
                    say(max(0.0, ends - time.monotonic()) + takes)
                left.join()
                if not current():
                    return None
            with slot if slot is not None else contextlib.nullcontext():
                if takes is None:
                    takes = expected_seconds()
                    say(takes)
                    if not current():
                        return None
                t0 = time.monotonic()
                with self._lock:
                    self._call = (t0 + takes, takes)
                try:
                    seed = node_identity.derive_seed(username, password)
                finally:
                    with self._lock:
                        self._call = None
                logger.info("The account's key is derived (%s): %.0f s", purpose, time.monotonic() - t0)
            return seed if current() else None

        def run():
            try:
                seed = derived()
                if seed is None:
                    logger.info("The account a key was being made for was started over: it is dropped")
                    return
                # The state stays "deriving" through the key's placement: a
                # sign-in meanwhile must not take the account for one whose
                # making stopped, and start a second derivation
                done(seed)
            except BaseException as e:
                logger.error("The account's key could not be made (%s): %s", purpose, e,
                             exc_info=True)
                if self._over(mine):
                    failed(e)
            else:
                self._over(mine)

        with self._lock:
            if self._state is not None:
                return False
            left = self._left if self._left is not None and self._left.is_alive() else None
            call = self._call if left is not None else None
            self._state, self._left = mine, None
            self._thread = threading.Thread(target=run, name="identity-birth", daemon=True)
            self._thread.start()
        return True

    def _over(self, mine: dict) -> bool:
        """The run `mine` ended: its state goes, unless it was let go."""
        with self._lock:
            if self._state is not mine:
                return False
            self._state = None
            return True
