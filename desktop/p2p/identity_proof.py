"""Identity proof — the mined companion of a `method: pow` certificate, and
the worker that keeps a node's own proof current.

A proof `{v, pubkey, cert_sig, nonce, difficulty, params_version, mined_at}`
binds to exactly one certificate through `cert_sig` (the PoW challenge, see
identity_pow.py). It is stored next to the certificate, travels with it
(export/import), is presented beside it at first contact, and a peer checks
it with one Argon2id call before caching the verdict for good.

`ensure_identity_proof` is the shared policy for both surfaces (the
launcher's thread, the backend's identity worker — routers/p2p):

- `method: email` needs no work — the state is `ready` at once;
- a stored proof that binds to the certificate is re-verified ONCE (one
  call, in this background worker, never on a request path): a corrupt file
  must never be presented, because a failed proof blacklists its presenter;
- otherwise mine in the background at below-normal thread priority behind
  an admission gate that runs before EVERY attempt: >= 2.5 GiB available
  memory (the 2 GiB working set beside a resident ML stack is the real
  constraint, not CPU). There is no notification API for that condition,
  so a paused worker re-checks on a fixed cadence through `stop.wait()` —
  cancellable, and not a race being papered over. `HashingError`
  (allocation failure) is the same pause, not an error.

There is deliberately NO battery gate (removed 2026-08-19, Valerii). At
the golden-age difficulty (E=32 ≈ 30–60 s of one core) the battery cost
is negligible, while the pause produced an undebuggable-for-users chain
on laptops: the master refuses the handshake because the proof is
missing because the machine is unplugged — three hops nobody sees. If an
armed-era difficulty (E in the hundreds) ever makes minutes of mining on
battery a real cost, resurrect the gate from git history WITH a visible
"plug in to finish securing your identity" prompt, not silently — and
know that `power_plugged` itself is unreliable on macOS: charge-limiter
utilities (AlDente-style) hold the battery at a target via the SMC, and
the OS then reports "battery, discharging" with the cable in. Valerii's
Mac showed exactly that — the old gate would have paused such machines
forever, docked or not.

One worker per identity folder, whatever runs it: the worker holds an
exclusive lock on `identity_worker.lock` beside the proof for its whole run,
and a second one over the same folder — in another process (a launcher stand
whose backend was given a peer port: on 2026-08-19 two miners over one folder
each mined a proof and raced for the file) or in the same one — finds it
held and stands down, publishing nothing. The OS drops the lock with the
process that held it, so a crash leaves none behind. The lock binds the
processes of one kernel: between a host and a container on a Docker
Desktop bind mount it binds nothing, and the process rule alone (who serves
the peer surface, routers/p2p) keeps a host's launcher and a container
apart.

Depends only on identity_pow (argon2-cffi).
"""

import errno
import json
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from desktop.p2p import identity_pow

logger = logging.getLogger(__name__)

PROOF_VERSION = 1
PROOF_FILENAME = "identity_proof.json"
LOCK_FILENAME = "identity_worker.lock"
MEM_GUARD_KIB = 2560 * 1024          # 2 GiB working set + headroom
PAUSE_SECONDS = 30.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_proof(cert: dict, nonce: bytes) -> dict:
    return {
        "v": PROOF_VERSION,
        "pubkey": cert["pubkey"],
        "cert_sig": cert["sig"],
        "nonce": nonce.hex(),
        "difficulty": cert["difficulty"],
        "params_version": cert["params_version"],
        "mined_at": _now_iso(),
    }


def proof_binds(proof: Optional[dict], cert: dict) -> bool:
    """Structural binding only (no Argon2): same certificate, same policy,
    well-formed nonce. Cheap enough for request paths."""
    if not isinstance(proof, dict) or proof.get("v") != PROOF_VERSION:
        return False
    nonce = proof.get("nonce")
    return (
        proof.get("pubkey") == cert.get("pubkey")
        and proof.get("cert_sig") == cert.get("sig")
        and proof.get("difficulty") == cert.get("difficulty")
        and proof.get("params_version") == cert.get("params_version")
        and isinstance(nonce, str)
        and len(nonce) == 2 * identity_pow.NONCE_LEN
        and all(c in "0123456789abcdef" for c in nonce)
    )


def verify_proof(proof: dict, cert: dict,
                 params: Optional[identity_pow.PowParams] = None) -> bool:
    """Binding + one memory-hard evaluation. Raises HashingError when the
    verifier cannot allocate — transient, never evidence against anyone."""
    if not proof_binds(proof, cert):
        return False
    params = params or identity_pow.POW_PARAMS.get(cert["params_version"])
    if params is None:
        return False
    return identity_pow.pow_verify(identity_pow.pow_challenge(cert),
                                   bytes.fromhex(proof["nonce"]),
                                   cert["difficulty"], params)


def load_proof(path: Path) -> Optional[dict]:
    try:
        proof = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return proof if isinstance(proof, dict) and proof.get("v") == PROOF_VERSION else None


def save_proof(path: Path, proof: dict) -> None:
    from desktop.node_identity import write_identity_document
    path = Path(path)
    write_identity_document(path.parent, path.name, json.dumps(proof, indent=2).encode("utf-8"),
                            proof["pubkey"])


_served: dict = {}           # path -> (the file's mtime_ns, the proof as it travels)


def served_proof(path: Path, cert: dict) -> Optional[dict]:
    """This node's proof as it travels beside its certificate `cert` in what
    the node serves: without `mined_at` — nothing verifies by it, and the
    Worker does not publish it — and only while it binds to `cert` (a proof
    mined for an earlier certificate is no proof of this one). The file is
    read once per version of it."""
    try:
        mtime = Path(path).stat().st_mtime_ns
    except OSError:
        return None
    key = str(path)
    if _served.get(key, (None,))[0] != mtime:
        proof = load_proof(path)
        _served[key] = (mtime, {k: v for k, v in proof.items() if k != "mined_at"} if proof else None)
    proof = _served[key][1]
    return proof if proof_binds(proof, cert) else None


def _lower_thread_priority() -> None:
    """Best effort: mining must never compete with playback or the UI."""
    try:
        if sys.platform == "win32":
            import ctypes
            THREAD_PRIORITY_BELOW_NORMAL = -1
            ctypes.windll.kernel32.SetThreadPriority(
                ctypes.windll.kernel32.GetCurrentThread(), THREAD_PRIORITY_BELOW_NORMAL)
        else:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
    except (OSError, AttributeError) as e:
        logger.debug("thread priority unchanged: %s", e)


# What "another worker holds it" is on each platform: flock's EWOULDBLOCK;
# msvcrt.locking's EACCES (EDEADLOCK once its own retries ran out). Any other
# error is a file system that takes no lock.
_HELD = ({errno.EACCES, errno.EDEADLK} if sys.platform == "win32"
         else {errno.EAGAIN, errno.EWOULDBLOCK})


@contextmanager
def worker_lock(folder: Path):
    """The identity folder's worker lock: yields True while this worker holds
    it, False when another worker does. A file system that takes no lock at
    all (a bind mount without lock support) yields True with a warning: the
    process rule (who owns the worker) still stands there, the folder's own
    guard does not."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder / LOCK_FILENAME, os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        try:
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as e:
            if e.errno in _HELD:
                yield False
                return
            logger.warning("identity folder %s takes no lock (%s): one worker per folder is "
                           "not enforced here", folder, e)
        yield True
    finally:
        try:
            if locked and sys.platform == "win32":
                # Released by the close only "depending on available system
                # resources" (msvcrt): a restart relocks at once
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)


def ensure_identity_proof(
    cert: dict,
    proof_path: Path,
    *,
    stop: threading.Event,
    on_state: Callable[[dict], None],
    params: Optional[identity_pow.PowParams] = None,
    mem_available_kib: Callable[[], Optional[int]] = identity_pow.mem_available_kib,
    mem_guard_kib: int = MEM_GUARD_KIB,
    hold: Callable[[], Optional[str]] = lambda: None,
    wait_hold: Optional[Callable[[Callable[[], bool]], object]] = None,
    pause_seconds: float = PAUSE_SECONDS,
) -> Optional[dict]:
    """Bring this node's proof for `cert` to a ready state (see module doc).
    Runs in the caller's thread until ready or `stop`; returns the proof, or
    None when nothing is needed (email) or the worker was stopped.
    `on_state(state)` receives every state change plus one update per
    mining attempt — the caller publishes it (user_settings + NOTIFY).
    `hold()` is an external pause reason (the load meter's "playback"),
    checked by the same per-attempt gate as memory; `wait_hold(stopped)`
    waits it out (load_meter.listening.hold — the music's stop is its
    event), where memory, which has none, is looked at again every
    `pause_seconds`. Another worker holding
    the folder's lock (worker_lock): returns None at once, having published
    nothing — the holder publishes."""
    with worker_lock(Path(proof_path).parent) as held:
        if not held:
            logger.info("identity proof: another worker holds %s — this one stands down",
                        Path(proof_path).parent)
            return None
        return _ensure(cert, proof_path, stop=stop, on_state=on_state, params=params,
                       mem_available_kib=mem_available_kib, mem_guard_kib=mem_guard_kib,
                       hold=hold, wait_hold=wait_hold, pause_seconds=pause_seconds)


def _ensure(cert, proof_path, *, stop, on_state, params, mem_available_kib, mem_guard_kib,
            hold, wait_hold, pause_seconds) -> Optional[dict]:
    _lower_thread_priority()
    started = _now_iso()
    state = {"method": cert["method"], "difficulty": cert["difficulty"],
             "params_version": cert["params_version"], "attempts": 0,
             "p_done": 0.0, "started_at": started}

    def emit(status: str, detail: Optional[str] = None, **extra) -> None:
        state.update(status=status, detail=detail, updated_at=_now_iso(), **extra)
        on_state(dict(state))

    if cert["method"] != "pow":
        emit("ready", "email")
        return None

    params = params or identity_pow.POW_PARAMS.get(cert["params_version"])
    if params is None:
        emit("stopped", f"unknown params_version {cert['params_version']}")
        return None
    challenge = identity_pow.pow_challenge(cert)
    difficulty = cert["difficulty"]

    stored = load_proof(proof_path)
    if stored is not None and proof_binds(stored, cert):
        emit("checking")
        while not stop.is_set():
            try:
                if verify_proof(stored, cert, params):
                    emit("ready", "proof", proof_mined_at=stored.get("mined_at"))
                    return stored
                logger.warning("stored identity proof does not verify — re-mining")
                break
            except identity_pow.HashingError:
                emit("paused", "memory")
                stop.wait(pause_seconds)
        if stop.is_set():
            emit("stopped")
            return None

    def gate() -> None:
        reason = None
        while not stop.is_set():
            avail = mem_available_kib()
            external = hold()
            if avail is not None and avail < mem_guard_kib:
                new_reason = "memory"
            elif external:
                new_reason = external
            else:
                break
            if new_reason != reason:
                reason = new_reason
                emit("paused", reason)
            if new_reason == external and wait_hold is not None:
                wait_hold(stop.is_set)
            else:
                stop.wait(pause_seconds)
        if reason is not None and not stop.is_set():
            emit("mining")

    attempts_before = 0

    def progress(n: int, _elapsed: float) -> None:
        total = attempts_before + n
        emit("mining", attempts=total,
             p_done=round(identity_pow.completion_probability(total, difficulty), 4))

    emit("mining")
    while not stop.is_set():
        try:
            nonce = identity_pow.pow_mine(challenge, difficulty, params, stop=stop,
                                          before_attempt=gate, on_attempt=progress)
        except identity_pow.HashingError:
            attempts_before = state["attempts"]
            emit("paused", "memory")
            stop.wait(pause_seconds)
            continue
        if nonce is None:
            break
        proof = make_proof(cert, nonce)
        save_proof(proof_path, proof)
        emit("ready", "proof", proof_mined_at=proof["mined_at"])
        logger.info("identity proof mined after %d attempts (E=%d)",
                    state["attempts"], difficulty)
        return proof

    emit("stopped")
    return None
