"""The shipped master-node identity — Sautium's always-on support node.

Every node auto-adds this contact at P2P start (silently; removal is
respected forever) and reaches it via the ordinary DHT user-key lookup.
The master is an edge-verified cache and a message relay, never a trusted
authority over what nodes hold (docs/design/P2P-SYNC-INTEGRITY.md) — these
constants pin its exact identity so a DHT impersonator fails the handshake
pubkey check. It authors catalogue slices like any other dump holder
(since 2026-11-07): what a slice says counts only once MusicBrainz's answers
confirm it (desktop/p2p/slice_trust.py).

The master's key is a random one (since release 0.3.1, 2026-11-30; before
it the key was derived from a username and password): it lives in the
master's identity folder and moves by its identity file, and a new key
REQUIRES shipping new constants. Empty values mean "no master configured" —
dev builds before activation simply skip the auto-add.

MIRRORED: backend/master_node.py <-> desktop/p2p/master_node.py (the
Docker image builds from backend/ only, the launcher build cannot import
backend modules). Update both together.
"""

MASTER_USERNAME = "Sautium"
MASTER_INVITE_CODE = "Sautium#BB68-296D-469B"
# Full 64-hex pin; the 48-bit invite hash alone is guessable.
MASTER_PUBKEY_HEX = ("15f8ab78a15f899da53f77f0f9799747"
                     "14bc9961f41ba95cf30f1e45619a45a2")
# Fixed UUID of the public support token (minted on the master with
# require_birth_cert=TRUE — the anti-sybil gate).
MASTER_TOKEN_ID = "95f7c9f1-6b74-4f98-824d-faf7a1030d3b"


def master_configured() -> bool:
    return bool(MASTER_INVITE_CODE and MASTER_PUBKEY_HEX and MASTER_TOKEN_ID)
